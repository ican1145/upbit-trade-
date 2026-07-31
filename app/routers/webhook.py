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

    result = webhook4_service.execute(
        action,
        symbol,
        counter=data.get("counter"),
    )

    if result.get("status") == "error":
        return JSONResponse(status_code=400, content={"error": result["message"]})

    if action == "BUY":
        message = f"[webhook4] Buy executed for {symbol}"
    elif action == "SELL":
        message = f"[webhook4] Sell executed for {symbol}"
    else:
        message = f"[webhook4] Close executed for {symbol}"
    return {"message": message, "result": result}
