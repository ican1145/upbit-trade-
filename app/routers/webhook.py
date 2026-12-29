import time
import asyncio
from concurrent.futures import ThreadPoolExecutor
from app.services import state
# app/routers/webhook.py

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from app.services import buy, sell, webhook4 as webhook4_service

router = APIRouter()

@router.post("/webhook")
async def webhook(request: Request):
    data = await request.json()
    symbol = data.get("symbol")
    action = data.get("action")

    if not symbol or not action:
        return {"error": "Invalid payload"}

    action = action.upper()
    profile = "webhook1"  # 복리

    if action == "BUY":
        result = buy.execute_buy(symbol, profile=profile)
        return {"message": f"Buy executed for {symbol}", "result": result}

    elif action == "SELL":
        result = sell.execute_sell_all(symbol, profile=profile)
        return {"message": f"Sell executed for {symbol}", "result": result}

    return {"error": "Invalid action"}


@router.post("/webhook2")
async def webhook2(request: Request):
    data = await request.json()
    symbol = data.get("symbol")
    action = data.get("action")

    if not symbol or not action:
        return {"error": "Invalid payload"}

    action = action.upper()
    profile = "webhook2"  # 고정자본(INITIAL_CAPITAL)

    if action == "BUY":
        result = buy.execute_buy(symbol, profile=profile)
        return {"message": f"[webhook2] Buy executed for {symbol}", "result": result}

    elif action == "SELL":
        result = sell.execute_sell_all(symbol, profile=profile)
        return {"message": f"[webhook2] Sell executed for {symbol}", "result": result}

    return {"error": "Invalid action"}


WORKERS = 4
CAPACITY = 20
EXIT_RESERVE = 2
EXIT_TTL = 4.0
HTTP_LIMIT = 2.6
_tasks = set()
_lanes = {}
_pool = None
_slots = None
_closing = False


def open_pool():
    global _pool, _slots, _closing
    if _pool is None:
        _pool = ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix="webhook4")
        _slots = asyncio.Semaphore(WORKERS)
    _closing = False


async def drain_pool():
    global _pool, _closing
    _closing = True
    if _tasks:
        await asyncio.gather(*list(_tasks), return_exceptions=True)
    if _pool:
        _pool.shutdown(wait=True)
        _pool = None


def _run(action, symbol, counter):
    try:
        result = webhook4_service.execute(action, symbol, counter=counter)
        if result["status"] == "ok":
            code = "no_position" if result.get("position") == "none" else action.lower() + "_completed"
        elif result["status"] == "rejected":
            code = result.get("reason", "rejected")
        else:
            message = result["message"]
            code = "internal_error"
            if state._write_failed:
                code = "ledger_failure"
            else:
                pending = state.pending_orders().get(symbol)
                if message.startswith(("Partial sale", "Partial purchase")) or pending and pending["phase"] == "partial":
                    code = "partial_fill"
                elif pending:
                    code = {"review":"operator_review", "pending":"pending",
                            "accepted":"pending"}.get(pending["phase"], "unconfirmed")
                elif "unresolved" in message:
                    code = "unconfirmed"
                elif "KRW including" in message:
                    code = "insufficient_krw"
                elif "minimum" in message:
                    code = "below_minimum"
                elif "cancelled" in message:
                    code = "cancelled"
                elif "counter" in message:
                    code = "invalid_counter"
                elif message.startswith(("GET ", "API ", "Orderbook")):
                    code = "lookup_failure"
                elif not message.startswith("unexpected"):
                    code = "account_mismatch"
        return code, result
    except RuntimeError:
        return "ledger_failure", {"status":"error"}
    except Exception:
        return "internal_error", {"status":"error"}


def _exit_snapshot(symbol):
    try:
        return state.trading_snapshot(symbol, False)
    except RuntimeError:
        return None


