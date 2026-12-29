"""Webhook4 order lifecycle. Only submit() may send a POST."""
import time
import threading
import uuid
from decimal import Decimal, InvalidOperation

from app.clients.upbit_client import LookupFailure, OrderRejected, get_upbit_client
from app.services import state

PROFILE = "webhook4"
QUERY_BUDGET = 8.0


_cash_lock = threading.Lock()
wake_recovery = threading.Event()


def _reserve(client, order):
    with _cash_lock:
        available, locked, rate = client.buying_power(order["market"])
        order.update(fee_rate=str(rate), exchange_balance=str(available),
                     exchange_locked=str(locked))
        state.begin_order(order)


def submit(client, symbol, side, **details):
    order = dict(market=symbol, side=side, identifier=uuid.uuid4().hex,
                 uuid=None, phase="submitting", created_at=time.time(), **details)
    if side == "bid":
        _reserve(client, order)
    else:
        state.begin_order(order)
    try:
        try:
            reply = client.submit_market(order)
        except OrderRejected as exc:
            order.update(phase="rejected", rejection=str(exc))
            state.record_order(order, complete=True)
            return dict(status="rejected", reason="exchange_rejected", message=str(exc))
        except LookupFailure as exc:
            raise RuntimeError(f"Order held: {exc}") from None
        if reply and reply.get("uuid"):
            _identify(order, reply, receipt=True)
            state.record_order(order)
        elif side == "bid":
            state.finish_bid(order["identifier"])
        return resolve(client, order, first_delay=.5)
    except Exception:
        wake_recovery.set()
        raise
    finally:
        if side == "bid":
            state.finish_bid(order["identifier"])


def _identify(order, reply, receipt=False):
    if not isinstance(reply, dict) or not isinstance(reply.get("uuid"), str) or not reply["uuid"]:
        raise RuntimeError("Invalid order identity")
    for field in ("market", "side", "identifier"):
        if (not receipt or field in reply) and reply.get(field) != order[field]:
            raise RuntimeError("Order identity mismatch")
    if order["uuid"] and order["uuid"] != reply["uuid"]:
        raise RuntimeError("Order UUID mismatch")
    order.update(uuid=reply["uuid"], phase="accepted")


def quantity(value):
    try:
        value = Decimal(str(value))
    except InvalidOperation:
        raise RuntimeError("Invalid fill value") from None
    if not value.is_finite() or value < 0:
        raise RuntimeError("Invalid fill value")
    return value


def store_number(value):
    # Preserve integer compatibility and avoid JSON float rounding.
    return int(value) if value == int(value) else str(value)


def _settle(client, order, reply):
    status = reply.get("state")
    if status not in ("wait", "watch", "done", "cancel"):
        raise RuntimeError("Unknown order state")
    trades = reply.get("trades")
    if trades is None or (not trades and "executed_volume" not in reply):
        return
    if not isinstance(trades, list):
        raise RuntimeError("Invalid trades")
    qty = quantity(reply.get("executed_volume"))
    prior = tuple(quantity(order.get("applied_" + k, 0)) for k in ("volume", "funds", "fee"))
    if qty < max(prior[0], quantity(order.get("executed_volume", 0))):
        raise RuntimeError("Cumulative fill decreased")
    if reply.get("trades_count", len(trades)) != len(trades):
        return
    terminal = status in ("done", "cancel")
    if not qty:
        if trades:
            raise RuntimeError("Unexpected trades")
        if status == "cancel" and quantity(reply.get("paid_fee")) == 0:
            order.update(phase="cancelled", exchange_state=status)
            state.record_order(order, complete=True)
            raise RuntimeError("Order cancelled without execution")
        return
    if not trades:
        return

    total = funds = Decimal(0)
    ids = set()
    for trade in trades:
        price, volume, amount = (quantity(trade.get(k)) for k in ("price", "volume", "funds"))
        if not price or not volume or not amount or abs(price * volume - amount) >= Decimal("1e-8"):
            raise RuntimeError("Inconsistent trade funds")
        if trade.get("uuid"):
            if trade["uuid"] in ids:
                raise RuntimeError("Duplicate trade")
            ids.add(trade["uuid"])
        total += volume
        funds += amount
    if total != qty or ("executed_funds" in reply and quantity(reply["executed_funds"]) != funds):
        return
    fee = quantity(reply.get("paid_fee"))
    if funds < prior[1] or fee < prior[2] or (qty == prior[0] and (funds, fee) != prior[1:]):
        raise RuntimeError("Inconsistent cumulative settlement")
    if status == "done" and reply.get("remaining_volume") is not None and quantity(reply["remaining_volume"]):
        return
    symbol = order["market"]
    avg = funds / qty
    observed_qty = quantity(order.get("executed_volume", 0))
    order.update(exchange_state=status, executed_volume=str(qty), average_price=str(avg),
                 phase="completed" if terminal else "partial")
    if order["side"] == "bid":
        if (funds > order["amount"] or funds + fee > quantity(order["reserved_krw"])
                or funds + fee > quantity(order["current_capital"])):
            raise RuntimeError("Fill exceeds order amount")
        if "observed_funds" in order:
            observed = (quantity(order["observed_funds"]), quantity(order["observed_fee"]))
            if (funds < observed[0] or fee < observed[1] or
                    (qty == observed_qty and (funds, fee) != observed)):
                raise RuntimeError("Inconsistent cumulative bid")
        if not terminal:
            order.update(observed_funds=str(funds), observed_fee=str(fee))
            return
        order.update(applied_volume=str(qty), applied_funds=str(funds), applied_fee=str(fee))
        state.commit_cycle_buy(order, store_number(avg), store_number(qty))
        if status == "cancel" and funds < order["amount"]:
            # Upbit truncates market buy volume to 8 decimals. Require dust at every fill price.
            residual = order["amount"] - funds
            unit = Decimal("1e-8")
            if any(residual >= quantity(t["price"]) * unit or quantity(t["volume"]) % unit
                   for t in trades):
                raise RuntimeError("Partial purchase settled; residual budget released")
        return dict(status="ok", entry_price=float(avg), volume=float(qty))

    held = quantity(order["held_volume"])
    left = held - qty
    if (left < 0 or quantity(order["volume"]) != held or
            (reply.get("remaining_volume") is not None and quantity(reply["remaining_volume"]) != left)):
        raise RuntimeError("Inconsistent sell quantity")
    if not terminal and not left:
        return
    if not terminal and qty == prior[0]:
        return

    # Calculate cumulative basis from the original lot, never from rounded increments.
    basis, buy_fee = quantity(order.get("buy_funds")), quantity(order.get("buy_fee"))
    allocated = basis * qty / held if left else basis
    allocated_fee = buy_fee * qty / held if left else buy_fee
    pnl = funds - fee - allocated - allocated_fee
    capital = quantity(order["current_capital"]) + pnl
    if terminal and not left and order["close_after"]:
        for delay in (0, .2, .5):
            if delay:
                time.sleep(delay)
            if not any(client.asset_balance(symbol)):
                break
        else:
            raise RuntimeError("CLOSE held: residual exchange asset")
    updated = dict(order, applied_volume=str(qty), applied_funds=str(funds), applied_fee=str(fee),
                   allocated_funds=str(allocated), allocated_fee=str(allocated_fee), realized_pnl=str(pnl))
    state.commit_cycle_sell(updated, prior, store_number(capital), store_number(left),
                            str(basis - allocated), str(buy_fee - allocated_fee), terminal)
    order.update(updated)
    if not terminal:
        return
    if left:
        raise RuntimeError("Partial sale settled; residual position retained")
    return dict(status="ok", pnl=float(pnl), executed_volume=float(qty),
                avg_sell_price=float(avg), current_capital=float(capital))


