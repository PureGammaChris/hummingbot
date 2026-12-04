"""Verify a private operator's time-bounded Ed25519 qualification for one commit."""

import argparse
import json
import re
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

UAT = (
    "post_only_cross_rejection", "partial_fill_cancel_race", "duplicate_execution",
    "disconnect_and_replay", "ambiguous_submit_recovery", "depth_exhaustion",
    "loss_limit", "heartbeat_loss", "operator_drain", "restart_reconciliation",
)
LIVE = ("maker_fill", "hedge_fill", "cancel_confirmation", "independent_account_reconciliation")
ZERO_FINDINGS = ("unknown_orders", "duplicate_bookings", "unexplained_cash_breaks",
                 "unexplained_position_breaks", "open_orders_after_drain")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def exact(obj, keys):
    require(isinstance(obj, dict) and obj.keys() == set(keys), "missing or unexpected evidence fields")


def digest(value, length=64):
    return isinstance(value, str) and bool(re.fullmatch(rf"[0-9a-f]{{{length}}}", value))


def parse_time(value):
    require(isinstance(value, str) and value.endswith("Z"), "timestamps must be UTC")
    return datetime.fromisoformat(value[:-1] + "+00:00")


def validate(data, commit, now):
    exact(data, ("schema", "commit", "connector_sha256", "deployment_sha256", "risk_policy_sha256",
                 "uat", "canary", "issued_at", "expires_at", "findings"))
    require(data["schema"] == "pg-qualification/v1" and digest(commit, 40) and
            data["commit"] == commit, "qualification does not match the requested commit")
    for name in ("connector_sha256", "deployment_sha256", "risk_policy_sha256"):
        require(digest(data[name]), "invalid deployment identity")
    issued, expires = map(parse_time, (data["issued_at"], data["expires_at"]))
    require(issued <= now < expires, "qualification outside validity window")
    previous_end = None
    for environment, scenarios in (("uat", UAT), ("canary", LIVE)):
        run = data[environment]
        exact(run, ("start", "end", "checks"))
        start, end = map(parse_time, (run["start"], run["end"]))
        require(start < end <= issued and (previous_end is None or previous_end <= start),
                "invalid test run timeline")
        previous_end = end
        exact(run["checks"], scenarios)
        for scenario in scenarios:
            check = run["checks"][scenario]
            exact(check, ("passed", "observations", "evidence_sha256"))
            require(check["passed"] is True and type(check["observations"]) is int and
                    check["observations"] > 0 and digest(check["evidence_sha256"]),
                    "missing or failed qualification check: " + scenario)
    exact(data["findings"], ZERO_FINDINGS)
    require(all(type(value) is int and value == 0 for value in data["findings"].values()),
            "qualification contains unresolved exceptions")


def unique(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "duplicate evidence key")
        result[key] = value
    return result


def verify(commit, evidence, signature, public_key):
    payload = evidence.read_bytes()
    require(0 < len(payload) <= 64 * 1024, "invalid evidence length")
    # Compare the Ed25519 SubjectPublicKeyInfo prefix defined by RFC 8410.
    key_der = subprocess.run(["openssl", "pkey", "-pubin", "-in", str(public_key),
                              "-outform", "DER"], capture_output=True, check=True).stdout
    require(len(key_der) == 44 and key_der.startswith(bytes.fromhex("302a300506032b6570032100")),
            "expected an Ed25519 qualification authority")
    with tempfile.TemporaryDirectory() as temp:
        signed = Path(temp) / "evidence"
        signed.write_bytes(payload)
        result = subprocess.run(["openssl", "pkeyutl", "-verify", "-pubin", "-inkey", str(public_key),
                                 "-rawin", "-in", str(signed), "-sigfile", str(signature)],
                                capture_output=True)
    require(result.returncode == 0, "qualification signature verification failed")
    validate(json.loads(payload, object_pairs_hook=unique), commit, datetime.now(UTC))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--commit", required=True)
    for name in ("evidence", "signature", "public-key"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    try:
        verify(args.commit, args.evidence, args.signature, args.public_key)
    except (OSError, ValueError, OverflowError, subprocess.SubprocessError) as error:
        print(f"release qualification rejected: {error}", file=sys.stderr)
        return 1
    print(f"Verified private qualification for {args.commit}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
