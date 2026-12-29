# app/services/webhook4.py

from decimal import Decimal, ROUND_DOWN
import re
import threading
import weakref


from app.clients.upbit_client import get_upbit_client
from app.services.config import COUNTER_UNIT, MAX_COUNTER
from app.services import orders
from app.services.state import close_cycle, trading_snapshot


PROFILE = "webhook4"
MIN_ORDER_KRW = 5100
MIN_SELL_KRW = 5000
_SYMBOL_PATTERN = re.compile(r"^KRW-[A-Z0-9]+$")
_symbol_locks = weakref.WeakValueDictionary()
_symbol_locks_guard = threading.RLock()


def _round_down(value):
    return Decimal(str(value)).quantize(Decimal("0.00000001"), rounding=ROUND_DOWN)


def _get_symbol_lock(symbol: str) -> threading.RLock:
    with _symbol_locks_guard:
        return _symbol_locks.setdefault(symbol, threading.RLock())


def normalize_symbol(value) -> str:
    if not isinstance(value, str):
        raise ValueError("symbol must be a string")
    symbol = value.strip().upper()
    if not _SYMBOL_PATTERN.fullmatch(symbol):
        raise ValueError("symbol must be a KRW market symbol")
    return symbol


def normalize_action(value) -> str:
    if not isinstance(value, str):
        raise ValueError("action must be a string")
    action = value.strip().upper()
    if action not in {"BUY", "SELL", "CLOSE"}:
        raise ValueError("action must be BUY, SELL, or CLOSE")
    return action


def _validate_counter(counter) -> int:
    if type(counter) is not int:
        raise ValueError("counter must be a positive integer")
    if counter <= 0:
        raise ValueError("counter must be a positive integer")
    if counter > MAX_COUNTER:
        raise ValueError(f"counter must not exceed {MAX_COUNTER}")
    return counter


def _checked_position(upbit, symbol, buying):
    if symbol in {"KRW-SOLO", "KRW-XCORE"}:
        raise RuntimeError("Excluded asset")
    row = trading_snapshot(symbol, buying)
    held = orders.quantity(row["positions"].get("total_volume", 0))
    available, locked = upbit.asset_balance(symbol)
    if locked:
        raise RuntimeError("Asset locked; signal held")
    if not held and available:
        raise RuntimeError("Untracked exchange asset")
    if held and not available:
        raise RuntimeError("Ledger asset missing on exchange")
    if available != held:
        raise RuntimeError("Exchange quantity below ledger" if available < held else "Exchange quantity above ledger")
    return row, held


def execute_buy(symbol: str, counter=None):
    with _get_symbol_lock(symbol):
        try:
            upbit = get_upbit_client(webhook4=True)
            cycle, held = _checked_position(upbit, symbol, True)
            if held:
                return {"status": "rejected", "reason": "position_already_exists",
                        "message": f"{symbol} already has a webhook4 position."}
            is_active = bool(cycle and cycle.get("status") == "active")
            if is_active:
                capital = orders.quantity(cycle["current_capital"])
                initial_capital = cycle["initial_capital"]
            else:
                validated_counter = _validate_counter(counter)
                capital = validated_counter * COUNTER_UNIT
                initial_capital = capital

            if capital < MIN_ORDER_KRW:
                raise RuntimeError("capital is below the minimum order amount")

            return orders.submit(
                upbit, symbol, "bid", counter=counter if type(counter) is int else None,
                initial_capital=initial_capital, current_capital=orders.store_number(capital), close_after=False,
            )
        except (ValueError, RuntimeError) as exc:
            print(f"[BUY ERROR] ({PROFILE}) {symbol}: {exc}")
            return {"status": "error", "message": str(exc)}
        except Exception:
            print(f"[BUY ERROR] ({PROFILE}) {symbol}: unexpected error")
            return {"status": "error", "message": "unexpected buy error"}


def _execute_sell_locked(symbol: str, close_after: bool = False):
    upbit = get_upbit_client(webhook4=True)
    cycle, held = _checked_position(upbit, symbol, False)
    if not held:
        if close_after:
            close_cycle(PROFILE, symbol)
        return {"status": "ok", "position": "none"}

    pos = cycle["positions"]
    if not pos.get("buy_funds") or "buy_fee" not in pos:
        raise RuntimeError("Legacy position requires verified cost and fee")
    funds, fee = orders.quantity(pos["buy_funds"]), orders.quantity(pos["buy_fee"])
    entry = orders.quantity(pos["entry_price"])
    if not funds or not entry:
        raise RuntimeError("Invalid acquisition cost")
    if held != _round_down(held):
        raise RuntimeError("Unrepresentable sell quantity")
    if held * upbit.best_bid(symbol) < MIN_SELL_KRW:
        raise RuntimeError("Estimated sale below KRW minimum")
    return orders.submit(
        upbit, symbol, "ask", volume=orders.store_number(held), held_volume=orders.store_number(held),
        entry_price=pos["entry_price"], buy_funds=str(funds), buy_fee=str(fee), close_after=close_after,
        initial_capital=cycle["initial_capital"], current_capital=cycle["current_capital"],
    )


def execute_sell_all(symbol: str):
    with _get_symbol_lock(symbol):
        try:
            return _execute_sell_locked(symbol, close_after=False)
        except (ValueError, RuntimeError) as exc:
            print(f"[SELL ERROR] ({PROFILE}) {symbol}: {exc}")
            return {"status": "error", "message": str(exc)}
        except Exception:
            print(f"[SELL ERROR] ({PROFILE}) {symbol}: unexpected error")
            return {"status": "error", "message": "unexpected sell error"}


def execute_close(symbol: str):
    with _get_symbol_lock(symbol):
        try:
            return _execute_sell_locked(symbol, close_after=True)
        except (ValueError, RuntimeError) as exc:
            print(f"[CLOSE ERROR] ({PROFILE}) {symbol}: {exc}")
            return {"status": "error", "message": str(exc)}
        except Exception:
            print(f"[CLOSE ERROR] ({PROFILE}) {symbol}: unexpected error")
            return {"status": "error", "message": "unexpected close error"}


def execute(action: str, symbol: str, counter=None):
    if action == "BUY":
        return execute_buy(symbol, counter=counter)
    if action == "SELL":
        return execute_sell_all(symbol)
    if action == "CLOSE":
        return execute_close(symbol)
    raise ValueError("action must be BUY, SELL, or CLOSE")
