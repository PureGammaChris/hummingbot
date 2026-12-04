"""Decode one instrument's JSONL market events with exact decimal values."""

from __future__ import annotations

import json
from decimal import Decimal, InvalidOperation
from typing import TextIO


_FIELDS = {
    "book": {"seq", "bids", "asks"},
    "delta": {"seq", "bids", "asks"},
    "trade": {"id", "side", "price", "qty", "cohort"},
    "venue": {"name", "bid", "ask", "bid_depth", "ask_depth", "fee_bps"},
    "clock": set(),
}
_VENUE_OPTIONS = {
    "impact_bps", "qty_step", "min_notional", "buy_capacity", "sell_capacity", "available",
}
_MAX_SQLITE_INT = 2**63 - 1


def _object(pairs: list[tuple[str, object]]) -> dict:
    event = {}
    for key, value in pairs:
        if key in event:
            raise ValueError(f"repeated field {key!r}")
        event[key] = value
    return event


def _integer(value: object, field: str) -> int:
    if type(value) is not int or not 0 <= value <= _MAX_SQLITE_INT:
        raise ValueError(f"{field} must be a nonnegative 64-bit signed integer")
    return value


def _decimal(value: object, field: str) -> Decimal:
    if type(value) not in (str, Decimal, int):
        raise ValueError(f"{field} must be a decimal")
    try:
        number = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError(f"{field} must be a decimal") from exc
    # Bound exponent/precision before downstream fixed-point serialization.
    if not number.is_finite() or abs(number.as_tuple().exponent) > 128 or len(number.as_tuple().digits) > 38:
        raise ValueError(f"{field} outside supported decimal range")
    return number


def _size(value: object, field: str, *, allow_zero: bool = False) -> Decimal:
    number = _decimal(value, field)
    if number < 0 or (number == 0 and not allow_zero):
        raise ValueError(f"{field} must be {'nonnegative' if allow_zero else 'positive'}")
    return number


def _levels(value: object, field: str, delta: bool) -> tuple:
    if not isinstance(value, list):
        raise ValueError(f"{field} must be an array of [price, size] pairs")
    levels = {}
    for row in value:
        if not isinstance(row, list) or len(row) != 2:
            raise ValueError(f"{field} must contain [price, size] pairs")
        price = _size(row[0], f"{field} price")
        if price in levels:
            raise ValueError(f"repeated {field} price")
        levels[price] = _size(row[1], f"{field} size", allow_zero=delta)
    return tuple(levels.items())


def _label(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a nonempty string")
    return value


def _normalize(event: object) -> dict:
    if not isinstance(event, dict):
        raise ValueError("each line must contain a JSON object")
    kind = _label(event.get("type"), "type")
    if kind not in _FIELDS:
        raise ValueError(f"unknown event type {kind!r}")
    expected = _FIELDS[kind] | {"ts", "type"}
    allowed = expected | _VENUE_OPTIONS if kind == "venue" else expected
    missing = expected - event.keys()
    unexpected = event.keys() - allowed
    if missing or unexpected:
        raise ValueError(f"{kind} event has missing or unexpected fields {sorted(missing | unexpected)}")
    result = {"type": kind, "ts": _integer(event["ts"], "ts")}
    if kind in ("book", "delta"):
        result["seq"] = _integer(event["seq"], "seq")
        for key in ("bids", "asks"):
            result[key] = _levels(event[key], key, kind == "delta")
    elif kind == "trade":
        for key in ("id", "cohort"):
            result[key] = _label(event[key], key)
        if event["side"] not in ("buy", "sell"):
            raise ValueError("trade side must be buy or sell")
        result["side"] = event["side"]
        for key in ("price", "qty"):
            result[key] = _size(event[key], key)
    elif kind == "venue":
        result["name"] = _label(event["name"], "name")
        for key in ("bid", "ask", "bid_depth", "ask_depth"):
            result[key] = _size(event[key], key, allow_zero=key.endswith("_depth"))
        if result["bid"] > result["ask"]:
            raise ValueError("venue quote is crossed")
        result["fee_bps"] = _decimal(event["fee_bps"], "fee_bps")
        for key in ("impact_bps", "qty_step", "min_notional", "buy_capacity", "sell_capacity"):
            if key in event:
                result[key] = _size(event[key], key, allow_zero=key != "qty_step")
        if "available" in event:
            if type(event["available"]) is not bool:
                raise ValueError("venue available must be a JSON boolean")
            result["available"] = event["available"]
        if abs(result["fee_bps"] + result.get("impact_bps", 0)) >= 10_000:
            raise ValueError("absolute combined fee_bps and impact_bps must be less than 10000")
    return result


def load_tape(file: TextIO) -> list[dict]:
    """Validate the entire tape before returning events for deterministic replay."""
    events = []
    trades = {}
    watermark = -1
    for line_no, line in enumerate(file, 1):
        if not line.strip():
            continue
        try:
            event = _normalize(json.loads(line, parse_float=Decimal, object_pairs_hook=_object))
            if event["type"] == "trade":
                trade_id = event["id"]
                previous = trades.get(trade_id)
                if previous is not None:
                    if previous != event:
                        raise ValueError(f"conflicting trade ID {trade_id!r}")
                    continue
                trades[trade_id] = event
            if event["ts"] < watermark:
                raise ValueError("out-of-order timestamp")
            watermark = event["ts"]
            events.append(event)
        except (ValueError, InvalidOperation) as exc:
            raise ValueError(f"tape line {line_no}: {exc}") from exc
    return events
