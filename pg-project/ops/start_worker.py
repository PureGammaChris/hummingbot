"""Entrypoint for the private Hummingbot image, including its independent probe."""
import argparse
import os
from pathlib import Path
import sys

import yaml


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--probe", action="store_true")
    args = parser.parse_args()
    root = Path("/home/hummingbot")
    config = "pg_live_mm.yml"
    os.chdir(root)
    from scripts.pg_live_mm import PGLiveConfig
    cfg = PGLiveConfig.model_validate(yaml.safe_load((root / "conf/scripts" / config).read_text()))
    expected = os.environ.get("PG_EXECUTION_ENVIRONMENT")
    if expected is not None and expected != cfg.execution_environment:
        sys.exit("Strategy configuration does not match the deployment environment.")
    if args.probe:
        from pgmm.live_topology import state_directory
        stem = f"pg-{cfg.account_scope}-{cfg.maker_connector}-{cfg.hedge_connector}-{cfg.trading_pair}"
        health = state_directory(root / "data", cfg.execution_environment) / f"{stem}.health.json"
        os.execv(sys.executable, [sys.executable, "-m", "pgmm.live_health", str(health)])
    if not cfg.enabled:
        sys.exit("Operator configuration is disabled. No worker started.")
    password = Path("/run/secrets/hb_config_password").read_text().rstrip("\r\n")
    if not password:
        sys.exit("Configuration password file is empty.")
    os.environ["CONFIG_PASSWORD"] = password
    # Pass the V2 config through its native CLI entry point, preserving signal delivery.
    os.execv(sys.executable, [sys.executable, str(root / "bin/hummingbot_quickstart.py"),
                             "--v2", config, "--headless"])


if __name__ == "__main__":
    main()
