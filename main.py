# app/main.py

import asyncio
import threading
from contextlib import asynccontextmanager
from fastapi import FastAPI
from app.services import orders, state
from app.routers import webhook

@asynccontextmanager
async def lifespan(app):
    with state.ledger_owner():
        await asyncio.to_thread(orders.recover_pending)
        webhook.open_pool()
        stop = threading.Event()
        worker = threading.Thread(target=orders.recovery_loop, args=(stop,), name="order-recovery")
        worker.start()
        try:
            yield
        finally:
            await webhook.drain_pool()
            stop.set()
            orders.wake_recovery.set()
            await asyncio.to_thread(worker.join)
            webhook._closing = False


app = FastAPI(lifespan=lifespan)

# 웹훅 라우터 등록
app.include_router(webhook.router)

@app.get("/")
def root():
    return {"message": "UPBIT AUTO BOT running"}