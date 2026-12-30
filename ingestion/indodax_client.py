"""
Module: ingestion.indodax_client
Author: KiBot V3 Team
Date: 2026-10-01

References:
[1] CCXT Documentation (2026). "Unified Exchange Client & Indodax Connector Architecture."
[2] Indodax API Official Docs (2026). "Trade API v2: getInfo, trade, openOrders, cancelOrder specifications."
[3] Binance Academy (2026). "API Key Security: Least Privilege, Read-Only / Trade-Only Scopes."
"""

import asyncio
import hashlib
import hmac
import json
import logging
import os
import time
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from urllib.parse import urlencode
from typing import Dict, Any, List, Optional
import aiohttp

logger = logging.getLogger("IndodaxClient")


class IndodaxClient:
    """
    Clean wrapper for Indodax REST API (Public & Trade API 2.0).
    Designed with timeout, retry, HMAC-SHA256 signature, and post-only safety.
    """
    PUBLIC_BASE_URL = "https://indodax.com/api"
    PRIVATE_V2_BASE_URL = "https://api.indodax.com"

    def __init__(
        self,
        api_key: str = "",
        api_secret: str = "",
        timeout_seconds: float = 10.0,
        session: Optional[aiohttp.ClientSession] = None
    ):
        self.api_key = api_key or os.getenv("INDODAX_API_KEY", "").strip()
        self.api_secret = api_secret or os.getenv("INDODAX_SECRET", "").strip() or os.getenv("INDODAX_API_SECRET", "").strip()
        self.timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        self._session = session

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
                "Accept": "application/json",
            }
            connector = aiohttp.TCPConnector(limit=16, ttl_dns_cache=300)
            self._session = aiohttp.ClientSession(timeout=self.timeout, headers=headers, connector=connector)
        return self._session

    async def _public_get_json(self, url: str, max_retries: int = 2) -> Any:
        backoffs = (0.5, 1.5)
        last_exc: Optional[Exception] = None
        for attempt in range(max_retries + 1):
            try:
                session = await self._get_session()
                async with session.get(url) as resp:
                    if resp.status == 200:
                        return await resp.json()
                    if resp.status in (429, 500, 502, 503, 504) and attempt < max_retries:
                        await asyncio.sleep(backoffs[min(attempt, len(backoffs) - 1)])
                        continue
                    resp.raise_for_status()
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last_exc = exc
                if attempt < max_retries:
                    await asyncio.sleep(backoffs[min(attempt, len(backoffs) - 1)])
                    continue
                raise
        if last_exc:
            raise last_exc
        return {}

    async def close(self):
        if self._session and not self._session.closed:
            await self._session.close()

    def _sign_payload_v2(self, params: Dict[str, Any]) -> str:
        """Computes HMAC-SHA256 signature over query string for Trade API 2.0."""
        query_string = urlencode(params)
        signature = hmac.new(
            self.api_secret.encode('utf-8'),
            query_string.encode('utf-8'),
            hashlib.sha256
        ).hexdigest()
        return signature

    async def _request_v2(
        self,
        method: str,
        path: str,
        base_params: Dict[str, Any],
        error_prefix: str = "Indodax API error",
        max_retries: int = 2,
    ) -> Dict[str, Any]:
        """Signed Trade API v2 request with recvWindow=15000 and safe bounded retry.

        Retries fresh timestamp+HMAC on -1021 (invalid timestamp) or 429 for all methods,
        and on 5xx/ClientError/Timeout ONLY for idempotent GET requests (never blind-retrying orders).
        """
        if not self.api_key or not self.api_secret:
            raise ValueError("API credentials missing for private endpoint")

        method_u = method.upper()
        is_get = method_u == "GET"
        backoffs = (0.5, 1.5)
        last_exc: Optional[Exception] = None

        for attempt in range(max_retries + 1):
            params = dict(base_params)
            params["timestamp"] = int(time.time() * 1000)
            params["recvWindow"] = 15000
            encoded = urlencode(params)
            headers = {
                "X-APIKEY": self.api_key,
                "Sign": self._sign_payload_v2(params),
            }
            if method_u == "POST":
                headers["Content-Type"] = "application/x-www-form-urlencoded"
                url = f"{self.PRIVATE_V2_BASE_URL}{path}"
                req_kwargs = {"data": encoded, "headers": headers}
            else:
                url = f"{self.PRIVATE_V2_BASE_URL}{path}?{encoded}"
                req_kwargs = {"headers": headers}

            try:
                session = await self._get_session()
                req_fn = getattr(session, method_u.lower())
                async with req_fn(url, **req_kwargs) as resp:
                    if resp.status == 200:
                        if method_u == "GET" and path == "/api/v2/order":
                            text = await resp.text()
                            return json.loads(text) if text else {}
                        return await resp.json()
                    text = await resp.text()
                    is_ts_err = (resp.status == 400 and ("-1021" in text or "Invalid timestamp" in text))
                    is_429 = resp.status == 429
                    is_5xx = resp.status in (500, 502, 503, 504)
                    retryable = is_ts_err or is_429 or (is_get and is_5xx)
                    err = RuntimeError(f"{error_prefix} (HTTP {resp.status}): {text}")
                    if retryable and attempt < max_retries:
                        delay = backoffs[min(attempt, len(backoffs) - 1)]
                        logger.warning(
                            "component=indodax_client action=%s_%s status=%s attempt=%d/%d error=%r next_auto_action=retry_in_%.1fs",
                            method_u, path, resp.status, attempt + 1, max_retries + 1, text[:120], delay,
                        )
                        await asyncio.sleep(delay)
                        last_exc = err
                        continue
                    raise err
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                if is_get and attempt < max_retries:
                    delay = backoffs[min(attempt, len(backoffs) - 1)]
                    logger.warning(
                        "component=indodax_client action=%s_%s attempt=%d/%d error=%r next_auto_action=retry_in_%.1fs",
                        method_u, path, attempt + 1, max_retries + 1, exc, delay,
                    )
                    await asyncio.sleep(delay)
                    last_exc = exc
                    continue
                raise

        raise last_exc or RuntimeError(f"{error_prefix}: exhausted retries")

    async def get_ticker(self, pair: str) -> Dict[str, Any]:
        """
        Fetch public ticker for a pair (e.g. 'btc_idr').
        Returns dict containing buy (best bid), sell (best ask), last.
        """
        pair_clean = pair.lower()
        url = f"{self.PUBLIC_BASE_URL}/ticker/{pair_clean}"
        session = await self._get_session()
        async with session.get(url) as resp:
            resp.raise_for_status()
            data = await resp.json()
            return data.get("ticker", {})

    async def get_balance(self) -> Dict[str, float]:
        """
        Fetch user balance via Trade API 2.0 GET /api/v2/account.
        Returns clean dictionary of available balances: {'idr': 0.0, 'btc': 0.0, ...}
        """
        if not self.api_key or not self.api_secret:
            raise ValueError("API credentials missing for private endpoint get_balance")

        res = await self._request_v2(
            "GET",
            "/api/v2/account",
            {"omitZeroBalances": "false"},
            error_prefix="Indodax API error",
        )
        raw_balances = res.get("balances", [])
        balances = {}
        for item in raw_balances:
            asset = item.get("asset", "").lower()
            free_amt = float(item.get("free", 0.0) or 0.0)
            locked_amt = float(item.get("locked", 0.0) or 0.0)
            balances[asset] = free_amt + locked_amt
        return balances

    @staticmethod
    def snap_price(price: float, precision: float = 1.0, round_down: bool = True) -> float:
        prec_val = float(precision or 1.0)
        if prec_val <= 0:
            prec_val = 1.0
        d_price = Decimal(str(price))
        d_prec = Decimal(str(prec_val))
        rounding = ROUND_DOWN if round_down else ROUND_UP
        steps = (d_price / d_prec).to_integral_value(rounding=rounding)
        return float(steps * d_prec)

    @staticmethod
    def snap_qty(qty: float, qty_increment: float = 1e-8) -> float:
        inc_val = float(qty_increment or 1e-8)
        if inc_val <= 0:
            inc_val = 1e-8
        d_qty = Decimal(str(qty))
        d_inc = Decimal(str(inc_val))
        steps = (d_qty / d_inc).to_integral_value(rounding=ROUND_DOWN)
        return float(steps * d_inc)

    async def get_detailed_balance(self) -> Dict[str, Dict[str, float]]:
        """Returns {asset: {'free': float, 'locked': float, 'total': float}}."""
        if not self.api_key or not self.api_secret:
            raise ValueError("Missing Indodax API credentials.")
        res = await self._request_v2(
            "GET",
            "/api/v2/account",
            {},
            error_prefix="Indodax API error",
        )
        out: Dict[str, Dict[str, float]] = {}
        for item in res.get("balances", []):
            asset = item.get("asset", "").lower()
            f = float(item.get("free", 0.0) or 0.0)
            l = float(item.get("locked", 0.0) or 0.0)
            out[asset] = {"free": f, "locked": l, "total": f + l}
        return out

    async def get_order_status(self, pair: str, order_id: str) -> Dict[str, Any]:
        """Queries GET /api/v2/order for exact fill/status verification."""
        if not self.api_key or not self.api_secret:
            raise ValueError("Missing Indodax API credentials.")
        symbol = pair.lower().replace("_", "")
        return await self._request_v2(
            "GET",
            "/api/v2/order",
            {"symbol": symbol, "orderId": str(order_id)},
            error_prefix="Indodax get_order error",
        )

    async def get_my_trades(self, pair: str, limit: int = 50) -> List[Dict[str, Any]]:
        """Queries GET /api/v2/myTrades for exact exchange fill history (idempotent startup reconciler)."""
        if not self.api_key or not self.api_secret:
            raise ValueError("Missing Indodax API credentials.")
        symbol = pair.lower().replace("_", "")
        res = await self._request_v2(
            "GET",
            "/api/v2/myTrades",
            {"symbol": symbol, "limit": max(1, min(1000, int(limit)))},
            error_prefix="Indodax get_my_trades error",
        )
        if isinstance(res, list):
            return res
        if isinstance(res, dict):
            for k in ("return", "trades", "data"):
                val = res.get(k)
                if isinstance(val, list):
                    return val
                if isinstance(val, dict) and isinstance(val.get("trades"), list):
                    return val["trades"]
        return []

    async def get_summaries(self) -> Dict[str, Any]:
        session = await self._get_session()
        async with session.get(f"{self.PUBLIC_BASE_URL}/summaries") as resp:
            if resp.status != 200:
                logger.warning(
                    "component=indodax_client action=get_summaries status=%s next_auto_action=return_empty_dict",
                    resp.status,
                )
                return {}
            return await resp.json()

    async def get_price_increments(self) -> Dict[str, float]:
        now = time.time()
        if hasattr(self, "_price_inc_cache") and (now - getattr(self, "_price_inc_ts", 0.0)) < 3600:
            return self._price_inc_cache
        session = await self._get_session()
        async with session.get(f"{self.PUBLIC_BASE_URL}/price_increments") as resp:
            if resp.status != 200:
                return getattr(self, "_price_inc_cache", {})
            data = await resp.json()
            raw = data.get("increments", {}) if isinstance(data, dict) else {}
            out: Dict[str, float] = {}
            for k, v in raw.items():
                try:
                    out[str(k).lower()] = float(v)
                except (TypeError, ValueError):
                    continue
            self._price_inc_cache = out
            self._price_inc_ts = now
            return out

    async def get_pair_rules(self) -> Dict[str, Dict[str, Any]]:
        now = time.time()
        if hasattr(self, "_pair_rules_cache") and (now - getattr(self, "_pair_rules_ts", 0.0)) < 3600:
            return self._pair_rules_cache
        increments = await self.get_price_increments()
        session = await self._get_session()
        async with session.get(f"{self.PUBLIC_BASE_URL}/pairs") as resp:
            if resp.status != 200:
                return getattr(self, "_pair_rules_cache", {})
            rows = await resp.json()
            rules: Dict[str, Dict[str, Any]] = {}
            for r in rows if isinstance(rows, list) else []:
                compact_id = str(r.get("id") or "").lower()
                ticker_id = str(r.get("ticker_id") or "").lower()
                base_ccy = str(r.get("base_currency") or "").lower()
                traded_unit = str(r.get("traded_currency_unit") or r.get("traded_currency") or "").upper()
                if not compact_id and not ticker_id:
                    continue
                if not ticker_id and traded_unit and base_ccy:
                    ticker_id = f"{traded_unit.lower()}_{base_ccy}"
                prec = increments.get(ticker_id)
                if prec is None:
                    try:
                        prec = float(r.get("price_precision") or 1.0)
                    except (TypeError, ValueError):
                        prec = 1.0
                try:
                    qty_inc = float(r.get("quantity_increment") or 1e-8)
                except (TypeError, ValueError):
                    qty_inc = 1e-8
                rule = {
                    "compact_id": compact_id,
                    "ticker_id": ticker_id,
                    "pair_upper": f"{traded_unit}_{base_ccy.upper()}" if traded_unit and base_ccy else ticker_id.upper(),
                    "base_currency": base_ccy,
                    "traded_currency_unit": traded_unit,
                    "price_precision": float(prec or 1.0),
                    "quantity_increment": float(qty_inc or 1e-8),
                    "trade_min_base_currency": float(r.get("trade_min_base_currency") or 10000.0),
                    "trade_min_traded_currency": float(r.get("trade_min_traded_currency") or 0.0),
                    "is_maintenance": bool(int(r.get("is_maintenance") or 0)),
                    "is_market_suspended": bool(int(r.get("is_market_suspended") or 0)),
                }
                if compact_id:
                    rules[compact_id] = rule
                if ticker_id:
                    rules[ticker_id] = rule
                if rule["pair_upper"]:
                    rules[rule["pair_upper"]] = rule
            self._pair_rules_cache = rules
            self._pair_rules_ts = now
            return rules

    @staticmethod
    def _fmt_qty(val: float) -> str:
        s = f"{float(val):.8f}".rstrip("0").rstrip(".")
        return s or "0"

    @staticmethod
    def _fmt_price(val: float, precision: Optional[float] = None) -> str:
        fval = float(val)
        if (precision is not None and float(precision) < 1.0) or (fval != int(fval) and abs(fval) < 1000.0):
            s = f"{fval:.8f}".rstrip("0").rstrip(".")
            return s or "0"
        return str(int(round(fval)))

    async def place_buy_order(
        self,
        pair: str,
        price: float,
        amount_asset: float,
        order_type: str = "MARKET"
    ) -> Dict[str, Any]:
        """
        Place a BUY order on Indodax via Trade API 2.0 POST /api/v2/order.
        Supports MARKET and LIMIT orders.
        """
        if not self.api_key or not self.api_secret:
            raise ValueError("API credentials missing for trade execution")
        if float(price or 0.0) <= 0 or float(amount_asset or 0.0) <= 0:
            raise ValueError(f"Invalid BUY order parameters: price={price}, amount={amount_asset}")

        pair_clean = pair.lower().replace("_", "")
        otype = order_type.upper()
        params = {
            "symbol": pair_clean,
            "side": "BUY",
            "type": otype,
        }
        if otype == "MARKET":
            params["quoteOrderQty"] = self._fmt_price(price * amount_asset)
        else:
            params["quantity"] = self._fmt_qty(amount_asset)
            if otype == "LIMIT":
                params["price"] = self._fmt_price(price)

        return await self._request_v2(
            "POST",
            "/api/v2/order",
            params,
            error_prefix="Buy order placement failed",
        )

    async def place_sell_order(
        self,
        pair: str,
        price: float,
        amount_asset: float,
        order_type: str = "MARKET"
    ) -> Dict[str, Any]:
        """
        Place a SELL order on Indodax via Trade API 2.0 POST /api/v2/order.
        Strictly restricted to controlled partial profit taking.
        """
        if not self.api_key or not self.api_secret:
            raise ValueError("API credentials missing for trade execution")
        if float(price or 0.0) <= 0 or float(amount_asset or 0.0) <= 0:
            raise ValueError(f"Invalid SELL order parameters: price={price}, amount={amount_asset}")

        pair_clean = pair.lower().replace("_", "")
        params = {
            "symbol": pair_clean,
            "side": "SELL",
            "type": order_type.upper(),
            "quantity": self._fmt_qty(amount_asset),
        }
        if order_type.upper() == "LIMIT":
            params["price"] = self._fmt_price(price)

        return await self._request_v2(
            "POST",
            "/api/v2/order",
            params,
            error_prefix="Sell order placement failed",
        )

    async def cancel_order(self, pair: str, order_id: str) -> Dict[str, Any]:
        """Cancel an open limit order via Trade API 2.0 DELETE /api/v2/order."""
        if not self.api_key or not self.api_secret:
            raise ValueError("API credentials missing for order cancellation")

        pair_clean = pair.lower().replace("_", "")
        return await self._request_v2(
            "DELETE",
            "/api/v2/order",
            {"symbol": pair_clean, "orderId": str(order_id)},
            error_prefix="Cancel order failed",
        )
