"""Validate which authenticated spot sessions may share a strategy worker."""

from pathlib import Path


REFERENCE_ROLES = {"binance": "maker", "kucoin": "hedge"}


def validate_pair(environment: str, maker: str, hedge: str) -> None:
    if environment not in {"uat", "live"}:
        raise ValueError("execution_environment must be uat or live")
    if maker == hedge:
        raise ValueError("maker and hedge must have distinct connector names")
    for role, name in (("maker", maker), ("hedge", hedge)):
        if name.endswith(("_paper_trade", "_perpetual")):
            raise ValueError(f"{role} requires a native spot connector")
        if name in REFERENCE_ROLES:
            if environment != "live" or REFERENCE_ROLES[name] != role:
                raise ValueError(f"{name} is qualified only as a live {REFERENCE_ROLES[name]} connector")


def validate_session(driver, environment: str, role: str) -> None:
    """The private driver declares the environment of its effective authenticated session."""
    if driver.name in REFERENCE_ROLES:
        if environment != "live" or REFERENCE_ROLES[driver.name] != role:
            raise ValueError("reference connector does not match the configured environment and role")
        return
    if getattr(driver, "pg_execution_environment", None) != environment:
        raise ValueError(f"{driver.name}: private session environment does not match {environment}")
    flag = {"maker": "pg_post_only_supported", "hedge": "pg_bounded_limit_supported"}[role]
    if getattr(driver, flag, False) is not True:
        raise ValueError(f"{driver.name}: missing reviewed {role} order semantics")
    for method in ("pg_confirm_cancel_quantity", "pg_confirm_no_open_orders"):
        if not callable(getattr(driver, method, None)):
            raise ValueError(f"{driver.name}: missing authenticated {method} hook")


def state_directory(root: Path, environment: str) -> Path:
    if environment == "live":
        return root
    if environment == "uat":
        return root / "pg-uat"
    raise ValueError("unknown execution environment")
