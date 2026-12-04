"""Verify retained maker quotes, partial covering, timeout and drain via the offline private connector."""

import asyncio
from decimal import Decimal as D

from hummingbot.core.web_assistant.connections.connections_factory import ConnectionsFactory
from live_smoke import complete, load_strategy
from private_gateway_smoke import session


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


async def main():
    adapter, settings = load_strategy()
    try:
        for mode in ("partial", "timeout", "drain"):
            await exercise(adapter, settings, mode)
    finally:
        await ConnectionsFactory().close()
    print("Verified opt-in inventory retention, bounded partial cover, time escalation, and operator drain.")


if __name__ == "__main__":
    asyncio.run(main())