def resolve(client, order, first_delay=0):
    deadline = time.monotonic() + QUERY_BUDGET
    reason = "execution not confirmed"
    for delay in (first_delay, .3, .7):
        if time.monotonic() + delay >= deadline:
            break
        if delay:
            time.sleep(delay)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            reply = client.lookup_intent(order, remaining)
        except LookupFailure as exc:
            reason = str(exc)
            if not reason.startswith(("GET HTTP 5", "GET HTTP 404", "GET connect timeout",
                                      "GET read timeout", "GET transport error")):
                break
            continue
        known = order["uuid"]
        _identify(order, reply)
        if not known:
            state.record_order(order)
        result = _settle(client, order, reply)
        if result:
            return result
        reason = "execution not confirmed"
        if not order.get("applied_volume") and order["phase"] == "partial":
            state.record_order(order)
    raise RuntimeError(f"Order held: {reason}")


def recover_pending(*, startup=True):
    from app.services.webhook4 import _get_symbol_lock
    pending = state.pending_orders()
    next_delay = None
    for symbol, snapshot in pending.items():
        if snapshot["phase"] == "review":
            continue
        lock = _get_symbol_lock(symbol)
        if not lock.acquire(blocking=False):
            next_delay = min(next_delay or 5, 5)
            continue
        try:
            order = state.pending_orders().get(symbol)
            if not order or order["identifier"] != snapshot["identifier"]:
                continue
            delay = order.get("next_check", order["created_at"] + 5) - time.time()
            if not startup and delay > 0:
                next_delay = min(next_delay or delay, delay)
                continue
            try:
                resolve(get_upbit_client(webhook4=True), order)
            except Exception as exc:
                current = state.pending_orders().get(symbol)
                if not current:
                    continue
                reason = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
                attempts = current.get("recoveries", 0) + 1
                current.update(recoveries=attempts, recovery_error=reason)
                if attempts >= 5 or time.time() - current["created_at"] >= 900:
                    current["phase"] = "review"
                else:
                    delay = (15, 30, 60, 120)[attempts - 1]
                    current["next_check"] = time.time() + delay
                    next_delay = min(next_delay or delay, delay)
                state.record_order(current)
                print(f"[webhook4 recovery] {symbol} {current['phase']}: {reason}")
                if reason.startswith(("Order held: GET HTTP 401", "Order held: GET HTTP 403",
                                      "Order held: GET HTTP 429", "Ledger write failed")):
                    next_delay = min(next_delay or 15, 15)
                    break
        finally:
            lock.release()
    return next_delay


def recovery_loop(stop):
    delay = 0
    while not stop.is_set():
        wake_recovery.wait(delay)
        wake_recovery.clear()
        if stop.is_set():
            return
        try:
            delay = recover_pending(startup=False)
        except Exception as exc:
            print(f"[recovery suspended] {type(exc).__name__}")
            delay = None
