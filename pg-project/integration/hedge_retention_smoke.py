"""Verify retained maker quotes, partial covering, timeout and drain via the offline private connector."""

import asyncio
from decimal import Decimal as D

from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, TokenAmount
from hummingbot.core.web_assistant.connections.connections_factory import ConnectionsFactory
from live_smoke import complete, load_strategy, settle, tick
from private_gateway_smoke import session, stream_match


async def exercise(adapter, settings, mode):
    policy = {"internal_limit": ".006" if mode == "partial" else ".025", "partial_ratio": ".5", "max_wait_ms": 3000}
    async with session(adapter, settings | {"hedge_retention": policy}) as rig:
        initial_buy = rig.maker_id("BUY")
        await complete(rig.maker, initial_buy, 101)
        rig.maker.terminal_matches[rig.maker_id("SELL")] = D(0)
        await rig.step(102)
        if mode == "partial":
            await rig.step(102)
            assert rig.strategy._hedge_tier == "partial"
            rig.assert_hedges([("sell", D(".005"))])
            return
        rig.assert_hedges([])
        assert rig.strategy._hedge_tier == "internal"
        # Filled maker was replaced despite having inventory above the dust limit.
        assert len(rig.wire.maker) == 3, (rig.wire.maker, rig.strategy._fault)
        for row in rig.wire.maker:
            if row["newClientOrderId"] != initial_buy:
                rig.maker.terminal_matches[row["newClientOrderId"]] = D(0)
        if mode == "drain":
            rig.strategy._health.drain_path.touch()
            decision_time = 103
        else:
            decision_time = 104
        await rig.step(decision_time)
        await rig.step(decision_time)
        assert rig.strategy._hedge_tier == "urgent"
        rig.assert_hedges([("sell", D(".01"))])
        assert not rig.strategy._fault


async def fee_bounded_inventory(adapter, settings):
    async with session(adapter, settings | {"max_net_base": ".01"}) as rig:
        assert all(D(o["quantity"]) == D(".009") for o in rig.wire.maker)
        sell = rig.maker_id("SELL")
        base_fee = AddedToCostTradeFee(flat_fees=[TokenAmount("ETH", D(".000009"))])
        stream_match(rig.maker, sell, D(".009"), "sell-with-base-fee", fee=base_fee)
        assert rig.snapshot().net_position == D("-.009009")
        assert abs(rig.snapshot().net_position) <= rig.strategy.config.max_net_base


async def local_limit_before_dispatch(adapter, settings):
    params = settings | {"max_maker_deviation": ".01001"}
    async with session(adapter, params, defer_first_quotes=True) as rig:
        tick(rig.strategy, 101, update_books=True)
        queued = rig.strategy._journal.active_orders()
        assert len(queued) == 2 and all(o.quantity == D(".01") for o in queued)
        # The connector publishes a wallet adjustment between reservation and send.
        rig.maker._account_balances["ETH"] += D(".0001")
        await settle()
        assert [row["side"] for row in rig.wire.maker] == ["SELL"]
        bid = next(o for o in queued if o.side == "buy")
        assert rig.strategy._journal.get_order(bid.client_id).status == "rejected"
        await rig.step(102)
        assert [(r["side"], D(r["quantity"])) for r in rig.wire.maker] == [("SELL", D(".01")), ("BUY", D(".009"))]
        assert not rig.strategy._fault


async def main():
    adapter, settings = load_strategy()
    try:
        await fee_bounded_inventory(adapter, settings)
        await local_limit_before_dispatch(adapter, settings)
        for mode in ("partial", "timeout", "drain"):
            await exercise(adapter, settings, mode)
    finally:
        await ConnectionsFactory().close()
    print("Verified opt-in inventory retention, bounded partial cover, time escalation, and operator drain.")


if __name__ == "__main__":
    asyncio.run(main())
