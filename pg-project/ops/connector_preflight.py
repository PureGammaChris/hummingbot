"""Offline Hummingbot spot-driver discovery and payload-contract inspection."""

import argparse
import asyncio
import json
from decimal import Decimal
from unittest.mock import AsyncMock, patch

from bidict import bidict

from hummingbot.client.config.config_helpers import get_connector_class
from hummingbot.client.settings import AllConnectorSettings, ConnectorType
from hummingbot.connector.exchange_py_base import ExchangePyBase
from hummingbot.core.data_type.common import OrderType, TradeType
from pgmm.live_topology import validate_pair

PAIR = "ETH-USDT"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def discover(name):
    setting = AllConnectorSettings.get_connector_settings().get(name)
    require(setting is not None, f"undiscovered connector: {name}")
    require(setting.type == ConnectorType.Exchange and setting.centralised, f"{name}: expected centralised spot")
    cls = get_connector_class(name)
    require(issubclass(cls, ExchangePyBase), f"{name}: incompatible base class")
    for method in ("buy", "sell", "cancel", "get_order_book", "get_available_balance", "_place_order",
                   "_place_cancel", "_request_order_status", "_format_trading_rules"):
        require(callable(getattr(cls, method, None)), f"{name}: missing {method}")
    return cls, {"connector": name, "class": cls.__module__ + "." + cls.__name__, "spot_driver_discovered": True}


async def check(role, name):
    cls, report = discover(name)
    require(name == {"maker": "binance", "hedge": "kucoin"}[role], f"{role}/{name}: no reviewed payload profile")
    if role == "maker":
        connector = cls("", "", trading_required=False, trading_pairs=[PAIR])
        wire_symbol = "ETHUSDT"
        order_type = OrderType.LIMIT_MAKER
        path = "/order"
        response = {"orderId": 42, "transactTime": 1000}
        market = {"symbols": [{"symbol": wire_symbol, "status": "TRADING", "permissionSets": [["SPOT"]],
                               "filters": [{"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                                           {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.002"},
                                           {"filterType": "MIN_NOTIONAL", "minNotional": "5"}]}]}
    else:
        connector = cls("", "", "", trading_required=False, trading_pairs=[PAIR])
        wire_symbol = PAIR
        order_type = OrderType.LIMIT
        path = "/api/v1/orders"
        response = {"data": {"orderId": "42"}}
        market = {"data": [{"symbol": wire_symbol, "enableTrading": True, "baseMinSize": "0.002",
                            "baseMaxSize": "1000", "priceIncrement": "0.01", "baseIncrement": "0.001",
                            "quoteIncrement": "0.001", "quoteMinSize": "5"}]}

    connector._set_trading_pair_symbol_map(bidict({wire_symbol: PAIR}))
    require(order_type in connector.supported_order_types(), f"{name}: missing {order_type.name}")
    rules = await connector._format_trading_rules(market)
    require(len(rules) == 1 and rules[0].trading_pair == PAIR, f"{name}: instrument parsing failed")
    rule = rules[0]
    increments = (rule.min_price_increment, rule.min_base_amount_increment, rule.min_order_size, rule.min_notional_size)
    require(increments == tuple(map(Decimal, ("0.01", "0.001", "0.002", "5"))), f"{name}: unexpected rule units")
    for side in (TradeType.BUY, TradeType.SELL):
        identifier = "preflight-" + side.name.lower()
        with patch.object(connector, "_api_post", new=AsyncMock(return_value=response)) as transport:
            exchange_id, _ = await connector._place_order(identifier, PAIR, Decimal("0.100"), side, order_type,
                                                         Decimal("2000.00"))
            transport.assert_awaited_once()
            request = transport.await_args.kwargs
        if role == "maker":
            expected = {"type": "LIMIT_MAKER", "symbol": wire_symbol, "side": side.name,
                        "quantity": "0.100", "price": "2000.00", "newClientOrderId": identifier}
        else:
            expected = {"type": "limit", "symbol": wire_symbol, "side": side.name.lower(),
                        "size": "0.100", "price": "2000.00", "clientOid": identifier}
        require(request.get("is_auth_required") is True and request.get("path_url") == path, f"{name}: order route changed")
        require(request.get("data") == expected and exchange_id == "42", f"{name}: payload or returned ID mismatch")
    report.update(role=role, order_type=order_type.name, buy_and_sell_payloads="passed", rule_parser="passed",
                  transport="offline fixture", reconciliation="requires authenticated venue execution history")
    return report


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--maker", default="binance")
    parser.add_argument("--hedge", default="kucoin")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--uat-pair", action="store_true", help="inspect both private UAT drivers without authenticating")
    modes.add_argument("--discover-only", metavar="NAME", help="inspect driver class only")
    args = parser.parse_args()
    try:
        if args.discover_only:
            reports = [discover(args.discover_only)[1]]
        elif args.uat_pair:
            validate_pair("uat", args.maker, args.hedge)
            reports = []
            for role, name in (("maker", args.maker), ("hedge", args.hedge)):
                cls, report = discover(name)
                for hook in ("pg_confirm_cancel_quantity", "pg_confirm_no_open_orders"):
                    require(callable(getattr(cls, hook, None)), f"{name}: missing private {hook}")
                report.update(role=role, execution_environment="checked on authenticated driver at startup",
                              transport="offline class discovery")
                reports.append(report)
        else:
            reports = [await check("maker", args.maker), await check("hedge", args.hedge)]
    except (KeyError, ValueError) as exc:
        parser.exit(1, f"preflight failed: {exc}\n")
    print(json.dumps(reports, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
