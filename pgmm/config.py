"""Load exact-decimal paper replay settings from TOML."""

import tomllib
from dataclasses import fields, replace
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .replay import ReplayConfig


def _overrides(settings, values, section, *, exclude=()):
    if not isinstance(values, dict):
        raise ValueError(f"{section} must be a TOML table")
    allowed = {field.name for field in fields(settings)}.difference(exclude)
    parsed = {}
    for key, value in values.items():
        name = f"{section}.{key}"
        if key not in allowed:
            raise ValueError(f"unknown configuration key: {name}")
        default = getattr(settings, key)
        if isinstance(default, Decimal):
            if type(value) not in (int, str, Decimal):
                raise ValueError(f"{name} must be a decimal number")
            try:
                value = Decimal(value)
            except InvalidOperation as exc:
                raise ValueError(f"{name} must be a decimal number") from exc
            if not value.is_finite():
                raise ValueError(f"{name} must be finite")
        elif type(value) is not type(default):
            raise ValueError(f"{name} must be of type {type(default).__name__}")
        parsed[key] = value
    return parsed


def load_config(path: Path) -> ReplayConfig:
    """Load a partial configuration, preserving replay defaults for omitted keys."""
    with path.open("rb") as stream:
        config = tomllib.load(stream, parse_float=Decimal)
    unknown = config.keys() - {"session", "quotes", "hedge"}
    if unknown:
        raise ValueError(f"unknown configuration section: {', '.join(sorted(unknown))}")
    base = ReplayConfig()
    session = _overrides(base, config.get("session", {}), "session", exclude=("quotes", "hedge"))
    quotes = replace(base.quotes, **_overrides(base.quotes, config.get("quotes", {}), "quotes"))
    hedge = replace(base.hedge, **_overrides(base.hedge, config.get("hedge", {}), "hedge"))
    result = replace(base, **session, quotes=quotes, hedge=hedge)
    if not result.symbol.strip():
        raise ValueError("session.symbol must be nonempty")
    if not -10_000 < result.maker_fee_bps < 10_000:
        raise ValueError("session.maker_fee_bps must be between -10000 and 10000 (exclusive)")
    return result
