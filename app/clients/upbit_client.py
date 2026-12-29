import hashlib
from decimal import Decimal, InvalidOperation, ROUND_DOWN
import math
import os
import threading
from collections import deque
import time
import uuid
from urllib.parse import unquote, urlencode, urlsplit

import jwt
import pyupbit
import requests
from dotenv import load_dotenv
from urllib3.exceptions import ReadTimeoutError

load_dotenv()

def get_upbit_client(*, webhook4=False):
    access = os.getenv("UPBIT_ACCESS_KEY")
    secret = os.getenv("UPBIT_SECRET_KEY")

    if not access or not secret:
        raise Exception("업비트 API 키가 로드되지 않았습니다.")

    client = Webhook4Client if webhook4 else pyupbit.Upbit
    return client(access.strip(), secret.strip())


class LookupFailure(RuntimeError):
    """Only sanitized diagnostics may reach webhook logs and responses."""


class OrderRejected(RuntimeError):
    pass


class Webhook4Client(pyupbit.Upbit):
    _blocked_until = 0.0
    _rate_lock = threading.Lock()
    _windows = {"GET": (27, deque()), "POST": (7, deque()), "BOOK": (9, deque())}

    @classmethod
    def _admit(cls, group):
        limit, window = cls._windows[group]
        while True:
            with cls._rate_lock:
                cls._check_limit()
                now = time.monotonic()
                while window and now - window[0] >= 1:
                    window.popleft()
                if len(window) < limit:
                    window.append(now)
                    return
                delay = window[0] + 1 - now
            time.sleep(max(0, delay))

    def buying_power(self, symbol):
        data = self._get("orders/chance", {"market": symbol})
        try:
            account = data["bid_account"]
            if account["currency"] != "KRW" or data["market"]["id"] != symbol:
                raise LookupFailure("Wrong market")
            values = tuple(Decimal(str(v)) for v in
                           (account["balance"], account["locked"], data["bid_fee"]))
            if not all(v.is_finite() and v >= 0 for v in values) or values[2] >= 1:
                raise LookupFailure("Invalid KRW or fee")
            return values
        except (InvalidOperation, TypeError, KeyError):
            raise LookupFailure("Incomplete KRW or fee") from None

    def _authorization(self, query):
        payload = {"access_key": self.access, "nonce": str(uuid.uuid4())}
        if query:
            payload.update(query_hash=hashlib.sha512(query.encode()).hexdigest(),
                           query_hash_alg="SHA512")
        token = jwt.encode(payload, self.secret, algorithm="HS512")
        return f"Bearer {token}"

    def _sign_get(self, request):
        request.headers["Authorization"] = self._authorization(unquote(urlsplit(request.url).query))
        return request

    @classmethod
    def _check_limit(cls, response=None, method="GET"):
        if response is not None and response.status_code in (429, 418):
            delay = response.headers.get("Retry-After", "")
            fallback = 60 if response.status_code == 418 else 1
            seconds = int(delay) if delay.isascii() and delay.isdigit() and len(delay) < 10 else fallback
            with cls._rate_lock:
                cls._blocked_until = max(cls._blocked_until, time.monotonic() + max(seconds, fallback))
            raise LookupFailure(f"{method} HTTP {response.status_code}")
        if response is None and time.monotonic() < cls._blocked_until:
            raise LookupFailure("API rate limited")

    def submit_market(self, intent):
        self._admit("POST")
        buy = intent["side"] == "bid"
        body = {"market": intent["market"], "side": intent["side"],
                "ord_type": "price" if buy else "market", "identifier": intent["identifier"]}
        if buy:
            body["price"] = str(intent["amount"])
        else:
            volume = Decimal(str(intent["volume"]))
            rounded = volume.quantize(Decimal("0.00000001"), rounding=ROUND_DOWN)
            if rounded <= 0 or rounded != volume:
                raise LookupFailure("Unrepresentable sell quantity")
            body["volume"] = format(rounded, "f")
        headers = {"Authorization": self._authorization(unquote(urlencode(body)))}
        try:
            response = requests.post("https://api.upbit.com/v1/orders", json=body,
                                     headers=headers, timeout=(3.05, 5), allow_redirects=False)
        except requests.RequestException:
            return None  # Unknown acceptance. Only look up the original identifier.
        self._check_limit(response, "POST")
        if response.status_code == 400 and response.headers.get("Content-Type", "").startswith("application/json"):
            try:
                name = response.json()["error"]["name"]
            except (ValueError, TypeError, KeyError):
                return None
            if name in ("insufficient_funds_bid", "insufficient_funds_ask",
                        "under_min_total_ask", "under_min_total_bid"):
                raise OrderRejected(name)
        if response.status_code in (401, 403):
            raise LookupFailure(f"POST HTTP {response.status_code}")
        if (response.status_code not in (200, 201)
                or response.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json"):
            return None
        try:
            result = response.json()
        except ValueError:
            return None
        return result if isinstance(result, dict) else None

    def _get(self, path, params=None, timeout=(3.05, 5)):
        self._admit("GET")
        try:
            response = requests.get(
                "https://api.upbit.com/v1/" + path, params=params,
                auth=self._sign_get, timeout=timeout, allow_redirects=False,
            )
        except requests.ConnectTimeout:
            raise LookupFailure("GET connect timeout") from None
        except requests.ReadTimeout:
            raise LookupFailure("GET read timeout") from None
        except requests.RequestException as exc:
            # requests wraps timeouts while reading the response body.
            if exc.args and isinstance(exc.args[0], ReadTimeoutError):
                raise LookupFailure("GET read timeout") from None
            raise LookupFailure("GET transport error") from None

        self._check_limit(response)
        mime = response.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if response.status_code != 200:
            suffix = " HTML" if mime == "text/html" else ""
            raise LookupFailure(f"GET HTTP {response.status_code}{suffix}")
        if mime != "application/json":
            raise LookupFailure("GET unexpected content type")
        try:
            return response.json()
        except ValueError:
            raise LookupFailure("GET invalid JSON") from None

    @staticmethod
    def _number(value):
        try:
            if isinstance(value, bool):
                raise ValueError
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            raise LookupFailure("Invalid numeric field") from None
        if not math.isfinite(number) or number < 0:
            raise LookupFailure("Invalid numeric field")
        return number

    def asset_balance(self, ticker):
        accounts = self._get("accounts")
        if not isinstance(accounts, list):
            raise LookupFailure("Invalid accounts response")
        fiat, _, currency = ticker.rpartition("-")
        found = None
        for item in accounts:
            try:
                key = item["unit_currency"], item["currency"]
                amounts = tuple(Decimal(str(item[k])) for k in ("balance", "locked"))
            except (InvalidOperation, KeyError, TypeError):
                raise LookupFailure("Invalid account entry") from None
            if (not all(isinstance(v, str) and v for v in key)
                    or not all(v.is_finite() and v >= 0 for v in amounts)):
                raise LookupFailure("Invalid account entry")
            if key == (fiat or "KRW", currency):
                if found is not None:
                    raise LookupFailure("Duplicate account entry")
                found = amounts
        return found or (Decimal(0), Decimal(0))

    def get_balance(self, ticker="KRW"):
        return self.asset_balance(ticker)[0]

    def best_bid(self, market):
        self._admit("BOOK")
        try:
            response = requests.get("https://api.upbit.com/v1/orderbook", params={"markets": market},
                                    timeout=(3.05, 5), allow_redirects=False)
            self._check_limit(response)
            if response.status_code != 200:
                raise LookupFailure("Orderbook unavailable")
            book = response.json(parse_float=Decimal)[0]
            price = Decimal(str(book["orderbook_units"][0]["bid_price"]))
            if book["market"] != market or not price.is_finite() or price <= 0:
                raise LookupFailure("Invalid best bid")
            return price
        except (requests.RequestException, InvalidOperation, ValueError, IndexError, KeyError, TypeError):
            raise LookupFailure("Orderbook unavailable") from None

    def lookup_intent(self, intent, remaining):
        key = "uuid" if intent["uuid"] else "identifier"
        return self._get("order", {key: intent[key]}, (min(3.05, remaining/2), min(5, remaining/2)))

    def get_order(self, ticker_or_uuid, state="wait", page=1, limit=100):
        if not ticker_or_uuid.startswith("KRW-"):
            order = self._get("order", {"uuid": ticker_or_uuid})
            if (not isinstance(order, dict) or order.get("uuid") != ticker_or_uuid
                    or not isinstance(order.get("trades"), list)):
                raise LookupFailure("Invalid order detail")
            for trade in order["trades"]:
                if not isinstance(trade, dict) or not all(
                    self._number(trade.get(field)) > 0 for field in ("price", "volume")
                ):
                    raise LookupFailure("Invalid trade entry")
            return order

        params = {"market": ticker_or_uuid, "state": state}
        if state in ("wait", "watch"):
            path = "orders/open"
            params["page"] = page
        elif state in ("done", "cancel") and page == 1:
            path = "orders/closed"
        else:
            raise LookupFailure("Unsupported order state or page")
        params.update(limit=limit, order_by="desc")
        orders = self._get(path, params)
        if not isinstance(orders, list) or any(
            not isinstance(row, dict) or not row.get("uuid") for row in orders
        ):
            raise LookupFailure("Invalid order list")
        return orders