def _start(action, symbol, counter, received, target, queued_alone):
    if action == "BUY":
        return _run(action, symbol, counter)
    lock = webhook4_service._get_symbol_lock(symbol)
    remaining = received[0] + EXIT_TTL - time.monotonic()
    if remaining <= 0 or not lock.acquire(timeout=remaining):
        return "queue_expired", {"status": "error"}
    try:
        if time.monotonic() - received[0] >= EXIT_TTL:
            return "queue_expired", {"status": "error"}
        if queued_alone or time.monotonic() - received[0] >= HTTP_LIMIT:
            current = _exit_snapshot(symbol)
            last = (current or {}).get("last_order", {})
            if (not current or current != target or not last.get("identifier")
                    or last.get("created_at", float("inf")) > received[1]):
                return "exit_target_unverified", {"status": "error"}
            if time.monotonic() - received[0] >= EXIT_TTL:
                return "queue_expired", {"status": "error"}
        return _run(action, symbol, counter)
    finally:
        lock.release()


async def _dispatch(action, symbol, counter, marker):
    # Only the event loop touches lanes. asyncio.Lock serves waiters FIFO.
    lane = _lanes.setdefault(symbol, [asyncio.Lock(), 0])
    lane[1] += 1
    loop = asyncio.get_running_loop()
    received = marker[0]
    queued_alone = lane[1] == 1 and _slots.locked()
    target = timer = None
    if action != "BUY":
        job = asyncio.current_task()
        def expire():
            if len(marker) == 1:
                print(f"[webhook4] {symbol} {action} queue_expired not_started")
                job.cancel()
        timer = loop.call_later(max(0, received[0] + EXIT_TTL - time.monotonic()), expire)
        if lane[1] > 1 or _slots.locked():
            target = loop.run_in_executor(_pool, _exit_snapshot, symbol)
    try:
        async with lane[0], _slots:
            snapshot = await target if target is not None else None
            marker.append(True)
            result = await loop.run_in_executor(_pool, _start, action, symbol, counter, received, snapshot, queued_alone)
            if action != "BUY" and result[0] != action.lower() + "_completed":
                print(f"[webhook4] {symbol} {action} {result[0]}")
            return result
    finally:
        if timer:
            timer.cancel()
        lane[1] -= 1
        if not lane[1]:
            del _lanes[symbol]


@router.post("/webhook4")
async def webhook4(request: Request):
    try:
        data = await request.json()
        symbol = webhook4_service.normalize_symbol(data.get("symbol"))
        action = webhook4_service.normalize_action(data.get("action"))
    except (ValueError, AttributeError):
        return JSONResponse(
            status_code=400,
            content={"error": "Invalid payload or action"},
        )

    limit = CAPACITY - EXIT_RESERVE if action == "BUY" else CAPACITY
    if _closing or len(_tasks) >= limit:
        print(f"[webhook4] {symbol} {action} queue_full not_started")
        return JSONResponse(status_code=429, content={"code":"queue_full", "executed":False})
    if _pool is None:
        open_pool()
    started = [(time.monotonic(), time.time())]
    job = asyncio.create_task(_dispatch(action, symbol, data.get("counter"), started))
    _tasks.add(job)
    job.add_done_callback(_tasks.discard)
    try:
        code, result = await asyncio.wait_for(asyncio.shield(job), HTTP_LIMIT)
    except asyncio.TimeoutError:
        if len(started) == 1:
            if action != "BUY":
                print(f"[webhook4] {symbol} {action} exit_waiting")
                return JSONResponse(status_code=504, content={"code":"exit_waiting", "settled":False,
                                                             "executed":None})
            print(f"[webhook4] {symbol} BUY queue_expired not_started")
            job.cancel()
            return JSONResponse(status_code=429, content={"code":"queue_expired", "executed":False})
        return JSONResponse(status_code=504, content={"code":"outcome_unknown", "executed":None})
    except asyncio.CancelledError:
        if job.cancelled():
            return JSONResponse(status_code=429, content={"code":"queue_expired", "executed":False})
        if len(started) == 1 and action == "BUY":
            job.cancel()
        raise
    status = {"exit_target_unverified":409, "queue_expired":429,
              "invalid_counter":400, "partial_fill":202, "pending":202, "unconfirmed":409,
              "operator_review":409, "account_mismatch":409, "exchange_rejected":422,
              "insufficient_krw":422, "below_minimum":422, "ledger_failure":409,
              "lookup_failure":424, "internal_error":504}.get(code, 200)
    return JSONResponse(status_code=status, content={
        "code":code, "message":f"[webhook4] {symbol} {code}", "result":result,
        "settled":code in ("buy_completed", "sell_completed", "close_completed"),
    })
