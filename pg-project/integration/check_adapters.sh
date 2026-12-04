#!/bin/sh
# Runs inside the pinned Hummingbot runtime with the checkout mounted at /repo.
set -eu
python /repo/pg-project/integration/hummingbot_smoke.py
python /repo/pg-project/integration/live_smoke.py
python /repo/pg-project/integration/private_gateway_smoke.py
python /repo/pg-project/integration/hedge_retention_smoke.py
python /repo/pg-project/integration/account_audit_smoke.py
python /repo/pg-project/integration/check_uat_topology.py

preflight=/repo/pg-project/ops/connector_preflight.py
python "$preflight" --maker binance --hedge kucoin
python "$preflight" --discover-only binance

expect_rejected() {
    result=0
    python "$preflight" "$@" || result=$?
    if [ "$result" -ne 1 ]; then
        echo "Expected preflight rejection (exit 1), received exit $result" >&2
        exit 1
    fi
}
expect_rejected --maker unknown_connector
expect_rejected --maker kucoin
