# app/services/webhook4.py

import math
import re
import threading
import time

import pyupbit

from app.clients.upbit_client import get_upbit_client
from app.services.config import COUNTER_UNIT, FEE_BUY, FEE_SELL, MAX_COUNTER
from app.services.state import (
    close_cycle,
    commit_cycle_buy,
    commit_cycle_sell,
    delete_symbol_positions,
    find_symbol_holder,
    get_cycle_state,
    get_entry_price,
    get_total_volume,
)


PROFILE = "webhook4"
MIN_ORDER_KRW = 5100
DUST_VALUE_KRW = 1000
_SYMBOL_PATTERN = re.compile(r"^KRW-[A-Z0-9]+$")
_symbol_locks = {}
_symbol_locks_guard = threading.RLock()


def _round_down(value: float, decimals: int = 8) -> float:
    return math.floor(value * (10 ** decimals)) / (10 ** decimals)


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


def _avg_price_from_trades(trades):
    if not trades:
        return None, 0.0
    total_cost = 0.0
    total_volume = 0.0
    for trade in trades:
        price = float(trade["price"])
        volume = float(trade["volume"])
        total_cost += price * volume
        total_volume += volume
    if total_volume <= 0:
        return None, 0.0
    return total_cost / total_volume, total_volume


def _get_coin_balance(upbit, symbol: str) -> float:
    balance = upbit.get_balance(symbol)
    if balance is None:
        raise RuntimeError("coin balance lookup failed")
    return float(balance)


def _cleanup_ghost_positions(upbit, symbol: str):
    actual_volume = _get_coin_balance(upbit, symbol)
    actual_value_krw = 0.0
    if actual_volume > 0:
        current_price = pyupbit.get_current_price(symbol)
        if not current_price:
            raise RuntimeError("current price lookup failed")
        actual_value_krw = actual_volume * float(current_price)
    if actual_value_krw < DUST_VALUE_KRW:
        delete_symbol_positions(symbol)
    return actual_volume, actual_value_krw


def _order_trades(upbit, order_result: dict, side: str):
    uuid = order_result.get("uuid") if order_result else None
    if not uuid:
        raise RuntimeError(f"{side} order UUID is missing")
    time.sleep(0.5)
    order = upbit.get_order(uuid)
    trades = order.get("trades", []) if order else []
    average_price, executed_volume = _avg_price_from_trades(trades)
    executed_volume = _round_down(executed_volume)
    if average_price is None or executed_volume <= 0:
        raise RuntimeError(f"{side} execution details are missing")
    return average_price, executed_volume


def execute_buy(symbol: str, counter=None):
    with _get_symbol_lock(symbol):
        try:
            upbit = get_upbit_client()

            # Balance lookup must happen before ownership checks.
            actual_volume, actual_value_krw = _cleanup_ghost_positions(
                upbit, symbol
            )

            own_volume = float(get_total_volume(PROFILE, symbol))
            if own_volume > 0 and actual_value_krw >= DUST_VALUE_KRW:
                return {
                    "status": "rejected",
                    "reason": "position_already_exists",
                    "message": f"{symbol} already has a webhook4 position.",
                }

            holder = find_symbol_holder(symbol, exclude_profile=PROFILE)
            if holder:
                return {
                    "status": "rejected",
                    "reason": "symbol_held_by_other_profile",
                    "message": (
                        f"{symbol} is held by {holder['profile']}. "
                        "Close it first."
                    ),
                    "held_by": holder["profile"],
                    "held_volume": holder["total_volume"],
                }

            if actual_value_krw >= DUST_VALUE_KRW:
                return {
                    "status": "rejected",
                    "reason": "untracked_exchange_position",
                    "message": f"{symbol} already has an exchange balance.",
                }

            cycle = get_cycle_state(PROFILE, symbol)
            is_active = bool(cycle and cycle.get("status") == "active")
            if is_active:
                capital = float(cycle["current_capital"])
                initial_capital = None
                current_capital = None
            else:
                validated_counter = _validate_counter(counter)
                capital = float(validated_counter * COUNTER_UNIT)
                initial_capital = capital
                current_capital = capital

            if capital < MIN_ORDER_KRW:
                raise RuntimeError("capital is below the minimum order amount")

            krw_balance = upbit.get_balance("KRW")
            if krw_balance is None:
                raise RuntimeError("KRW balance lookup failed")
            amount = min(int(capital), int(float(krw_balance) * 0.995))
            if amount < MIN_ORDER_KRW:
                raise RuntimeError("available KRW is below the minimum order amount")

            result = upbit.buy_market_order(symbol, amount)
            entry_price, total_volume = _order_trades(upbit, result, "buy")

            commit_cycle_buy(
                PROFILE,
                symbol,
                entry_price,
                total_volume,
                initial_capital=initial_capital,
                current_capital=current_capital,
            )
            print(
                f"[BUY DONE] ({PROFILE}) {symbol} "
                f"avg={entry_price}, vol={total_volume}"
            )
            return {
                "status": "ok",
                "entry_price": entry_price,
                "volume": total_volume,
            }
        except (ValueError, RuntimeError) as exc:
            print(f"[BUY ERROR] ({PROFILE}) {symbol}: {exc}")
            return {"status": "error", "message": str(exc)}
        except Exception:
            print(f"[BUY ERROR] ({PROFILE}) {symbol}: unexpected error")
            return {"status": "error", "message": "unexpected buy error"}


def _execute_sell_locked(symbol: str, close_after: bool = False):
    total_volume = float(get_total_volume(PROFILE, symbol))
    if total_volume <= 0:
        if close_after:
            close_cycle(PROFILE, symbol)
        return {"status": "ok", "position": "none"}

    entry_price = get_entry_price(PROFILE, symbol)
    if entry_price is None or float(entry_price) <= 0:
        raise RuntimeError("entry price is invalid")

    upbit = get_upbit_client()
    actual_volume = _get_coin_balance(upbit, symbol)
    sell_volume = _round_down(min(total_volume, actual_volume))
    if sell_volume <= 0:
        raise RuntimeError("sellable volume is zero")

    result = upbit.sell_market_order(symbol, sell_volume)
    average_sell, executed_volume = _order_trades(upbit, result, "sell")

    buy_cost = float(entry_price) * executed_volume * (1.0 + FEE_BUY)
    sell_revenue = average_sell * executed_volume * (1.0 - FEE_SELL)
    pnl = sell_revenue - buy_cost
    status = "closed" if close_after else "active"
    current_capital = commit_cycle_sell(PROFILE, symbol, pnl, status=status)

    print(
        f"[SELL DONE] ({PROFILE}) {symbol} "
        f"pnl={pnl:.2f}, vol={executed_volume}"
    )
    return {
        "status": "ok",
        "pnl": pnl,
        "executed_volume": executed_volume,
        "avg_sell_price": average_sell,
        "current_capital": current_capital,
    }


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
