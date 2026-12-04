"""Authenticated terminal cancel checks at the Hummingbot 2.18 spot transport boundary."""

from decimal import Decimal
from urllib.parse import quote

from .live_journal import LiveOrder


def _amount(value):
    if not isinstance(value, (int, str, Decimal)) or isinstance(value, bool):
        raise ValueError("expected an exact venue amount")
    number = Decimal(value)
    if not number.is_finite() or number < 0:
        raise ValueError("invalid venue amount")
    return number


async def confirmed_cancel_quantity(venue, order: LiveOrder) -> Decimal:
    """Return authoritative gross filled base quantity, only for proven terminal cancels.

    Transport, missing/mismatched data and unreviewed connectors raise. The caller
    must retain the reservation until its execution journal matches this quantity.
    """
    if venue.name != order.venue:
        raise ValueError("cancel reconciliation connector mismatch")
    if venue.name not in {"binance", "kucoin"}:
        confirm = getattr(venue, "pg_confirm_cancel_quantity", None)
        if not callable(confirm):
            raise ValueError("missing private terminal-order confirmation hook")
        gross = await confirm(order)
        if not isinstance(gross, Decimal):
            raise ValueError("private terminal-order hook must return a Decimal")
    else:
        symbol = await venue.exchange_symbol_associated_to_pair(trading_pair=order.symbol)
        if venue.name == "binance":
            params = {"symbol": symbol, "origClientOrderId": order.client_id}
            data = await venue._api_get(path_url="/order", params=params, is_auth_required=True)
            terminal = data["status"] in {"CANCELED", "EXPIRED", "EXPIRED_IN_MATCH"}
            client_id, exchange_id = data["clientOrderId"], data["orderId"]
            size, gross = data["origQty"], data["executedQty"]
        else:
            if not order.exchange_id:
                raise ValueError("KuCoin cancellation requires an acknowledged exchange order ID")
            # The default KuCoin spot driver and the HFT domain expose different order endpoints.
            if getattr(venue, "domain", None) != "main":
                raise ValueError("unsupported KuCoin reconciliation domain")
            result = await venue._api_get(path_url="/api/v1/orders/" + quote(order.exchange_id, safe=""),
                                          limit_id="GetOrders", is_auth_required=True)
            data = result["data"]
            terminal = data["isActive"] is False and data["cancelExist"] is True
            client_id, exchange_id = data["clientOid"], data["id"]
            size, gross = data["size"], data["dealSize"]
        if not terminal or client_id != order.client_id or data["symbol"] != symbol:
            raise ValueError("terminal status, client order ID or symbol mismatch")
        if not exchange_id or (order.exchange_id is not None and str(exchange_id) != order.exchange_id):
            raise ValueError("missing or mismatched exchange order ID")
        if data["side"].lower() != order.side or _amount(size) != order.quantity:
            raise ValueError("terminal order side or original quantity mismatch")

    gross = _amount(gross)
    if gross > order.quantity:
        raise ValueError("terminal cumulative executions exceed requested quantity")
    return gross


async def confirm_clear_open_orders(venue, pair: str) -> None:
    """Prove this account has no open order on the pair before enabling either venue.

    A nonempty page or inconsistent / incomplete response blocks startup. The
    probe only reads account state; clearing unmanaged orders is an operator task.
    """
    if venue.name not in {"binance", "kucoin"}:
        confirm = getattr(venue, "pg_confirm_no_open_orders", None)
        if not callable(confirm) or await confirm(pair) is not True:
            raise ValueError("private driver did not confirm an empty account order list")
        return
    symbol = await venue.exchange_symbol_associated_to_pair(trading_pair=pair)
    if venue.name == "binance":
        # v2.18 has no /openOrders bucket. The /account bucket conservatively
        # charges weight 20 to the shared request pool for this one-symbol read.
        result = await venue._api_get(path_url="/openOrders", params={"symbol": symbol},
                                      limit_id="/account", is_auth_required=True)
        if not isinstance(result, list) or result:
            raise ValueError("Binance open-order query did not prove an empty list")
        return
    if getattr(venue, "domain", None) != "main":
        raise ValueError("unsupported KuCoin open-order domain")
    result = await venue._api_get(path_url="/api/v1/orders",
                                  params={"symbol": symbol, "status": "active", "currentPage": 1, "pageSize": 50},
                                  is_auth_required=True)
    if result.get("code") != "200000":
        raise ValueError("KuCoin open-order query failed")
    data = result["data"]
    for field in ("currentPage", "pageSize", "totalNum", "totalPage"):
        if type(data.get(field)) is not int:
            raise ValueError("KuCoin open-order pagination fields missing or invalid")
    if (data["currentPage"] != 1 or data["pageSize"] != 50 or data["totalPage"] not in (0, 1)
            or data["totalNum"] != 0 or data.get("items") != []):
        raise ValueError("KuCoin open-order query did not prove an empty result")
