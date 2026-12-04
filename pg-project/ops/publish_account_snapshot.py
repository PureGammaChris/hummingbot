"""Atomically stage two independently exported spot-account observations for the worker."""

import argparse
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
import fcntl
import hashlib
import json
import os
from pathlib import Path
import tempfile

LIMIT = 64 * 1024
COMMON = {"role", "venue", "subaccount", "cutoff_ms", "base_delta", "quote_cash_delta"}


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def read_document(path):
    with path.open("rb") as stream:
        raw = stream.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise ValueError("input exceeds 64 KiB")
    return json.loads(raw, object_pairs_hook=unique)


def amount(raw):
    if not isinstance(raw, str):
        raise ValueError("amounts must be exact decimal strings")
    value = Decimal(raw)
    if not value.is_finite() or (value and (value.adjusted() >= 56 or value.as_tuple().exponent < -36)):
        raise ValueError("invalid decimal amount")
    if not value:
        return "0"
    fixed = format(value, "f")
    if "." in fixed:
        fixed = fixed.rstrip("0").rstrip(".")
    return fixed


def export_leg(path, role):
    data = read_document(path)
    if not isinstance(data, dict) or data.keys() != COMMON | {"source", "reference", "symbol"}:
        raise ValueError(f"{role} export has missing or unexpected fields")
    for field in ("source", "reference", "symbol", "venue", "subaccount"):
        value = data[field]
        if not isinstance(value, str) or not value or len(value) > 256 or value != value.strip():
            raise ValueError(f"{role} export has an invalid {field}")
    if data["role"] != role or type(data["cutoff_ms"]) is not int or not 0 <= data["cutoff_ms"] < 2**63:
        raise ValueError(f"{role} export has an invalid role or cutoff")
    for key in ("base_delta", "quote_cash_delta"):
        data[key] = amount(data[key])
    return data


def canonical(obj):
    return json.dumps(obj, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()


def assemble(maker, hedge):
    if (maker["symbol"], maker["cutoff_ms"]) != (hedge["symbol"], hedge["cutoff_ms"]):
        raise ValueError("both venues must attest the same symbol and exact UTC cutoff")
    if maker["venue"] == hedge["venue"]:
        raise ValueError("expected separate maker and hedge venues")
    legs = (maker, hedge)
    sources = [leg["source"] for leg in legs]
    origins = [hashlib.sha256(canonical([leg["source"], leg["reference"]])).hexdigest() for leg in legs]
    accounts = []
    for leg, origin in zip(legs, origins):
        accounts.append({**{k: leg[k] for k in COMMON}, "statement_id": origin})
    return {
        "source": "paired:" + hashlib.sha256(canonical(sources)).hexdigest(),
        "reference": hashlib.sha256(canonical(origins)).hexdigest(),
        "symbol": maker["symbol"], "cutoff_ms": maker["cutoff_ms"], "accounts": accounts,
    }


def scope(doc):
    return doc["symbol"], sorted((a["role"], a["venue"], a["subaccount"]) for a in doc["accounts"])


def same_or_advancing(previous, document):
    if not isinstance(previous, dict) or scope(previous) != scope(document):
        raise ValueError("output is bound to a different account scope")
    if previous["source"] != document["source"]:
        raise ValueError("output is bound to a different pair of statement sources")
    if previous == document:
        return True
    if document["cutoff_ms"] <= previous["cutoff_ms"]:
        raise ValueError("cutoff regressed or a different snapshot already uses this cutoff")
    prior_ids = {a["role"]: a["statement_id"] for a in previous["accounts"]}
    if any(prior_ids[a["role"]] == a["statement_id"] for a in document["accounts"]):
        raise ValueError("new cutoff requires a new source reference for each leg")
    return False


@contextmanager
def locked_output(path):
    with path.with_name("." + path.name + ".lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def publish(maker_path, hedge_path, path):
    document = assemble(export_leg(maker_path, "maker"), export_leg(hedge_path, "hedge"))
    payload = canonical(document) + b"\n"
    with locked_output(path):
        try:
            previous = read_document(path)
        except FileNotFoundError:
            pass
        else:
            if same_or_advancing(previous, document):
                return "unchanged"
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".pg-account-", delete=False) as out:
                temp_path = Path(out.name)
                os.fchmod(out.fileno(), 0o640)
                out.write(payload)
                out.flush()
                os.fsync(out.fileno())
            os.replace(temp_path, path)
            dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)
    return "published"


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    for key in ("maker", "hedge", "out"):
        cli.add_argument("--" + key, type=Path, required=True)
    args = cli.parse_args()
    try:
        result = publish(args.maker, args.hedge, args.out)
    except (KeyError, OSError, TypeError, ValueError, InvalidOperation) as error:
        cli.exit(1, f"Could not stage account evidence: {error}\n")
    print(result)


if __name__ == "__main__":
    main()
