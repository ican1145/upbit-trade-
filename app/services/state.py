# app/services/state.py

import json
import os
import tempfile
import threading
from pathlib import Path
from typing import Callable, Optional


STATE_FILE = Path(__file__).resolve().parents[2] / "state.json"
_state_lock = threading.RLock()


def _empty_state() -> dict:
    return {"version": 2, "profiles": {}}


def _load_unlocked() -> dict:
    if not STATE_FILE.exists():
        return _empty_state()

    try:
        with STATE_FILE.open("r", encoding="utf-8") as state_file:
            state = json.load(state_file)
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError("Failed to read state.json") from exc

    if not isinstance(state, dict) or not isinstance(state.get("profiles"), dict):
        raise RuntimeError("Invalid state.json schema")

    state["version"] = 2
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
            )
            temp_file.flush()
            os.fsync(temp_file.fileno())
        os.replace(temp_path, STATE_FILE)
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
    with _state_lock:
        state = _load_unlocked()
        mutator(state)
        _save_unlocked(state)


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


def commit_cycle_buy(
    profile: str,
    symbol: str,
    entry_price: float,
    total_volume: float,
    initial_capital: Optional[float] = None,
    current_capital: Optional[float] = None,
) -> None:
    def update(state: dict) -> None:
        symbol_state = _symbol_state_unlocked(state, profile, symbol, create=True)
        if initial_capital is not None:
            symbol_state["initial_capital"] = float(initial_capital)
        if current_capital is not None:
            symbol_state["current_capital"] = float(current_capital)
        symbol_state["status"] = "active"
        symbol_state["positions"] = {
            "entry_price": float(entry_price),
            "total_volume": float(total_volume),
            "tp_order_uuid": None,
            "tp_executed_volume": 0.0,
        }

    _mutate(update)


def commit_cycle_sell(
    profile: str,
    symbol: str,
    pnl: float,
    status: str = "active",
) -> float:
    updated_capital = 0.0

    def update(state: dict) -> None:
        nonlocal updated_capital
        symbol_state = _symbol_state_unlocked(state, profile, symbol, create=True)
        current_capital = symbol_state.get("current_capital")
        if current_capital is None:
            raise RuntimeError("Missing current_capital")
        updated_capital = float(current_capital) + float(pnl)
        symbol_state["current_capital"] = updated_capital
        symbol_state["status"] = status
        symbol_state["positions"] = {}

    _mutate(update)
    return updated_capital


def close_cycle(profile: str, symbol: str) -> None:
    def update(state: dict) -> None:
        symbol_state = _symbol_state_unlocked(state, profile, symbol, create=True)
        symbol_state["status"] = "closed"
        symbol_state["positions"] = {}

    _mutate(update)
