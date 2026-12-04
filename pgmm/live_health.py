"""Local heartbeat for a single-owner Hummingbot live strategy."""

import argparse
import json
import os
import tempfile
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path

# Detailed exceptions, exchange payloads and venue order IDs stay in the journal.
_HALT_CATEGORIES = {
    "account audit": "account_audit",
    "operator stop": "operator_stop",
    "marked strategy loss": "loss_limit",
    "unresolved order": "startup_reconciliation",
    "order submission acknowledgement": "submission_timeout",
    "cancel acknowledgement": "cancel_timeout",
    "ambiguous connector failure": "connector_failure",
    "reconcile": "receipt_reconciliation",
    "tick failure": "tick_failure",
}
_FLAGS = ("enabled", "maker_ready", "hedge_ready", "maker_stale", "hedge_stale", "draining")


def _now_ms():
    return time.time_ns() // 1_000_000


def _category(reason):
    if not reason:
        return None
    return next((code for prefix, code in _HALT_CATEGORIES.items() if reason.startswith(prefix)), "strategy_halt")


def _state(data, now_ms):
    if data["lifecycle"] != "running":
        return data["lifecycle"]
    if data["halt_reason"]:
        return "halted"
    if not data["enabled"]:
        return "disabled"
    if data.get("account_audit") in ("waiting", "mismatch"):
        return "account_audit_" + data["account_audit"]
    if data.get("account_audit") == "matched":
        if now_ms < data["audit_cutoff_ms"]:
            return "clock_mismatch"
        if now_ms > data["audit_valid_until_ms"]:
            return "account_audit_expired"
    if data["draining"]:
        return "draining"
    if not data["maker_ready"] or not data["hedge_ready"]:
        return "connector_unready"
    if data["maker_stale"] or data["hedge_stale"]:
        return "book_stale"
    if data["net_exposure"] is None or data["pending_orders"] is None:
        return "unreconciled"
    return "healthy"


def _valid(data):
    if not isinstance(data, dict):
        return False
    required = {
        "schema", "heartbeat_ms", "lifecycle", "halt_reason", "pending_orders",
        "net_exposure", *_FLAGS,
    }
    schema = data.get("schema")
    if type(schema) is not int or schema not in (1, 2):
        return False
    if schema == 2:
        required.update(("account_audit", "audit_cutoff_ms", "audit_valid_until_ms", "hedge_tier"))
    if required != data.keys():
        return False
    if schema == 2:
        status = data["account_audit"]
        if status not in ("disabled", "waiting", "matched", "mismatch"):
            return False
        if data["hedge_tier"] not in (None, "immediate", "internal", "partial", "urgent"):
            return False
        cutoff, expires = data["audit_cutoff_ms"], data["audit_valid_until_ms"]
        if cutoff is not None and (type(cutoff) is not int or cutoff < 0):
            return False
        if status == "matched":
            if cutoff is None or type(expires) is not int or expires < cutoff:
                return False
        elif expires is not None or (status == "disabled" and cutoff is not None):
            return False
    if type(data["heartbeat_ms"]) is not int or data["heartbeat_ms"] < 0:
        return False
    if data["lifecycle"] not in ("starting", "running", "stopped"):
        return False
    if data["halt_reason"] not in (*_HALT_CATEGORIES.values(), None, "strategy_halt"):
        return False
    if not all(type(data[k]) is bool for k in _FLAGS):
        return False
    if data["pending_orders"] is not None and (type(data["pending_orders"]) is not int or data["pending_orders"] < 0):
        return False
    if data["net_exposure"] is not None:
        try:
            if not isinstance(data["net_exposure"], str) or not Decimal(data["net_exposure"]).is_finite():
                return False
        except InvalidOperation:
            return False
    return True


class LiveHealth:
    """Publish after acquiring the LiveJournal lock for the canonical run path."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.drain_path = self.path.with_name(self.path.name + ".drain")
        self._last = {
            "enabled": False, "maker_ready": False, "hedge_ready": False,
            "maker_stale": True, "hedge_stale": True, "draining": False,
            "pending_orders": None, "net_exposure": None, "halt_reason": None,
        }
        self._write("starting", self._last)

    @property
    def drain_requested(self):
        return self.drain_path.exists()

    def _write(self, lifecycle, fields):
        payload = dict(fields, schema=2 if "account_audit" in fields else 1, lifecycle=lifecycle, heartbeat_ms=_now_ms())
        if not _valid(payload):
            raise ValueError("invalid health snapshot fields")
        name = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.path.parent, prefix=".pg-health-", delete=False,
            ) as stream:
                name = stream.name
                json.dump(payload, stream, separators=(",", ":"), allow_nan=False)
                stream.write("\n")
            os.replace(name, self.path)
        finally:
            if name is not None:
                Path(name).unlink(missing_ok=True)

    def publish(
        self, *, maker_ready: bool, hedge_ready: bool, maker_stale: bool, hedge_stale: bool,
        pending_orders: int | None, net_exposure: Decimal | None, halt_reason: str | None,
        enabled: bool = True, draining: bool = False, account_audit: str = "disabled",
        audit_cutoff_ms: int | None = None, audit_valid_until_ms: int | None = None,
        hedge_tier: str | None = None,
    ):
        fields = {
            "maker_ready": maker_ready, "hedge_ready": hedge_ready,
            "maker_stale": maker_stale, "hedge_stale": hedge_stale,
            "pending_orders": pending_orders,
            "net_exposure": str(net_exposure) if net_exposure is not None else None,
            "halt_reason": _category(halt_reason), "enabled": enabled, "draining": draining,
        }
        if account_audit != "disabled" or hedge_tier is not None or audit_cutoff_ms is not None or audit_valid_until_ms is not None:
            fields.update(account_audit=account_audit, audit_cutoff_ms=audit_cutoff_ms,
                          audit_valid_until_ms=audit_valid_until_ms, hedge_tier=hedge_tier)
        self._write("running", fields)
        self._last = fields

    def close(self):
        self._write("stopped", self._last)


def read_health(path: Path, max_age_ms: int = 10000, *, now_ms: int | None = None) -> dict:
    if type(max_age_ms) is not int or max_age_ms <= 0:
        raise ValueError("max_age_ms must be a positive integer")
    try:
        with Path(path).open(encoding="utf-8") as stream:
            data = json.load(stream)
    except (OSError, ValueError):
        return {"state": "unavailable"}
    if not _valid(data):
        return {"state": "invalid_snapshot"}
    current = _now_ms() if now_ms is None else now_ms
    age = current - data["heartbeat_ms"]
    if age < 0:
        state = "clock_mismatch"
    elif age > max_age_ms:
        state = "heartbeat_expired"
    else:
        state = _state(data, current)
    return {**data, "age_ms": age, "state": state}


def main(argv=None):
    cli = argparse.ArgumentParser(description="Check a local PG live heartbeat (exit 0 when healthy).")
    cli.add_argument("path", type=Path, help="worker health JSON path on the shared data volume")
    cli.add_argument("--max-age-ms", type=int, default=10000)
    args = cli.parse_args(argv)
    if args.max_age_ms <= 0:
        cli.error("--max-age-ms must be positive")
    result = read_health(args.path, args.max_age_ms)
    print(json.dumps(result, sort_keys=True))
    return 0 if result["state"] == "healthy" else 1


if __name__ == "__main__":
    raise SystemExit(main())
