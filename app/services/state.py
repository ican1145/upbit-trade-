# app/services/state.py

import json
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, Optional


STATE_FILE = Path(__file__).resolve().parents[2] / "state.json"
_state_lock = threading.RLock()


def _empty_state() -> dict:
    return {"version": 2, "profiles": {}}


_write_failed = False
_live_bids = set()


@contextmanager
def ledger_owner():
    # Lock a stable resource: the ledger inode changes on every replace.
    if os.name == "nt":
        import ctypes
        import hashlib
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        create = kernel.CreateMutexW
        create.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p)
        create.restype = ctypes.c_void_p
        key = hashlib.sha256(str(STATE_FILE.resolve()).casefold().encode()).hexdigest()
        handle = create(None, False, "Global\\UpbitLedger_" + key)
        exists = ctypes.get_last_error() == 183
        if not handle:
            raise RuntimeError("Ledger lock unavailable")
        try:
            if exists:
                raise RuntimeError("Ledger already in use")
            yield
        finally:
            kernel.CloseHandle(ctypes.c_void_p(handle))
    else:
        import fcntl
        fd = os.open(STATE_FILE.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise RuntimeError("Ledger already in use") from exc
            yield
        finally:
            os.close(fd)


def finish_bid(identifier):
    with _state_lock:
        _live_bids.discard(identifier)


def _validate_reservation(order):
    try:
        rate, reserved, available, capital = (Decimal(str(order[k])) for k in
            ("fee_rate", "reserved_krw", "available_krw", "current_capital"))
        if (not 0 <= rate < 1 or not reserved.is_finite() or not available.is_finite()
                or type(order["amount"]) is not int or order["amount"] < 5100
                or reserved != order["amount"] * (1 + rate)
                or reserved > min(available, capital)
                or order["amount"] > available * Decimal("0.995")):
            raise RuntimeError("Invalid KRW reservation")
    except (InvalidOperation, KeyError, TypeError):
        raise RuntimeError("Missing or invalid KRW reservation") from None


def _validate_tracking(symbol, row):
    if "pending_order" not in row:
        return
    order = row["pending_order"]
    if (not isinstance(order, dict) or order.get("market") != symbol
            or order.get("side") not in ("bid", "ask")
            or not isinstance(order.get("identifier"), str) or not order["identifier"]
            or order.get("phase") not in ("submitting", "accepted", "partial", "pending", "review")
            or "uuid" not in order or type(order.get("close_after")) is not bool):
        raise RuntimeError("Invalid pending order")
    if order["phase"] not in ("submitting", "review") and not order["uuid"]:
        raise RuntimeError("Missing order UUID")
    if order["side"] == "bid":
        _validate_reservation(order)
    fields = ("amount",) if order["side"] == "bid" else ("volume", "entry_price", "held_volume")
    for name in fields + ("current_capital", "initial_capital"):
        value = order.get(name)
        try:
            number = Decimal(str(value))
        except InvalidOperation:
            raise RuntimeError("Invalid order snapshot") from None
        if not number.is_finite() or number <= 0:
            raise RuntimeError("Invalid order snapshot")


def _load_unlocked() -> dict:
    try:
        with STATE_FILE.open("r", encoding="utf-8") as state_file:
            state = json.load(state_file)
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError("Failed to read state.json") from exc

    if not isinstance(state, dict) or not isinstance(state.get("profiles"), dict):
        raise RuntimeError("Invalid state.json schema")

    if state.get("version") != 2:
        raise RuntimeError("Unsupported ledger version")
    for profile in state["profiles"].values():
        if not isinstance(profile, dict) or not isinstance(profile.get("symbols"), dict):
            raise RuntimeError("Invalid profile")
        for row in profile["symbols"].values():
            if not isinstance(row, dict) or not isinstance(row.get("positions"), dict):
                raise RuntimeError("Invalid position schema")
    profile = state["profiles"].get("webhook4", {})
    if "cash_ceiling" in profile:
        try:
            ceiling = Decimal(profile["cash_ceiling"])
            if not ceiling.is_finite() or ceiling < 0:
                raise RuntimeError("Invalid cash ceiling")
        except (InvalidOperation, TypeError):
            raise RuntimeError("Invalid cash ceiling") from None
    for symbol, row in profile.get("symbols", {}).items():
        if ("status" in row and row["status"] not in ("active", "closed")) or (
                "current_capital" in row and "status" not in row):
            raise RuntimeError("Invalid cycle status")
        if "cash_ceiling" not in profile and any(
                row.get(k, {}).get("cash_tracked") for k in ("last_order", "pending_order")
                if isinstance(row.get(k), dict)):
            raise RuntimeError("Missing cash ceiling")
        _validate_tracking(symbol, row)
    return state


def _save_unlocked(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(
        prefix=".state-",
        suffix=".tmp",
        dir=str(STATE_FILE.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as temp_file:
            json.dump(
                state,
                temp_file,
                ensure_ascii=True,
                indent=2,
                sort_keys=True,
                allow_nan=False,
            )
            temp_file.flush()
            os.fsync(temp_file.fileno())
        for delay in (0, .02, .05, .1):
            if delay:
                time.sleep(delay)
            try:
                os.replace(temp_path, STATE_FILE)
                break
            except PermissionError as exc:
                if getattr(exc, "winerror", None) not in (5, 32, 33) or delay == .1:
                    raise
        if os.name == "posix":
            directory = os.open(STATE_FILE.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


def _symbol_state_unlocked(
    state: dict,
    profile: str,
    symbol: str,
    create: bool = False,
) -> Optional[dict]:
    profiles = state["profiles"]
    if create:
        profile_state = profiles.setdefault(profile, {"symbols": {}})
        symbols = profile_state.setdefault("symbols", {})
        return symbols.setdefault(symbol, {"positions": {}})

    profile_state = profiles.get(profile, {})
    return profile_state.get("symbols", {}).get(symbol)


def _mutate(mutator: Callable[[dict], None]) -> None:
    global _write_failed
    with _state_lock:
        state = _load_unlocked()
        mutator(state)
        try:
            _save_unlocked(state)
        except Exception as exc:
            _write_failed = True
            raise RuntimeError("Ledger write failed; trading suspended") from exc


def set_buy_state(
    profile: str,
    symbol: str,
    entry_price: float,
    total_volume: float,
):
    def update(state: dict) -> None:
        symbol_state = _symbol_state_unlocked(state, profile, symbol, create=True)
        symbol_state["positions"] = {
            "entry_price": float(entry_price),
            "total_volume": float(total_volume),
            "tp_order_uuid": None,
            "tp_executed_volume": 0.0,
        }

    _mutate(update)


def get_entry_price(profile: str, symbol: str):
    with _state_lock:
        symbol_state = _symbol_state_unlocked(
            _load_unlocked(), profile, symbol, create=False
        )
        if not symbol_state:
            return None
        return symbol_state.get("positions", {}).get("entry_price")


def get_total_volume(profile: str, symbol: str):
    with _state_lock:
        symbol_state = _symbol_state_unlocked(
            _load_unlocked(), profile, symbol, create=False
        )
        if not symbol_state:
            return 0.0
        return symbol_state.get("positions", {}).get("total_volume", 0.0)


def delete_position(profile: str, symbol: str) -> None:
    def update(state: dict) -> None:
        symbol_state = _symbol_state_unlocked(state, profile, symbol, create=False)
        if symbol_state is not None:
            symbol_state["positions"] = {}

    _mutate(update)


def delete_symbol_positions(symbol: str) -> None:
    def update(state: dict) -> None:
        for profile_state in state["profiles"].values():
            symbol_state = profile_state.get("symbols", {}).get(symbol)
            if symbol_state is not None:
                symbol_state["positions"] = {}

    _mutate(update)


def find_symbol_holder(symbol: str, exclude_profile: Optional[str] = None):
    with _state_lock:
        state = _load_unlocked()
        for profile, profile_state in state["profiles"].items():
            if profile == exclude_profile:
                continue
            symbol_state = profile_state.get("symbols", {}).get(symbol, {})
            volume = float(
                symbol_state.get("positions", {}).get("total_volume", 0.0)
            )
            if volume > 0:
                return {"profile": profile, "total_volume": volume}
    return None


def get_cycle_state(profile: str, symbol: str):
    with _state_lock:
        symbol_state = _symbol_state_unlocked(
            _load_unlocked(), profile, symbol, create=False
        )
        if not symbol_state:
            return None
        return {
            "initial_capital": symbol_state.get("initial_capital"),
            "current_capital": symbol_state.get("current_capital"),
            "status": symbol_state.get("status"),
        }


def _pending(state):
    rows = state["profiles"].get("webhook4", {}).get("symbols", {})
    return {symbol: row["pending_order"] for symbol, row in rows.items() if "pending_order" in row}


def pending_orders():
    with _state_lock:
        return _pending(_load_unlocked())


def check_available(symbol, buying, pending=None):
    if _write_failed:
        raise RuntimeError("Ledger write failed; trading suspended")
    if pending is None:
        pending = pending_orders()
    if symbol in pending or (buying and any(
            o["side"] == "bid" and o["identifier"] not in _live_bids for o in pending.values())):
        raise RuntimeError("Signal held: unresolved order")


def _snapshot(state, symbol, buying):
    check_available(symbol, buying, _pending(state))
    for profile, data in state["profiles"].items():
        positions = data["symbols"].get(symbol, {}).get("positions")
        if profile != "webhook4" and positions:
            raise RuntimeError("Asset held by another profile")
    return _symbol_state_unlocked(state, "webhook4", symbol) or {"positions": {}}


def trading_snapshot(symbol, buying):
    with _state_lock:
        return _snapshot(_load_unlocked(), symbol, buying)


def begin_order(order):
    def update(state):
        snapshot = _snapshot(state, order["market"], order["side"] == "bid")
        pos = snapshot["positions"]
        if order["side"] == "bid":
            if pos:
                raise RuntimeError("Existing position")
        elif (pos.get("total_volume") != order["held_volume"] or
              pos.get("buy_funds") != order["buy_funds"] or pos.get("buy_fee") != order["buy_fee"]):
            raise RuntimeError("Position changed before submission")
        row = _symbol_state_unlocked(state, "webhook4", order["market"], create=True)
        if order["side"] == "bid":
            # Limit stale balance snapshots even after all submitting threads exit.
            profile = state["profiles"]["webhook4"]
            balance = Decimal(order["exchange_balance"])
            ceiling = Decimal(profile.get("cash_ceiling", balance))
            free = min(balance, ceiling)
            rate = Decimal(order["fee_rate"])
            capital = Decimal(str(order["current_capital"]))
            amount = int(min(free * Decimal(".995"), min(capital, free) / (1 + rate)))
            if amount < 5100:
                if free < 5100:
                    raise RuntimeError("Insufficient KRW including fee")
                raise RuntimeError("Net purchase below minimum")
            reserved = amount * (1 + rate)
            order.update(amount=amount, reserved_krw=str(reserved), available_krw=str(free))
            profile["cash_ceiling"] = str(free - reserved)
        if "cash_ceiling" in state["profiles"]["webhook4"]:
            order["cash_tracked"] = True
        row["pending_order"] = order
        _validate_tracking(order["market"], row)
    with _state_lock:
        _mutate(update)
        if order["side"] == "bid":
            _live_bids.add(order["identifier"])


def _match(row, order):
    pending = row.get("pending_order")
    if not pending or pending["identifier"] != order["identifier"]:
        raise RuntimeError("Order already settled or superseded")
    if pending["uuid"] and pending["uuid"] != order["uuid"]:
        raise RuntimeError("Order UUID mismatch")


def _complete(state, row, order):
    _match(row, order)
    row.pop("pending_order")
    row["last_order"] = dict(order)
    if order["side"] == "bid":
        spent = Decimal(order.get("applied_funds", "0")) + Decimal(order.get("applied_fee", "0"))
        row["last_order"]["spent_krw"] = str(spent)
        row["last_order"]["released_krw"] = str(Decimal(order["reserved_krw"]) - spent)
        row["last_order"]["reserved_krw"] = "0"
        if order.get("cash_tracked"):
            profile = state["profiles"]["webhook4"]
            profile["cash_ceiling"] = str(Decimal(profile["cash_ceiling"]) +
                                          Decimal(row["last_order"]["released_krw"]))


def record_order(order, complete=False):
    def update(state):
        row = _symbol_state_unlocked(state, "webhook4", order["market"])
        if complete:
            _complete(state, row, order)
        else:
            _match(row, order)
            _validate_tracking(order["market"], {"pending_order": order})
            row["pending_order"] = order
    _mutate(update)


def commit_cycle_buy(order, entry_price, total_volume):
    def update(state):
        row = _symbol_state_unlocked(state, "webhook4", order["market"])
        if row["positions"]:
            raise RuntimeError("Buy snapshot mismatch")
        _complete(state, row, order)
        row.update(initial_capital=order["initial_capital"], current_capital=order["current_capital"],
                   status="active", positions=dict(entry_price=entry_price, total_volume=total_volume,
                   buy_funds=order["applied_funds"], buy_fee=order["applied_fee"],
                   tp_order_uuid=None, tp_executed_volume=0.0))
    _mutate(update)


def commit_cycle_sell(order, prior, capital, left, funds, fee, terminal):
    def update(state):
        row = _symbol_state_unlocked(state, "webhook4", order["market"])
        _match(row, order)
        old = row["pending_order"]
        pos = row["positions"]
        if (tuple(Decimal(old.get("applied_" + k, "0")) for k in ("volume", "funds", "fee")) != prior
                or Decimal(str(pos["total_volume"])) != Decimal(str(old["held_volume"])) - prior[0]
                or pos["entry_price"] != old["entry_price"]
                or Decimal(pos["buy_funds"]) != Decimal(old["buy_funds"]) - Decimal(old.get("allocated_funds", "0"))
                or Decimal(pos["buy_fee"]) != Decimal(old["buy_fee"]) - Decimal(old.get("allocated_fee", "0"))
                or Decimal(str(row["current_capital"])) != Decimal(str(old["current_capital"])) + Decimal(old.get("realized_pnl", "0"))):
            raise RuntimeError("Sell snapshot mismatch")
        if order.get("cash_tracked"):
            profile = state["profiles"]["webhook4"]
            proceeds = Decimal(order["applied_funds"]) - prior[1] - (Decimal(order["applied_fee"]) - prior[2])
            if proceeds < 0:
                raise RuntimeError("Invalid sell proceeds")
            profile["cash_ceiling"] = str(Decimal(profile["cash_ceiling"]) + proceeds)
        if terminal:
            _complete(state, row, order)
        else:
            row["pending_order"] = order
        row["current_capital"] = capital
        if left:
            pos.update(total_volume=left, buy_funds=funds, buy_fee=fee)
        else:
            row["positions"] = {}
            row["status"] = "closed" if order["close_after"] else "active"
    _mutate(update)


def close_cycle(profile: str, symbol: str) -> None:
    def update(state: dict) -> None:
        symbol_state = _symbol_state_unlocked(state, profile, symbol, create=True)
        symbol_state["status"] = "closed"
        symbol_state["positions"] = {}

    _mutate(update)
