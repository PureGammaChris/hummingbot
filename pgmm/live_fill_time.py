"""Resolve an Hummingbot spot strategy callback to its exchange execution clock."""

from decimal import Decimal


def _millis(seconds):
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float, Decimal)):
        raise ValueError("expected numeric execution time in UTC seconds")
    stamp = Decimal(str(seconds))
    if not stamp.is_finite() or not 0 <= stamp < Decimal(2**63) / 1000:
        raise ValueError("invalid execution time")
    return int(stamp * 1000)


def native_execution_time_ms(venue, event, order) -> int | None:
    """Return the verified venue execution time, or None when its proof is absent."""
    side = event.trade_type.name.lower()
    tid = str(event.exchange_trade_id)
    if (not event.exchange_trade_id or venue.name != order.venue or event.order_id != order.client_id
            or event.trading_pair != order.symbol or side != order.side):
        raise ValueError("unmatched execution callback")
    tracker = getattr(venue, "_order_tracker", None)
    tracked = None
    if tracker is not None:
        # all_fillable_orders materializes all three collections for every fill.
        tracked = (tracker.fetch_tracked_order(order.client_id)
                   or tracker.fetch_cached_order(order.client_id)
                   or tracker.fetch_lost_order(client_order_id=order.client_id))
    update = tracked.order_fills.get(event.exchange_trade_id) if tracked is not None else None
    if update is None and tracked is not None and type(event.exchange_trade_id) is not str:
        update = tracked.order_fills.get(tid)
    if update is None:
        return None

    if (str(update.trade_id) != tid or update.client_order_id != order.client_id
            or update.trading_pair != order.symbol or tracked.trade_type.name.lower() != side
            or update.fill_price != event.price or update.fill_base_amount != event.amount):
        raise ValueError("native execution identity or fill terms conflict with strategy callback")
    if not update.exchange_order_id:
        raise ValueError("native execution is missing its exchange order ID")
    for identity in (order.exchange_id, event.exchange_order_id, tracked.exchange_order_id):
        if identity and str(identity) != str(update.exchange_order_id):
            raise ValueError("native execution conflicts with exchange order ID")
    return _millis(update.fill_timestamp)
