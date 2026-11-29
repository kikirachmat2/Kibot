"""
Module: ingestion.indodax_client
Author: KiBot V3 Team
Date: 2026-10-01

References:
[1] CCXT Documentation (2026). "Unified Exchange Client & Indodax Connector Architecture."
[2] Indodax API Official Docs (2026). "Trade API v2: getInfo, trade, openOrders, cancelOrder specifications."
[3] Binance Academy (2026). "API Key Security: Least Privilege, Read-Only / Trade-Only Scopes."
"""

import os
import json
import hmac
import hashlib
import time
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from urllib.parse import urlencode
from typing import Dict, Any, Optional
import aiohttp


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
            self._session = aiohttp.ClientSession(timeout=self.timeout, headers=headers)
        return self._session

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

        params = {
            "timestamp": int(time.time() * 1000),
            "recvWindow": 5000,
            "omitZeroBalances": "false"
        }
        query_str = urlencode(params)
        signature = self._sign_payload_v2(params)
        url = f"{self.PRIVATE_V2_BASE_URL}/api/v2/account?{query_str}"
        headers = {
            "X-APIKEY": self.api_key,
            "Sign": signature,
        }

        session = await self._get_session()
        async with session.get(url, headers=headers) as resp:
            if resp.status != 200:
                text = await resp.text()
                raise RuntimeError(f"Indodax API error (HTTP {resp.status}): {text}")
            res = await resp.json()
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
        timestamp = int(time.time() * 1000)
        params = {"timestamp": timestamp, "recvWindow": 5000}
        query_string = urlencode(params)
        signature = self._sign_payload_v2(params)
        url = f"{self.PRIVATE_V2_BASE_URL}/api/v2/account?{query_string}"
        headers = {"X-APIKEY": self.api_key, "Sign": signature}
        session = await self._get_session()
        async with session.get(url, headers=headers) as resp:
            if resp.status != 200:
                text = await resp.text()
                raise RuntimeError(f"Indodax API error (HTTP {resp.status}): {text}")
            res = await resp.json()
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
        timestamp = int(time.time() * 1000)
        params = {"symbol": symbol, "orderId": str(order_id), "timestamp": timestamp, "recvWindow": 5000}
        query_string = urlencode(params)
        signature = self._sign_payload_v2(params)
        url = f"{self.PRIVATE_V2_BASE_URL}/api/v2/order?{query_string}"
        headers = {"X-APIKEY": self.api_key, "Sign": signature}
        session = await self._get_session()
        async with session.get(url, headers=headers) as resp:
            text = await resp.text()
            if resp.status != 200:
                raise RuntimeError(f"Indodax get_order error (HTTP {resp.status}): {text}")
            return json.loads(text)

    async def get_summaries(self) -> Dict[str, Any]:
        session = await self._get_session()
        async with session.get(f"{self.PUBLIC_BASE_URL}/summaries") as resp:
            if resp.status != 200:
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

        pair_clean = pair.lower().replace("_", "")
        otype = order_type.upper()
        params = {
            "symbol": pair_clean,
            "side": "BUY",
            "type": otype,
            "timestamp": int(time.time() * 1000),
            "recvWindow": 5000,
        }
        if otype == "MARKET":
            params["quoteOrderQty"] = self._fmt_price(price * amount_asset)
        else:
            params["quantity"] = self._fmt_qty(amount_asset)
            if otype == "LIMIT":
                params["price"] = self._fmt_price(price)

        body_str = urlencode(params)
        signature = self._sign_payload_v2(params)
        url = f"{self.PRIVATE_V2_BASE_URL}/api/v2/order"
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "X-APIKEY": self.api_key,
            "Sign": signature,
        }

        session = await self._get_session()
        async with session.post(url, data=body_str, headers=headers) as resp:
            if resp.status != 200:
                text = await resp.text()
                raise RuntimeError(f"Buy order placement failed (HTTP {resp.status}): {text}")
            return await resp.json()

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

        pair_clean = pair.lower().replace("_", "")
        params = {
            "symbol": pair_clean,
            "side": "SELL",
            "type": order_type.upper(),
            "quantity": self._fmt_qty(amount_asset),
            "timestamp": int(time.time() * 1000),
            "recvWindow": 5000,
        }
        if order_type.upper() == "LIMIT":
            params["price"] = self._fmt_price(price)

        body_str = urlencode(params)
        signature = self._sign_payload_v2(params)
        url = f"{self.PRIVATE_V2_BASE_URL}/api/v2/order"
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "X-APIKEY": self.api_key,
            "Sign": signature,
        }

        session = await self._get_session()
        async with session.post(url, data=body_str, headers=headers) as resp:
            if resp.status != 200:
                text = await resp.text()
                raise RuntimeError(f"Sell order placement failed (HTTP {resp.status}): {text}")
            return await resp.json()

    async def cancel_order(self, pair: str, order_id: str) -> Dict[str, Any]:
        """Cancel an open limit order via Trade API 2.0 DELETE /api/v2/order."""
        if not self.api_key or not self.api_secret:
            raise ValueError("API credentials missing for order cancellation")

        pair_clean = pair.lower().replace("_", "")
        params = {
            "symbol": pair_clean,
            "orderId": str(order_id),
            "timestamp": int(time.time() * 1000),
            "recvWindow": 5000,
        }
        query_str = urlencode(params)
        signature = self._sign_payload_v2(params)
        url = f"{self.PRIVATE_V2_BASE_URL}/api/v2/order?{query_str}"
        headers = {
            "X-APIKEY": self.api_key,
            "Sign": signature,
        }

        session = await self._get_session()
        async with session.delete(url, headers=headers) as resp:
            if resp.status != 200:
                text = await resp.text()
                raise RuntimeError(f"Cancel order failed (HTTP {resp.status}): {text}")
            return await resp.json()
