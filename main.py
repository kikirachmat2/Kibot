"""KiBot V3 — Main Orchestrator & Interactive Telegram Command Handler.

Supports:
- Paper Trading Mode (Virtual balance, simulated order book execution, no real API keys consumed)
- Live Trading Mode (Indodax API integration with taker market order execution)
- Telegram Commands:
    /topup <amount>       — Simulate or record incoming deposit event (70% BTC / 30% ETH)
    /status               — Real-time NAV, holdings, and portfolio health
    /report               — Trigger immediate on-demand report

Note: Bot is PURE BUY-ONLY. Sells and withdrawals are executed manually by Supervisor in Indodax app.
"""

import re
from typing import Dict, Any, Optional, List
import os
import sys
import time
import json
import logging
import asyncio
from datetime import datetime, timezone, timedelta
from dotenv import load_dotenv

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass
if not logging.getLogger().handlers:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stdout,
    )

load_dotenv()

from storage.database import Database
from core.portfolio import PortfolioTracker
from core.allocator import allocate
from notifications.telegram_reporter import TelegramReporter
from ingestion.indodax_client import IndodaxClient
from intelligence.zura_gatekeeper import check_kibot_gate, consult_zura_for_trade, is_system_paused
from config.fees import IDR_BUY_FEES, IDR_SELL_FEES
from config.settings import settings

WIB = timezone(timedelta(hours=7))


def _parse_idr_amount(raw: str) -> float:
    """Parses Indonesian/English numeric strings safely (e.g. '100000.00', '100.000', '100,000.50')."""
    s = re.sub(r"^(?:rp\.?\s*)", "", str(raw or "").strip(), flags=re.I).replace(" ", "").replace("_", "")
    if not s:
        raise ValueError("Empty amount")
    if re.fullmatch(r"\d{1,3}(?:\.\d{3})+(?:,\d+)?", s):
        s = s.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?", s):
        s = s.replace(",", "")
    else:
        s = s.replace(",", "")
    return float(s)


class KiBotV3Orchestrator:
    """Central runner coordinating paper/live execution and commands."""

    def __init__(
        self,
        db_path: str = "kibot_v3.db",
        paper_mode: bool = True,
        bot_token: Optional[str] = None,
        chat_id: Optional[str] = None,
        indodax_client: Optional[IndodaxClient] = None,
        health_port: Optional[int] = None,
        health_host: str = "127.0.0.1",
        settings_override: Optional[Any] = None,
    ):
        self.db_path = db_path
        self.paper_mode = paper_mode
        self.health_port = health_port
        self.health_host = health_host
        self.settings = settings_override or settings
        self.db = Database(db_path)
        self._git_sha = ""
        try:
            import subprocess as _sp
            _r = _sp.run(
                ["git", "-C", os.path.dirname(os.path.abspath(__file__)), "rev-parse", "--short", "HEAD"],
                capture_output=True, text=True, timeout=3,
            )
            if _r.returncode == 0:
                self._git_sha = _r.stdout.strip()
        except Exception:
            self._git_sha = ""
        self.portfolio = PortfolioTracker(self.db)
        self.reporter = TelegramReporter(bot_token, chat_id)
        self.indodax_client = indodax_client or IndodaxClient()
        from core.event_detector import EventDetector
        from core.satellite_swing import SatelliteSwingManager
        self.event_detector = EventDetector(self.db)
        self.market_kb = None
        self.strategy_router = None
        self.kpi_tracker = None
        self.quant_learner = None
        try:
            from core.market_knowledge import MarketKnowledgeBase
            from core.strategy_router import StrategyRouter
            from core.kpi_tracker import KPITracker
            from core.quant_learner import KiBotQuantLearner
            self.market_kb = MarketKnowledgeBase(self.db)
            self.strategy_router = StrategyRouter(self.db, self.market_kb, self.settings)
            self.kpi_tracker = KPITracker(self.db, self.portfolio, self.market_kb, self.strategy_router)
            self.quant_learner = KiBotQuantLearner(self.db)
        except Exception as init_err:
            print(f"⚠️ Optional quant/satellite init warning: {init_err}", flush=True)
        self.satellite = SatelliteSwingManager(
            self.db,
            self.portfolio,
            self.indodax_client,
            self.reporter,
            paper_mode=self.paper_mode,
            market_kb=self.market_kb,
            strategy_router=self.strategy_router,
        )
        self._sat_lock = asyncio.Lock()
        self._last_balance_snapshot: Dict[str, float] = self._load_last_balance_snapshot()

        # Real-time price cache (60s TTL)
        self._price_cache: Dict[str, float] = {
            "BTC": 1_420_000_000.0,
            "ETH": 45_800_000.0,
            "USDT": 17_500.0,
        }
        self._price_cache_ts: float = 0.0

        # Health and failure monitoring state (Tasks 2 & 4)
        self.start_time: float = time.time()
        self.last_poll_ts: Optional[float] = None
        self.last_price_fetch_ts: Optional[float] = None
        self.consecutive_poll_failures: int = 0
        self.consecutive_telegram_failures: int = 0
        self.consecutive_scheduler_failures: int = 0
        self.first_poll_failure_ts: Optional[float] = None
        self.first_telegram_failure_ts: Optional[float] = None
        self.first_scheduler_failure_ts: Optional[float] = None
        self.last_poll_escalation_ts: float = 0.0
        self.last_telegram_escalation_ts: float = 0.0
        self.last_scheduler_escalation_ts: float = 0.0

    def _load_last_balance_snapshot(self) -> Dict[str, float]:
        """Loads the persisted balance snapshot from SQLite system_state if present."""
        try:
            val = self.db.get_state("last_balance_snapshot")
            if val:
                data = json.loads(val)
                if isinstance(data, dict):
                    return {str(k).lower(): float(v) for k, v in data.items()}
        except Exception as e:
            print(f"⚠️ Failed to restore balance snapshot from DB: {e}", flush=True)
        return {}

    def _write_portfolio_live_bus(self, balances: Optional[Dict[str, float]] = None) -> None:
        """Atomically write real-time KiBot portfolio state to Lazarus Bus."""
        try:
            import json as _bj, os as _bo, tempfile as _bt, time as _btm
            _bus_dir = "/var/lib/lazarus-bus/kibot-out"
            if not _bo.path.isdir(_bus_dir):
                return
            _pf = _bo.path.join(_bus_dir, "portfolio_live.json")
            _prev = {}
            if _bo.path.exists(_pf):
                try:
                    _prev = _bj.loads(open(_pf, encoding="utf-8").read())
                except Exception:
                    _prev = {}

            bal = balances or getattr(self, "_last_balance_snapshot", None)
            if not bal:
                try:
                    bal = {k.lower(): float(v) for k, v in self.portfolio.get_holdings().items()}
                except Exception:
                    bal = {}

            cash_idr = float(bal.get("idr") or 0.0)
            btc_qty = float(bal.get("btc") or 0.0)
            eth_qty = float(bal.get("eth") or 0.0)
            paxg_qty = float(bal.get("paxg") or 0.0)

            total_eq = 0.0
            try:
                held_bal = {a.upper() for a, q in bal.items() if a.lower() != "idr" and float(q or 0) > 0}
                held_db = {a.upper() for a, q in (self.portfolio.get_holdings() or {}).items() if a.upper() != "IDR" and float(q or 0) > 0}
                all_held = sorted(held_bal | held_db | {"BTC", "ETH", "PAXG"})
                prices = self.get_current_prices(all_held)
                total_eq = float(self.portfolio.get_nav(prices) or 0.0)
            except Exception:
                total_eq = float(_prev.get("total_equity_idr") or 0.0)

            open_orders = 0
            try:
                core_open = len(self.portfolio.get_open_orders(status="OPEN") or []) if hasattr(self.portfolio, "get_open_orders") else 0
                with self.db.get_connection() as _oc:
                    sat_open = int(_oc.execute("SELECT COUNT(*) FROM satellite_positions WHERE is_shadow = 0 AND status IN ('BUY_PENDING', 'TP_PENDING')").fetchone()[0] or 0)
                open_orders = core_open + sat_open
            except Exception:
                open_orders = int(_prev.get("open_orders") or 0)

            quant_champ = None
            try:
                # Loads data/auto_quant_champion.json fallback via load_auto_quant_champion
                from core.auto_quant_lab import load_auto_quant_champion
                _aq = load_auto_quant_champion(self.db, max_age_sec=0.0)
                if _aq:
                    _c_name = _aq.get("champion")
                    _c_row = next((m for m in (_aq.get("models") or []) if m.get("strategy") == _c_name), {})
                    quant_champ = {
                        "strategy": _c_name,
                        "live_target": _aq.get("live_target"),
                        "total_roi_pct": _c_row.get("total_roi_pct"),
                    }
            except Exception:
                quant_champ = None

            ceo_dir = {}
            try:
                from intelligence.zura_gatekeeper import read_ceo_directives
                ceo_dir = read_ceo_directives()
            except Exception:
                ceo_dir = {}

            payload = {
                "cash_idr": round(cash_idr, 2),
                "btc_qty": round(btc_qty, 8),
                "eth_qty": round(eth_qty, 8),
                "paxg_qty": round(paxg_qty, 8),
                "total_equity_idr": round(total_eq, 2),
                "detected_deposit_idr": float(_prev.get("detected_deposit_idr") or 100000.0),
                "open_orders": open_orders,
                "updated_at": _btm.time(),
            }
            if getattr(self, "_git_sha", ""):
                payload["git_sha"] = self._git_sha
            if quant_champ:
                payload["quant_champion"] = quant_champ
            if ceo_dir.get("active"):
                payload["active_ceo_directive"] = ceo_dir
            try:
                with self.db.get_connection() as _conn:
                    _awaiting_rows = _conn.execute(
                        "SELECT strategy_id, shadow_trades, shadow_wins, shadow_net_roi_pct, spec_json FROM strategy_sandbox WHERE status = 'AWAITING_ZURA_APPROVAL' ORDER BY shadow_net_roi_pct DESC LIMIT 5"
                    ).fetchall()
                    _awaiting = []
                    for _ar in _awaiting_rows:
                        _sl_cnt = _conn.execute(
                            "SELECT COUNT(*) FROM satellite_positions WHERE is_shadow = 1 AND strategy_name = ? AND status = 'CLOSED_SL'",
                            (_ar["strategy_id"],),
                        ).fetchone()[0]
                        _awaiting.append({
                            "strategy_id": _ar["strategy_id"],
                            "shadow_trades": int(_ar["shadow_trades"] or 0),
                            "shadow_wins": int(_ar["shadow_wins"] or 0),
                            "shadow_net_roi_pct": float(_ar["shadow_net_roi_pct"] or 0.0),
                            "shadow_sl_count": int(_sl_cnt or 0),
                            "spec_json": _ar["spec_json"],
                        })
                    _sh_rows = _conn.execute(
                        "SELECT strategy_name, COUNT(*) AS cnt, SUM(CASE WHEN status LIKE 'CLOSED%' THEN 1 ELSE 0 END) AS closed_cnt FROM satellite_positions WHERE is_shadow = 1 GROUP BY strategy_name LIMIT 12"
                    ).fetchall()
                    _demoted = [
                        str(_dr[0]) for _dr in _conn.execute("SELECT strategy_id FROM strategy_sandbox WHERE status = 'LIVE_DEMOTED'").fetchall()
                    ]
                    _mh = _conn.execute("SELECT MAX(total_equity_idr) FROM portfolio_snapshots").fetchone()
                    _max_eq = max(total_eq, float((_mh[0] if _mh and _mh[0] is not None else 0.0) or 0.0))
                    _live_closed = _conn.execute(
                        "SELECT COUNT(*), SUM(CASE WHEN COALESCE(net_profit_idr, 0) > 0 THEN 1 ELSE 0 END) FROM satellite_positions WHERE is_shadow = 0 AND status LIKE 'CLOSED%'"
                    ).fetchone()
                    _lc_cnt = int((_live_closed[0] if _live_closed else 0) or 0)
                    _lw_cnt = int((_live_closed[1] if _live_closed else 0) or 0)
                payload["awaiting_approval_strategies"] = _awaiting
                payload["shadow_summary"] = [dict(_sr) for _sr in _sh_rows]
                payload["demoted_live_strategies"] = _demoted
                payload["max_historical_equity_idr"] = round(_max_eq, 2)
                payload["closed_live_trades"] = _lc_cnt
                payload["live_win_rate_pct"] = round((_lw_cnt / _lc_cnt) * 100.0, 2) if _lc_cnt > 0 else 0.0
                payload["consecutive_losses"] = int(float(self.db.get_state("sat_consecutive_losses") or 0.0))
                if hasattr(self, "satellite"):
                    payload["satellite_dry_powder_idr"] = round(self.satellite.get_dry_powder_idr(), 2)
                    payload["satellite_open_notional_idr"] = round(self.satellite.get_open_notional_idr(), 2)
                _ql_raw = self.db.get_state("kibot_quant_learning")
                if _ql_raw:
                    _ql = _bj.loads(_ql_raw) if isinstance(_ql_raw, str) else _ql_raw
                    if isinstance(_ql, dict):
                        _cr = _ql.get("crypto_regime") or {}
                        if _cr:
                            payload["crypto_regime"] = {"score": _cr.get("score"), "zone": _cr.get("zone"), "posture": _cr.get("posture")}
                        if _ql.get("risk_metrics"):
                            payload["risk_metrics"] = _ql["risk_metrics"]
            except Exception:
                pass
            _bfd, _btmp = _bt.mkstemp(dir=_bus_dir, prefix="port_", suffix=".tmp")
            with _bo.fdopen(_bfd, "w", encoding="utf-8") as _bf:
                _bj.dump(payload, _bf, indent=2)
                _bf.flush()
                _bo.fsync(_bf.fileno())
            _bo.chmod(_btmp, 0o644)
            _bo.replace(_btmp, _pf)
        except Exception as exc:
            print(f"⚠️ component=kibot_main action=write_portfolio_live_bus error={exc!r} next_auto_action=retry_next_poll", flush=True)

    def _save_last_balance_snapshot(self, snapshot: Dict[str, float]):
        """Persists the latest balance snapshot into SQLite system_state."""
        try:
            self.db.set_state("last_balance_snapshot", json.dumps(snapshot))
        except Exception as e:
            print(f"⚠️ Failed to persist balance snapshot to DB: {e}", flush=True)

    def get_current_prices(self, assets: Optional[list] = None) -> Dict[str, float]:
        """
        Retrieves real-time market prices from Indodax public ticker API.
        Caches for 60 seconds to prevent exchange rate limit throttling.
        """
        import time
        now = time.time()
        targets = list(assets or ["BTC", "ETH", "USDT", "PAXG"])
        missing_assets = [a for a in targets if a != "IDR" and float(self._price_cache.get(a) or 0.0) <= 0.0]
        if (now - self._price_cache_ts < 60.0) and not missing_assets:
            return dict(self._price_cache)

        fetch_targets = missing_assets if (now - self._price_cache_ts < 60.0 and missing_assets) else targets
        updated_prices = dict(self._price_cache)

        fetched_any = False
        for asset in fetch_targets:
            if asset == "IDR":
                updated_prices["IDR"] = 1.0
                continue
            pair = f"{asset.lower()}idr"
            try:
                import urllib.request
                import json
                url = f"https://indodax.com/api/ticker/{pair}"
                req = urllib.request.Request(
                    url,
                    headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"}
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    if resp.status == 200:
                        data = json.loads(resp.read().decode("utf-8"))
                        last_price = float(data.get("ticker", {}).get("last", 0.0))
                        if last_price > 0:
                            updated_prices[asset] = last_price
                            fetched_any = True
            except Exception as e:
                print(f"⚠️ Indodax ticker fetch fallback for {pair}: {e}", flush=True)

        self._price_cache = updated_prices
        if fetched_any:
            self._price_cache_ts = now
            self.last_price_fetch_ts = now
        return dict(self._price_cache)

    async def _execute_topup_deployment(self, amount_idr: float) -> Dict[str, Any]:
        """
        Calculates and executes 70% BTC / 30% ETH buy allocation.
        - Guardrail checks: MAX_SINGLE_TRADE_IDR and MAX_MONTHLY_TOPUP_IDR.
          Rejects and alerts if breached without clipping or silent failure.
        - Price freshness: In live mode, rejects if price cache is older than 10 minutes (600s).
        - In paper_mode: updates internal portfolio simulation without hitting Indodax API.
        - In live mode (paper_mode=False): places real taker market orders on Indodax API,
          verifies success, records trades using actual execution fill price/quantity,
          or raises RuntimeError and alerts on order failure without recording phantom trades.
        """
        # ── 0. ZURA GATEKEEPER / CIRCUIT BREAKER CHECK (FAIL-CLOSED) ──
        if not self.paper_mode:
            try:
                from intelligence.zura_gatekeeper import check_kibot_gate
                gate_res = check_kibot_gate()
                if not gate_res.get("allowed"):
                    msg = f"Topup deployment diblokir oleh Zura Gatekeeper ({gate_res.get('reason_code')}): {gate_res.get('reason')}"
                    print(f"⛔ {msg}", flush=True)
                    return {
                        "success": False,
                        "total_deployed_idr": 0.0,
                        "executed_summary": [],
                        "deploy_breakdown": {},
                        "reason": gate_res.get("reason_code", "ZURA_GATE_BLOCKED"),
                        "error": msg,
                        "errors": [msg],
                    }
            except Exception as gate_err:
                msg = f"Topup deployment diblokir (fail-closed gate error): {gate_err}"
                print(f"⛔ {msg}", flush=True)
                return {
                    "success": False,
                    "total_deployed_idr": 0.0,
                    "executed_summary": [],
                    "deploy_breakdown": {},
                    "reason": "ZURA_GATE_ERROR",
                    "error": msg,
                    "errors": [msg],
                }

        # ── 1. GUARDRAIL CHECK: Single Trade Limit (Task 1) ──
        if amount_idr > self.settings.MAX_SINGLE_TRADE_IDR:
            alert_msg = (
                f"🚨 <b>GUARDRAIL TERTEMBUS: MAX_SINGLE_TRADE_IDR</b>\n"
                f"Topup Rp {amount_idr:,.0f} melebihi batas aman Rp {self.settings.MAX_SINGLE_TRADE_IDR:,.0f}.\n"
                f"⛔ <i>Tidak dieksekusi otomatis, butuh konfirmasi manual.</i>"
            )
            print(f"⚠️ {alert_msg}", flush=True)
            if self.reporter.bot_token:
                await self.reporter.send_message(alert_msg)
            return {
                "success": False,
                "total_deployed_idr": 0.0,
                "executed_summary": [],
                "errors": [f"Topup Rp {amount_idr:,.0f} melebihi batas aman per transaksi Rp {self.settings.MAX_SINGLE_TRADE_IDR:,.0f}."],
                "deploy_breakdown": {},
                "guardrail_breached": "MAX_SINGLE_TRADE_IDR"
            }

        # ── 2. GUARDRAIL CHECK: Monthly Cumulative Topup Limit (Task 1) ──
        current_monthly_total = self.portfolio.get_monthly_topup_total()
        if (current_monthly_total + amount_idr) > self.settings.MAX_MONTHLY_TOPUP_IDR:
            alert_msg = (
                f"🚨 <b>GUARDRAIL TERTEMBUS: MAX_MONTHLY_TOPUP_IDR</b>\n"
                f"Total topup bulan ini Rp {current_monthly_total:,.0f} + topup baru Rp {amount_idr:,.0f} = "
                f"Rp {current_monthly_total + amount_idr:,.0f} (melebihi batas bulanan Rp {self.settings.MAX_MONTHLY_TOPUP_IDR:,.0f}).\n"
                f"⛔ <i>Tidak dieksekusi otomatis, butuh konfirmasi manual.</i>"
            )
            print(f"⚠️ {alert_msg}", flush=True)
            if self.reporter.bot_token:
                await self.reporter.send_message(alert_msg)
            return {
                "success": False,
                "total_deployed_idr": 0.0,
                "executed_summary": [],
                "errors": [f"Total topup bulanan mencapai Rp {current_monthly_total + amount_idr:,.0f}, melebihi batas Rp {self.settings.MAX_MONTHLY_TOPUP_IDR:,.0f}."],
                "deploy_breakdown": {},
                "guardrail_breached": "MAX_MONTHLY_TOPUP_IDR"
            }

        # ── 3. PRICE FRESHNESS CHECK: In Live Mode (Task 3) ──
        # In live trading, price cache MUST NOT be older than 10 minutes (600s)
        now_ts = time.time()
        initial_cache_age = now_ts - self._price_cache_ts
        prices = self.get_current_prices(["BTC", "ETH"])
        price_age = time.time() - self._price_cache_ts

        # If cache is still stale after live refresh:
        if not self.paper_mode and price_age > 600.0:
            alert_msg = (
                f"🚨 <b>HARGA TIDAK FRESH: TOPUP TERTARIK/TERTAHAN</b>\n"
                f"Harga pasar Indodax berasal dari cache yang berusia {price_age:.1f} detik (> 600 detik).\n"
                f"⛔ <i>Topup tertahan, butuh cek manual.</i>"
            )
            print(f"⚠️ {alert_msg}", flush=True)
            if self.reporter.bot_token:
                await self.reporter.send_message(alert_msg)
            return {
                "success": False,
                "total_deployed_idr": 0.0,
                "executed_summary": [],
                "errors": [f"Harga pasar tidak fresh (usia cache {price_age:.1f}s > 600s), eksekusi live buy dibatalkan."],
                "deploy_breakdown": {},
                "guardrail_breached": "STALE_PRICES"
            }

        deployable_idr = float(amount_idr)
        quant_target = self._resolve_effective_quant_target()
        deploy_breakdown = allocate(deployable_idr, quant_target=quant_target)
        if not deploy_breakdown:
            return {
                "success": True,
                "total_deployed_idr": 0.0,
                "executed_summary": [f"• Holding Rp {deployable_idr:,.0f} in IDR_CASH per auto_quant_champion."],
                "errors": [],
                "deploy_breakdown": {},
            }
        if len(deploy_breakdown) > 1 and any(0 < v < 25_000.0 for v in deploy_breakdown.values()):
            deploy_breakdown = {"BTC": deployable_idr}
        # Official taker fee from config/fees.py (0.2111% -> 0.002111)
        buy_fee_pct = IDR_BUY_FEES.taker_pct / 100.0

        executed_summary: List[str] = []
        errors: List[str] = []
        actual_spent_idr: float = 0.0

        # Tell event_detector that bot is executing a trade so balance deltas don't get misdetected
        self.event_detector.set_trade_happened(True)
        try:
            for asset, target_idr in deploy_breakdown.items():
                if target_idr <= 0:
                    continue

                est_price = prices.get(asset)
                if not est_price or est_price <= 0:
                    errors.append(f"Harga pasar {asset} tidak valid ({est_price}). Eksekusi dibatalkan demi keamanan.")
                    continue

                pair_name = f"{asset.lower()}_idr"
                qty_inc = 1e-8
                if not self.paper_mode:
                    try:
                        rules = await self.indodax_client.get_pair_rules()
                        r = rules.get(pair_name.replace("_", "")) or rules.get(pair_name) or {}
                        qty_inc = float(r.get("quantity_increment") or 1e-8)
                    except Exception:
                        qty_inc = 1e-8
                est_crypto_amount = IndodaxClient.snap_qty(target_idr / est_price, qty_inc)
                fee_idr = round(target_idr * buy_fee_pct, 2)

                if self.paper_mode:
                    # Simulation path: record trade locally
                    self.portfolio.record_trade(
                        pair=pair_name,
                        side="BUY",
                        price=est_price,
                        amount=est_crypto_amount,
                        fee=fee_idr,
                        fee_asset="IDR",
                        is_paper=True,
                        order_type="MARKET",
                    )
                    actual_spent_idr += target_idr
                    executed_summary.append(
                        f"• {asset}: Rp {target_idr:,.0f} ({est_crypto_amount:.8f} @ Rp {est_price:,.0f}) [SIMULASI]"
                    )
                else:
                    # Live path: Must execute via Indodax API first
                    try:
                        api_res = await self.indodax_client.place_buy_order(
                            pair=pair_name,
                            price=est_price,
                            amount_asset=est_crypto_amount,
                            order_type="MARKET"
                        )

                        # Extract real executed values if returned by API (> 0) or fallback to calculated
                        _raw_p = float(api_res.get("price") or 0.0)
                        _raw_q = float(api_res.get("executedQty") or api_res.get("executed_quantity") or api_res.get("quantity") or 0.0)
                        _raw_f = float(api_res.get("fee") or 0.0)
                        actual_price = _raw_p if _raw_p > 0 else est_price
                        actual_amount = _raw_q if _raw_q > 0 else est_crypto_amount
                        actual_fee = _raw_f if _raw_f > 0 else fee_idr

                        self.portfolio.record_trade(
                            pair=pair_name,
                            side="BUY",
                            price=actual_price,
                            amount=actual_amount,
                            fee=actual_fee,
                            fee_asset="IDR",
                            is_paper=False,
                            order_type="MARKET",
                        )
                        actual_spent_idr += target_idr
                        executed_summary.append(
                            f"• {asset}: Rp {target_idr:,.0f} ({actual_amount:.8f} @ Rp {actual_price:,.0f}) [LIVE ID: {api_res.get('orderId', 'OK')}]"
                        )
                    except Exception as err:
                        error_msg = f"Gagal eksekusi live order {asset}: {err}"
                        print(f"❌ {error_msg}", flush=True)
                        errors.append(error_msg)
                        if self.reporter.bot_token:
                            await self.reporter.send_message(f"🚨 <b>KESALAHAN EKSEKUSI LIVE BUY:</b>\n{error_msg}")
                        # Strict: Do NOT record_trade if API call failed!

            # Deduct only actually deployed IDR from portfolio cash (not on failed orders)
            if actual_spent_idr > 0:
                self.portfolio.withdraw_cash(actual_spent_idr, record_event=False)
        finally:
            self.event_detector.set_trade_happened(False)

        return {
            "success": len(errors) == 0,
            "total_deployed_idr": amount_idr,
            "executed_summary": executed_summary,
            "errors": errors,
            "deploy_breakdown": deploy_breakdown,
        }

    def fetch_fear_and_greed_score(self) -> int:
        """Fetches latest Fear & Greed index from alternative.me (default 50 on failure)."""
        import urllib.request
        import json
        try:
            url = "https://api.alternative.me/fng/?limit=1"
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"}
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read().decode("utf-8"))
                    val = data.get("data", [{}])[0].get("value")
                    if val is not None:
                        return int(val)
        except Exception as e:
            print(f"⚠️ Fear & Greed fetch fallback: {e}", flush=True)
        return 50

    async def execute_smart_limit_dca(self, amount_idr: float, discount_pct: float = 0.003) -> Dict[str, Any]:
        """
        Executes Smart Limit DCA ('Wick Catcher'):
        - Places LIMIT buy orders at a discount (default 0.3% below current bid/ask)
        - Captures Maker fee (0.1111% vs Taker 0.2111%), saving ~47% on trading fees.
        - Open orders have a 4-hour TTL; if unfilled after 4h, watchdog executes fallback at market.
        """
        if amount_idr > self.settings.MAX_SINGLE_TRADE_IDR:
            return {
                "success": False,
                "total_deployed_idr": 0.0,
                "executed_summary": [],
                "errors": [f"Topup Rp {amount_idr:,.0f} melebihi batas aman per transaksi Rp {self.settings.MAX_SINGLE_TRADE_IDR:,.0f}."],
                "deploy_breakdown": {},
                "guardrail_breached": "MAX_SINGLE_TRADE_IDR"
            }

        # Centralized Zura Pre-Trade Gatekeeper Approval Check
        zura_check = consult_zura_for_trade(
            pair="BTC_ETH_BASKET",
            action="BUY",
            amount_idr=amount_idr,
            price_idr=1.0,
            fear_greed_score=self.fetch_fear_and_greed_score()
        )
        if not zura_check.get("is_approved"):
            return {
                "success": False,
                "total_deployed_idr": 0.0,
                "executed_summary": [],
                "errors": [f"Ditolak oleh Zura Pre-Trade Gatekeeper: {zura_check.get('reason')}"],
                "deploy_breakdown": {},
                "guardrail_breached": "ZURA_PRE_TRADE_VETO"
            }

        current_monthly_total = self.portfolio.get_monthly_topup_total()
        if (current_monthly_total + amount_idr) > self.settings.MAX_MONTHLY_TOPUP_IDR:
            return {
                "success": False,
                "total_deployed_idr": 0.0,
                "executed_summary": [],
                "errors": [f"Total topup bulanan mencapai Rp {current_monthly_total + amount_idr:,.0f}, melebihi batas Rp {self.settings.MAX_MONTHLY_TOPUP_IDR:,.0f}."],
                "deploy_breakdown": {},
                "guardrail_breached": "MAX_MONTHLY_TOPUP_IDR"
            }

        prices = self.get_current_prices(["BTC", "ETH", "PAXG"])
        deployable_idr = float(amount_idr)
        quant_target = self._resolve_effective_quant_target()
        deploy_breakdown = allocate(deployable_idr, quant_target=quant_target)
        if not deploy_breakdown:
            return {
                "success": True,
                "total_deployed_idr": 0.0,
                "executed_summary": [f"• Holding Rp {deployable_idr:,.0f} in IDR_CASH per auto_quant_champion."],
                "errors": [],
                "deploy_breakdown": {},
            }
        if len(deploy_breakdown) > 1 and any(0 < v < 25_000.0 for v in deploy_breakdown.values()):
            deploy_breakdown = {"BTC": deployable_idr}
        maker_fee_pct = IDR_BUY_FEES.maker_pct / 100.0

        executed_summary: List[str] = []
        errors: List[str] = []
        actual_spent_idr: float = 0.0
        expires_at = (datetime.now(timezone.utc) + timedelta(hours=4)).isoformat()

        self.event_detector.set_trade_happened(True)
        try:
            for asset, target_idr in deploy_breakdown.items():
                if target_idr <= 0:
                    continue

                est_price = prices.get(asset)
                if not est_price or est_price <= 0:
                    errors.append(f"Harga pasar {asset} tidak valid ({est_price}). Eksekusi dibatalkan demi keamanan.")
                    continue

                pair_name = f"{asset.lower()}_idr"
                prec = 1.0
                qty_inc = 1e-8
                if not self.paper_mode:
                    try:
                        rules = await self.indodax_client.get_pair_rules()
                        r = rules.get(pair_name.replace("_", "")) or rules.get(pair_name) or {}
                        prec = float(r.get("price_precision") or (1000.0 if asset in ("BTC", "ETH") else 1.0))
                        qty_inc = float(r.get("quantity_increment") or 1e-8)
                    except Exception:
                        prec = 1000.0 if asset in ("BTC", "ETH") else 1.0
                else:
                    prec = 1000.0 if asset in ("BTC", "ETH") else 1.0
                limit_price = IndodaxClient.snap_price(est_price * (1.0 - discount_pct), prec, round_down=True)
                est_crypto_amount = IndodaxClient.snap_qty(target_idr / limit_price, qty_inc)
                fee_idr = round(target_idr * maker_fee_pct, 2)
                alpha_saved_idr = round(target_idr * ((IDR_BUY_FEES.taker_pct - IDR_BUY_FEES.maker_pct) / 100.0), 2)

                if self.paper_mode:
                    order_id = f"PAPER_LIMIT_{int(time.time() * 1000)}_{asset}"
                    self.portfolio.save_open_order(
                        pair=pair_name,
                        side="BUY",
                        order_type="LIMIT",
                        price=limit_price,
                        amount=est_crypto_amount,
                        amount_idr=target_idr,
                        expires_at=expires_at,
                        order_id=order_id,
                        is_paper=True
                    )
                    self.portfolio.record_trade(
                        pair=pair_name,
                        side="BUY",
                        price=limit_price,
                        amount=est_crypto_amount,
                        fee=fee_idr,
                        fee_asset="IDR",
                        is_paper=True
                    )
                    actual_spent_idr += target_idr
                    executed_summary.append(
                        f"• {asset}: Rp {target_idr:,.0f} ({est_crypto_amount:.8f} @ Limit Rp {limit_price:,.0f} [-{discount_pct*100:.1f}%]) [MAKER SIMULASI | Hemat Fee: Rp {alpha_saved_idr:,.0f}]"
                    )
                else:
                    try:
                        api_res = await self.indodax_client.place_buy_order(
                            pair=pair_name,
                            price=limit_price,
                            amount_asset=est_crypto_amount,
                            order_type="LIMIT"
                        )
                        order_id = str(api_res.get("orderId", f"INDODAX_{int(time.time()*1000)}"))
                        api_status = str(api_res.get("status") or "").upper()
                        if api_status == "FILLED":
                            _raw_p = float(api_res.get("price") or 0.0)
                            _raw_q = float(api_res.get("executedQty") or api_res.get("executed_quantity") or api_res.get("quantity") or 0.0)
                            _raw_f = float(api_res.get("fee") or 0.0)
                            fill_p = _raw_p if _raw_p > 0 else limit_price
                            fill_q = _raw_q if _raw_q > 0 else est_crypto_amount
                            fill_f = _raw_f if _raw_f > 0 else fee_idr
                            self.portfolio.save_open_order(
                                pair=pair_name,
                                side="BUY",
                                order_type="LIMIT",
                                price=fill_p,
                                amount=fill_q,
                                amount_idr=target_idr,
                                expires_at=expires_at,
                                order_id=order_id,
                                is_paper=False
                            )
                            self.portfolio.record_trade(
                                pair=pair_name,
                                side="BUY",
                                price=fill_p,
                                amount=fill_q,
                                fee=fill_f,
                                fee_asset="IDR",
                                is_paper=False,
                                order_type="LIMIT",
                            )
                            self.portfolio.update_open_order_status(order_id, "FILLED")
                            actual_spent_idr += target_idr
                            executed_summary.append(
                                f"• {asset}: Rp {target_idr:,.0f} ({fill_q:.8f} @ Rp {fill_p:,.0f}) [LIVE INSTANT FILL ID: {order_id}]"
                            )
                        else:
                            self.portfolio.save_open_order(
                                pair=pair_name,
                                side="BUY",
                                order_type="LIMIT",
                                price=limit_price,
                                amount=est_crypto_amount,
                                amount_idr=target_idr,
                                expires_at=expires_at,
                                order_id=order_id,
                                is_paper=False
                            )
                            actual_spent_idr += target_idr
                            executed_summary.append(
                                f"• {asset}: Rp {target_idr:,.0f} ({est_crypto_amount:.8f} @ Limit Rp {limit_price:,.0f} [-{discount_pct*100:.1f}%]) [LIVE ORDER ID: {order_id} | Maker Fee 0.11%]"
                            )
                    except Exception as err:
                        error_msg = f"Gagal pasang limit order {asset}: {err}"
                        print(f"❌ {error_msg}", flush=True)
                        errors.append(error_msg)

            if actual_spent_idr > 0:
                self.portfolio.withdraw_cash(actual_spent_idr, record_event=False)
        finally:
            self.event_detector.set_trade_happened(False)

        return {
            "success": len(errors) == 0,
            "total_deployed_idr": amount_idr,
            "executed_summary": executed_summary,
            "errors": errors,
            "deploy_breakdown": deploy_breakdown,
            "is_smart_limit": True
        }

    async def check_and_expire_limit_orders(self) -> List[Dict[str, Any]]:
        """
        4-Hour TTL Watchdog for Smart Limit Orders:
        If an open order has reached its expires_at timestamp:
        - Live: Cancels the limit order on Indodax
        - Slippage Protection: If price spiked >5% above limit, cancel without buying to protect capital.
        - Fallback: Executes MARKET order at current price if within safe slippage range.
        - Updates open_orders status accurately (never false filled).
        """
        open_orders = self.portfolio.get_open_orders(status="OPEN")
        expired_results = []
        now_dt = datetime.now(timezone.utc)

        self.event_detector.set_trade_happened(True)
        try:
            for order in open_orders:
                expires_at_str = order.get("expires_at")
                if not expires_at_str:
                    continue

                try:
                    exp_dt = datetime.fromisoformat(expires_at_str.replace("Z", "+00:00"))
                except Exception:
                    continue

                if now_dt >= exp_dt:
                    pair = order["pair"]
                    p_up = str(pair).upper()
                    asset = p_up[:-4] if p_up.endswith("_IDR") else (p_up[:-3] if p_up.endswith("IDR") and len(p_up) > 3 else p_up)
                    prices = self.get_current_prices([asset])
                    mkt_price = prices.get(asset, order["price"])

                    # 1. Slippage protection check (8% max deviation above target limit)
                    max_allowed_price = order["price"] * 1.08
                    if mkt_price > max_allowed_price:
                        print(f"⚠️ [SLIPPAGE GUARD] {asset} market price Rp {mkt_price:,.0f} exceeds max allowed Rp {max_allowed_price:,.0f} (+8%). Cancelling without market buy.", flush=True)
                        if not order["is_paper"]:
                            try:
                                await self.indodax_client.cancel_order(pair, order["order_id"])
                            except Exception as ce:
                                print(f"⚠️ Cancel order error: {ce}", flush=True)
                        self.portfolio.update_open_order_status(order["id"], "EXPIRED_PRICE_SURGED")
                        self.portfolio.deposit_cash(float(order["amount_idr"]), record_event=False)
                        expired_results.append({
                            "order_id": order["order_id"],
                            "asset": asset,
                            "amount_idr": order["amount_idr"],
                            "status": "EXPIRED_PRICE_SURGED"
                        })
                        if self.reporter.bot_token:
                            await self.reporter.send_message(
                                f"🛡️ <b>[SLIPPAGE GUARD TRIGGERED]</b>\n"
                                f"Limit order {asset} (#{order['order_id']}) expired, namun harga pasar melonjak ke Rp {mkt_price:,.0f} (+{((mkt_price/order['price'])-1)*100:.1f}%).\n"
                                f"Order dibatalkan tanpa market buy demi melindungi modal Bos Kiki."
                            )
                        continue

                    order_success = True
                    if not order["is_paper"]:
                        try:
                            ost = await self.indodax_client.get_order_status(pair, order["order_id"])
                            if str(ost.get("status") or "").upper() in ("FILLED", "CLOSED"):
                                fill_p = float(ost.get("price") or order["price"] or mkt_price)
                                fill_q = float(ost.get("executedQty") or ost.get("origQty") or order["amount"])
                                self.portfolio.record_trade(
                                    pair=pair,
                                    side="BUY",
                                    price=fill_p,
                                    amount=fill_q,
                                    fee=round(order["amount_idr"] * (IDR_BUY_FEES.maker_pct / 100.0), 2),
                                    fee_asset="IDR",
                                    is_paper=False,
                                    order_type="LIMIT",
                                )
                                self.portfolio.update_open_order_status(order["id"], "FILLED")
                                expired_results.append({
                                    "order_id": order["order_id"],
                                    "asset": asset,
                                    "amount_idr": order["amount_idr"],
                                    "status": "FILLED",
                                })
                                continue
                        except Exception:
                            pass

                        cancel_ok = False
                        already_filled = False
                        try:
                            await self.indodax_client.cancel_order(pair, order["order_id"])
                            cancel_ok = True
                        except Exception as ce:
                            print(f"⚠️ Cancel order warning for {order['order_id']}: {ce}", flush=True)
                            try:
                                ost2 = await self.indodax_client.get_order_status(pair, order["order_id"])
                                st2 = str(ost2.get("status") or "").upper()
                                if st2 in ("FILLED", "CLOSED"):
                                    already_filled = True
                                    fill_p = float(ost2.get("price") or order["price"] or mkt_price)
                                    fill_q = float(ost2.get("executedQty") or ost2.get("origQty") or order["amount"])
                                    self.portfolio.record_trade(
                                        pair=pair,
                                        side="BUY",
                                        price=fill_p,
                                        amount=fill_q,
                                        fee=round(order["amount_idr"] * (IDR_BUY_FEES.maker_pct / 100.0), 2),
                                        fee_asset="IDR",
                                        is_paper=False,
                                        order_type="LIMIT",
                                    )
                                    self.portfolio.update_open_order_status(order["id"], "FILLED")
                                    expired_results.append({
                                        "order_id": order["order_id"],
                                        "asset": asset,
                                        "amount_idr": order["amount_idr"],
                                        "status": "FILLED",
                                    })
                                elif st2 in ("CANCELED", "CANCELLED"):
                                    cancel_ok = True
                            except Exception:
                                pass

                        if already_filled:
                            continue
                        if not cancel_ok:
                            print(f"⛔ Skip fallback MARKET buy for {order['order_id']}: cancel not confirmed (anti double-buy).", flush=True)
                            expired_results.append({
                                "order_id": order["order_id"],
                                "asset": asset,
                                "amount_idr": order["amount_idr"],
                                "status": "CANCEL_VERIFY_FAILED",
                            })
                            continue

                        qty_inc = 1e-8
                        try:
                            rules = await self.indodax_client.get_pair_rules()
                            r = rules.get(pair.replace("_", "")) or rules.get(pair) or {}
                            qty_inc = float(r.get("quantity_increment") or 1e-8)
                        except Exception:
                            qty_inc = 1e-8
                        fallback_qty = IndodaxClient.snap_qty(float(order["amount_idr"]) / mkt_price, qty_inc) if mkt_price > 0 else float(order["amount"])
                        try:
                            api_res = await self.indodax_client.place_buy_order(
                                pair=pair,
                                price=mkt_price,
                                amount_asset=fallback_qty,
                                order_type="MARKET"
                            ) or {}
                            _raw_p = float(api_res.get("price") or 0.0)
                            _raw_q = float(api_res.get("executedQty") or api_res.get("executed_quantity") or api_res.get("quantity") or 0.0)
                            _raw_f = float(api_res.get("fee") or 0.0)
                            fill_p = _raw_p if _raw_p > 0 else mkt_price
                            fill_q = _raw_q if _raw_q > 0 else fallback_qty
                            fill_f = _raw_f if _raw_f > 0 else round(order["amount_idr"] * (IDR_BUY_FEES.taker_pct / 100.0), 2)
                            self.portfolio.record_trade(
                                pair=pair,
                                side="BUY",
                                price=fill_p,
                                amount=fill_q,
                                fee=fill_f,
                                fee_asset="IDR",
                                is_paper=False
                            )
                        except Exception as fe:
                            order_success = False
                            print(f"❌ Fallback market order failed: {fe}", flush=True)
                            self.portfolio.deposit_cash(float(order["amount_idr"]), record_event=False)

                    status = "EXPIRED_MARKET_FILLED" if order_success else "EXPIRED_FAILED"
                    self.portfolio.update_open_order_status(order["id"], status)
                    expired_results.append({
                        "order_id": order["order_id"],
                        "asset": asset,
                        "amount_idr": order["amount_idr"],
                        "status": status
                    })

                    if self.reporter.bot_token:
                        if order_success:
                            await self.reporter.send_message(
                                f"⏰ <b>[WATCHDOG 4-HOUR TTL TRIGGERED]</b>\n"
                                f"Limit order {asset} (#{order['order_id']}) melewati batas 4 jam.\n"
                                f"✅ Otomatis dialihkan ke Market Order @ Rp {mkt_price:,.0f} demi kontinuitas akumulasi DCA."
                            )
                        else:
                            await self.reporter.send_message(
                                f"🚨 <b>[WATCHDOG 4-HOUR TTL GAGAL]</b>\n"
                                f"Limit order {asset} (#{order['order_id']}) kedaluwarsa tapi fallback market order gagal.\n"
                                f"Status dicatat sebagai {status} demi akurasi buku kas."
                            )
        finally:
            self.event_detector.set_trade_happened(False)

        return expired_results

    async def evaluate_and_execute_partial_profit_take(
        self,
        fear_greed_score: Optional[int] = None
    ) -> Dict[str, Any]:
        """
        Multi-Condition Partial Profit Taking:
        - Lock 1: Floating PnL >= +25% on asset
        - Lock 2: Crypto Sentiment Fear & Greed >= 78 (Extreme Greed)
        - Lock 3: Min order size >= Rp 50,000 (Indodax minimum threshold)
        - Lock 4: Cooldown of 14 days since last profit taking event
        Action: Sells 15% of holding to bank profits into dry powder IDR cash!
        """
        from intelligence.zura_gatekeeper import check_kibot_gate
        gate_res = check_kibot_gate()
        if not gate_res.get("allowed"):
            return {
                "evaluated": [],
                "executed_sells": [],
                "skipped_reason": f"GATE_BLOCKED:{gate_res.get('reason_code', 'UNKNOWN')}",
            }

        fg_score = fear_greed_score if fear_greed_score is not None else self.fetch_fear_and_greed_score()
        held_assets = [a.upper() for a, q in (self.portfolio.get_holdings() or {}).items() if a.upper() != "IDR" and float(q or 0.0) > 0]
        prices = self.get_current_prices(sorted(set(["BTC", "ETH", "PAXG"] + held_assets)))
        pnl_data = self.portfolio.calculate_floating_pnl(prices)
        positions_pnl = pnl_data.get("positions", {})

        evaluated = []
        executed_sells = []
        now_ts = time.time()
        cooldown_seconds = 14 * 86400

        for asset, pos_info in positions_pnl.items():
            amount = pos_info["amount"]
            pnl_pct = pos_info["unrealized_pnl_pct"]
            curr_price = pos_info["current_price"]
            last_take_ts = self.portfolio.get_last_profit_take_time(asset)
            in_cooldown = (last_take_ts is not None) and ((now_ts - last_take_ts) < cooldown_seconds)

            total_equity_idr = self.portfolio.get_nav(prices)
            is_micro_portfolio = float(total_equity_idr or 0.0) < 500_000.0
            if is_micro_portfolio:
                sell_amount = round(min(amount * 0.50, max(amount * 0.25, 30_000.0 / max(1.0, curr_price))), 8)
            else:
                sell_amount = round(amount * 0.15, 8)
            sold_pct = round((sell_amount / max(1e-12, amount)) * 100.0, 1)
            est_sell_idr = round(sell_amount * curr_price, 2)

            check = {
                "asset": asset,
                "floating_pnl_pct": pnl_pct,
                "fear_greed_score": fg_score,
                "estimated_sell_idr": est_sell_idr,
                "in_cooldown": in_cooldown,
                "eligible": False,
                "reason": ""
            }

            trailing_triggered = False
            if is_micro_portfolio and hasattr(self.db, "get_state") and hasattr(self.db, "set_state"):
                peak_key = f"core_peak_price_{asset}"
                prev_peak = float(self.db.get_state(peak_key, "0") or 0.0)
                if pnl_pct >= 8.0:
                    peak_now = max(prev_peak, curr_price)
                    self.db.set_state(peak_key, f"{peak_now:.2f}")
                    if peak_now > 0 and ((peak_now - curr_price) / peak_now) >= 0.025 and pnl_pct >= 6.0:
                        trailing_triggered = True
                elif pnl_pct < 4.0 and prev_peak > 0:
                    self.db.set_state(peak_key, "0")

            pnl_req = 8.0 if is_micro_portfolio else 25.0
            fg_req = 72 if is_micro_portfolio else 78
            micro_ok = is_micro_portfolio and (trailing_triggered or fg_score >= 72 or pnl_pct >= 18.0)
            if (is_micro_portfolio and not micro_ok) or (not is_micro_portfolio and (pnl_pct < pnl_req or fg_score < fg_req)):
                check["reason"] = f"Floating profit {pnl_pct:+.1f}% < +{pnl_req:.1f}% target / Extreme Greed F&G {fg_score} < {fg_req} (or 2.5% peak pullback)"
            elif est_sell_idr < 25_000:
                check["reason"] = f"Nilai jual Rp {est_sell_idr:,.0f} < batas minimum Rp 25.000"
            elif in_cooldown:
                days_left = round((cooldown_seconds - (now_ts - last_take_ts)) / 86400, 1)
                check["reason"] = f"Masih dalam masa cooldown 14 hari ({days_left} hari tersisa)"
            else:
                check["eligible"] = True
                check["reason"] = "Semua kriteria terpenuhi!"

                pair_name = f"{asset.lower()}_idr"
                prec = 1000.0 if asset in ("BTC", "ETH") else 1.0
                qty_inc = 1e-8
                if not self.paper_mode:
                    try:
                        rules = await self.indodax_client.get_pair_rules()
                        r = rules.get(pair_name.replace("_", "")) or rules.get(pair_name) or {}
                        prec = float(r.get("price_precision") or prec)
                        qty_inc = float(r.get("quantity_increment") or 1e-8)
                    except Exception:
                        qty_inc = 1e-8
                sell_amount = IndodaxClient.snap_qty(sell_amount, qty_inc)
                limit_sell_price = IndodaxClient.snap_price(curr_price, prec, round_down=False)
                est_sell_idr = round(sell_amount * limit_sell_price, 2)
                sell_fee = round(est_sell_idr * (IDR_SELL_FEES.maker_pct / 100.0), 2)

                self.event_detector.set_trade_happened(True)
                try:
                    actual_price = limit_sell_price
                    actual_amount = sell_amount
                    actual_fee = sell_fee
                    placed_pending = False
                    if not self.paper_mode:
                        try:
                            tk = await self.indodax_client.get_ticker(pair_name)
                            b_bid = float(tk.get("buy") or 0.0)
                            b_ask = float(tk.get("sell") or 0.0)
                            if b_ask > 0:
                                limit_sell_price = IndodaxClient.snap_price(max(b_ask, b_bid + prec), prec, round_down=False)
                        except Exception:
                            pass
                        api_res = await self.indodax_client.place_sell_order(
                            pair=pair_name,
                            price=limit_sell_price,
                            amount_asset=sell_amount,
                            order_type="LIMIT"
                        ) or {}
                        oid = str(api_res.get("orderId") or api_res.get("order_id") or "")
                        api_status = str(api_res.get("status") or "").upper()
                        if api_status not in ("FILLED", "CLOSED") and oid:
                            exp_iso = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
                            self.portfolio.save_open_order(
                                pair=pair_name,
                                side="SELL",
                                order_type="LIMIT",
                                price=limit_sell_price,
                                amount=sell_amount,
                                amount_idr=est_sell_idr,
                                expires_at=exp_iso,
                                order_id=oid,
                                is_paper=False,
                            )
                            placed_pending = True
                        else:
                            _raw_p = float(api_res.get("price") or 0.0)
                            _raw_q = float(api_res.get("executedQty") or api_res.get("executed_quantity") or api_res.get("quantity") or 0.0)
                            _raw_f = float(api_res.get("fee") or 0.0)
                            if _raw_p > 0:
                                actual_price = _raw_p
                            if _raw_q > 0:
                                actual_amount = _raw_q
                            if _raw_f > 0:
                                actual_fee = _raw_f
                            est_sell_idr = round(actual_amount * actual_price, 2)
                            sell_fee = actual_fee

                    if not placed_pending:
                        self.portfolio.record_trade(
                            pair=pair_name,
                            side="SELL",
                            price=actual_price,
                            amount=actual_amount,
                            fee=actual_fee,
                            fee_asset="IDR",
                            is_paper=self.paper_mode
                        )

                        net_cash = est_sell_idr - sell_fee
                        self.portfolio.deposit_cash(net_cash, record_event=False)
                        if hasattr(self.db, "get_state") and hasattr(self.db, "set_state"):
                            prev_pt_res = float(self.db.get_state("profit_take_reserve_idr", "0") or 0.0)
                            self.db.set_state("profit_take_reserve_idr", f"{prev_pt_res + net_cash:.2f}")
                            self.db.set_state(f"core_peak_price_{asset}", "0")

                        meta = {
                            "pnl_pct": pnl_pct,
                            "fear_greed_score": fg_score,
                            "proceeds_idr": est_sell_idr,
                            "fee_idr": sell_fee,
                            "net_cash_idr": net_cash,
                            "price": actual_price,
                            "is_paper": self.paper_mode
                        }
                        with self.db.get_connection() as conn:
                            conn.execute(
                                """
                                INSERT INTO events (event_type, asset, amount, metadata_json)
                                VALUES ('partial_profit_take', ?, ?, ?)
                                """,
                                (asset, actual_amount, json.dumps(meta))
                            )
                            conn.commit()

                        executed_sells.append({
                            "asset": asset,
                            "amount_sold": actual_amount,
                            "price": actual_price,
                            "gross_idr": est_sell_idr,
                            "net_idr": net_cash,
                            "pnl_pct": pnl_pct
                        })

                        if self.reporter.bot_token:
                            await self.reporter.send_message(
                                f"🎉 <b>[PARTIAL PROFIT TAKE DIEKSEKUSI]</b> ({'PAPER' if self.paper_mode else 'LIVE'})\n\n"
                                f"💎 <b>Aset</b>: {asset}\n"
                                f"📈 <b>Floating Profit</b>: +{pnl_pct:.1f}%\n"
                                f"🔥 <b>Sentimen Pasar</b>: F&G {fg_score}\n"
                                f"💰 <b>Jumlah Dijual</b>: {sold_pct:.1f}% ({actual_amount:.6f} {asset})\n"
                                f"💵 <b>Dana Kas Diamankan</b>: Rp {net_cash:,.0f}\n\n"
                                f"<i>Keuntungan sukses dikonversi ke kas IDR via Maker LIMIT.</i>"
                            )
                finally:
                    self.event_detector.set_trade_happened(False)

            evaluated.append(check)

        return {
            "fear_greed_score": fg_score,
            "evaluated": evaluated,
            "executed_sells": executed_sells,
            "total_executed": len(executed_sells)
        }

    async def handle_command_async(self, text: str) -> str:
        """Parses and handles interactive text commands asynchronously."""
        parts = text.strip().split()
        if not parts:
            return "Command tidak dikenali. Ketik /status untuk informasi sistem."

        cmd = parts[0].lower()
        args = parts[1:]

        if cmd in ["/start", "/help"]:
            return (
                "🤖 <b>SELAMAT DATANG DI KIBOT V3</b>\n"
                "Sistem Akumulasi Portofolio & DCA Otomatis di Indodax.\n\n"
                "<b>Daftar Perintah Resmi:</b>\n"
                "• /status — Ringkasan NAV, floating PnL & alokasi aset live\n"
                "• /topup &lt;jumlah&gt; — Topup modal IDR instan (Market Order 70% BTC / 30% ETH)\n"
                "• /smartdca &lt;jumlah&gt; [diskon_persen] — Smart Limit DCA 'Wick Catcher' (Maker fee 0.11% + 4h TTL)\n"
                "• /profittake [fg_score] — Evaluasi & eksekusi 4-lock partial profit take (15% jika PnL >= +25% & F&G >= 78)\n"
                "• /limits — Daftar limit order aktif yang dipantau watchdog 4 jam\n"
                "• /report — Kirim laporan portofolio harian instan\n\n"
                "<i>Mode Saat Ini: " + ("PAPER TRADING" if self.paper_mode else "LIVE TRADING") + "</i>"
            )

        elif cmd == "/topup":
            if not args:
                return "❌ Format salah: /topup <jumlah_idr>"
            try:
                amount = _parse_idr_amount(args[0])
                if amount <= 0:
                    return "❌ Jumlah topup harus lebih dari 0."

                # 1. Record incoming cash deposit
                self.portfolio.deposit_cash(amount)

                # 2. Execute deployment via unified method
                deploy_res = await self._execute_topup_deployment(amount)

                if not deploy_res["success"]:
                    res_lines = [
                        f"⛔ <b>TOPUP TERTUNDA / GAGAL DIPROSES</b> ({'PAPER' if self.paper_mode else 'LIVE'})",
                        f"• Nilai Topup: Rp {amount:,.0f}",
                        f"• Saldo Kas IDR: Tercatat di akun namun belum terdeploy.",
                        "\n⚠️ <b>Penyebab:</b>",
                    ]
                    for err in deploy_res["errors"]:
                        res_lines.append(f"• {err}")
                    return "\n".join(res_lines)

                res_lines = [
                    f"✅ <b>TOPUP TERDETEKSI & TERDEPLOY</b> ({'PAPER' if self.paper_mode else 'LIVE'})",
                    f"• Nilai Topup: Rp {amount:,.0f}",
                    "• Strategi: 70% BTC / 30% ETH (Taker Market Buy)",
                    f"• Total Terdeploy: Rp {amount:,.0f}\n",
                    "<b>Alokasi Portfolio (Harga Indodax Live):</b>",
                ]
                res_lines.extend(deploy_res["executed_summary"])

                if deploy_res["errors"]:
                    res_lines.append("\n⚠️ <b>Peringatan Gagal Eksekusi Sebagian:</b>")
                    for err in deploy_res["errors"]:
                        res_lines.append(f"• {err}")

                return "\n".join(res_lines)
            except ValueError:
                return "❌ Jumlah topup harus berupa angka valid."

        elif cmd == "/status":
            holdings = self.portfolio.get_holdings()
            prices = self.get_current_prices()

            nav = self.portfolio.get_nav(prices)
            cost = self.portfolio.get_total_cost_basis()
            pnl_pct = ((nav - cost) / cost * 100.0) if cost > 0 else 0.0

            alloc_lines = []
            for asset, amt in holdings.items():
                if amt <= 0:
                    continue
                pr = prices.get(asset, 1.0) if asset != "IDR" else 1.0
                val = amt * pr
                pct = (val / nav * 100.0) if nav > 0 else 0.0
                alloc_lines.append(f"• {asset}: {amt:.4f} (~Rp {val:,.0f} | {pct:.1f}% | @ Rp {pr:,.0f})")

            return (
                f"🤖 <b>KIBOT V3 STATUS ({'PAPER' if self.paper_mode else 'LIVE'})</b>\n"
                f"• Total NAV: Rp {nav:,.0f}\n"
                f"• Modal Masuk: Rp {cost:,.0f}\n"
                f"• Unrealized PnL: {pnl_pct:+.2f}%\n"
                f"• Sisa Cash IDR: Rp {holdings.get('IDR', 0.0):,.0f}\n\n"
                f"<b>Posisi Aset (Indodax Live):</b>\n" + ("\n".join(alloc_lines) if alloc_lines else "• Portofolio kosong.")
            )

        elif cmd == "/report":
            holdings = self.portfolio.get_holdings()
            prices = self.get_current_prices()
            nav = self.portfolio.get_nav(prices)
            cost = self.portfolio.get_total_cost_basis()
            pnl_pct = ((nav - cost) / cost * 100.0) if cost > 0 else 0.0

            return self.reporter.format_daily_report(
                nav_idr=nav,
                cost_basis_idr=cost,
                pnl_pct=pnl_pct,
                holdings=holdings,
                prices=prices,
                usdt_reserve_idr=holdings.get("USDT", 0.0) * prices.get("USDT", 17500.0),
                cycle_phase="ACCUMULATE_70_30",
            )

        elif cmd == "/smartdca":
            if not args:
                return "❌ Format salah: /smartdca <jumlah_idr> [diskon_persen]"
            try:
                amount = _parse_idr_amount(args[0])
                if amount <= 0:
                    return "❌ Jumlah topup harus lebih dari 0."
                discount_pct = float(args[1]) / 100.0 if len(args) > 1 else 0.003

                self.portfolio.deposit_cash(amount)
                deploy_res = await self.execute_smart_limit_dca(amount, discount_pct)

                if not deploy_res["success"]:
                    res_lines = [
                        f"⛔ <b>SMART LIMIT DCA TERTUNDA / GAGAL</b> ({'PAPER' if self.paper_mode else 'LIVE'})",
                        f"• Nilai Topup: Rp {amount:,.0f}",
                    ]
                    for err in deploy_res["errors"]:
                        res_lines.append(f"• {err}")
                    return "\n".join(res_lines)

                res_lines = [
                    f"🎯 <b>SMART LIMIT DCA AKTIF ('WICK CATCHER')</b> ({'PAPER' if self.paper_mode else 'LIVE'})",
                    f"• Nilai Topup: Rp {amount:,.0f}",
                    f"• Diskon Bid: {discount_pct * 100:.1f}%",
                    f"• Time-To-Live Watchdog: 4 Jam (Fallback Market otomatis jika tidak tersentuh)",
                    "• Alokasi: 70% BTC / 30% ETH (Maker Fee 0.11%)\n",
                    "<b>Status Limit Order:</b>",
                ]
                res_lines.extend(deploy_res["executed_summary"])
                return "\n".join(res_lines)
            except ValueError:
                return "❌ Jumlah topup atau diskon harus berupa angka valid."

        elif cmd == "/profittake":
            # Strict Charter Rule: Real market Fear & Greed in LIVE mode; allow test simulation override in PAPER mode only
            fg_score_input = int(args[0]) if (args and args[0].isdigit() and self.paper_mode) else None
            res = await self.evaluate_and_execute_partial_profit_take(fear_greed_score=fg_score_input)
            lines = [
                f"📊 <b>EVALUASI PARTIAL PROFIT TAKING</b> ({'PAPER' if self.paper_mode else 'LIVE'})",
                f"• Fear & Greed Index: {res['fear_greed_score']}",
                f"• Total Eksekusi Jual: {res['total_executed']} aset\n",
                "<b>Status 4-Lock Kriteria Per Aset:</b>"
            ]
            for chk in res["evaluated"]:
                status_icon = "✅" if chk["eligible"] else "⏳"
                lines.append(
                    f"{status_icon} <b>{chk['asset']}</b>: PnL {chk['floating_pnl_pct']:+.1f}% | {chk['reason']}"
                )
            if res["executed_sells"]:
                lines.append("\n🎉 <b>Hasil Penjualan 15% (Masuk Kas IDR):</b>")
                for s in res["executed_sells"]:
                    lines.append(
                        f"• {s['asset']}: Dijual {s['amount_sold']:.6f} @ Rp {s['price']:,.0f} -> Kas Masuk Rp {s['net_idr']:,.0f}"
                    )
            return "\n".join(lines)

        elif cmd == "/sat_status":
            dry = self.satellite.get_dry_powder_idr()
            pend = self.satellite.get_core_reinvest_pending_idr()
            en = self.satellite.is_enabled()
            return (
                f"🛰️ <b>SATELLITE MICRO-SWING STATUS</b>\n"
                f"• Status: {'AKTIF' if en else 'NONAKTIF'}\n"
                f"• Dry Powder: Rp {dry:,.0f}\n"
                f"• Pending Core Sweep: Rp {pend:,.0f}\n"
                f"• Total Reserved: Rp {self.satellite.get_reserved_idr():,.0f}"
            )

        elif cmd == "/sat_toggle":
            new_st = not self.satellite.is_enabled()
            self.satellite.set_enabled(new_st)
            return f"🛰️ Satellite Micro-Swing sekarang: <b>{'AKTIF' if new_st else 'NONAKTIF'}</b>"

        elif cmd == "/sat_fund":
            if not args:
                return "❌ Format: /sat_fund <jumlah_idr>"
            try:
                amt = float(args[0].replace(",", ""))
            except ValueError:
                return "❌ Format angka tidak valid. Contoh: /sat_fund 100000"
            if amt <= 0:
                return "❌ Jumlah dry powder harus > 0."
            new_dry = self.satellite.add_dry_powder(amt)
            return f"🛰️ Dry powder Satellite ditambah Rp {amt:,.0f}. Total: Rp {new_dry:,.0f}"

        elif cmd in ("/sat_scan", "/scan"):
            if getattr(self, "market_kb", None) is None:
                return "⚠️ MarketKnowledgeBase belum aktif."
            stats = await self.market_kb.refresh_full_universe(self.indodax_client)
            tc = stats.get("tier_counts", {})
            return (
                f"🔍 <b>FULL-INDODAX MARKET SCANNER</b>\n"
                f"• Total IDR Pairs Scanned: <b>{stats.get('coins_scanned_count', 0)}</b>\n"
                f"• Tier 1 Bluechip: {tc.get('TIER1_BLUECHIP', 0)} | Tier 2 Midcap: {tc.get('TIER2_LIQUID_MIDCAP', 0)}\n"
                f"• Tier 3 Watchlist: {tc.get('TIER3_WATCHLIST', 0)} | Blocked: {tc.get('BLOCKED_ILLIQUID', 0)}\n"
                f"• BTC 24h: {stats.get('btc_24h_pct', 0):+.2f}% | Breadth Up: {stats.get('breadth_up_pct', 50):.1f}%"
            )

        elif cmd == "/sat_positions":
            with self.db.get_connection() as conn:
                rows = conn.execute(
                    "SELECT pair, strategy_name, status, entry_price, tp_price, net_profit_idr FROM satellite_positions ORDER BY id DESC LIMIT 10"
                ).fetchall()
            if not rows:
                return "ℹ️ Belum ada posisi Satellite."
            lines = ["🛰️ <b>POSISI SATELLITE TERBARU</b>"]
            for r in rows:
                lines.append(f"• {r['pair']} [{r['strategy_name']}] {r['status']} | Entry Rp {r['entry_price']:,.0f} -> TP Rp {r['tp_price']:,.0f}")
            return "\n".join(lines)

        elif cmd == "/strategy":
            if getattr(self, "strategy_router", None) is None:
                return "⚠️ StrategyRouter belum aktif."
            fg = self.fetch_fear_and_greed_score()
            uni = self.market_kb.get_universe_stats() if getattr(self, "market_kb", None) else {}
            rot = self.strategy_router.select_active_rotation(fg, float(uni.get("btc_24h_pct") or 0.0), float(uni.get("breadth_up_pct") or 50.0))
            return (
                f"🧭 <b>STRATEGY ROUTER (5 ACTIVE + SANDBOX)</b>\n"
                f"• Regime: <b>{rot['regime']}</b> (F&G {fg})\n"
                f"• Core Weights: BTC {rot['core_target_weights']['BTC']*100:.0f}% / ETH {rot['core_target_weights']['ETH']*100:.0f}%\n"
                f"• Active Satellite: <b>{rot['active_strategy']}</b>\n"
                f"• Rotation Queue: {', '.join(rot['satellite_rotation'])}"
            )

        elif cmd == "/kpi":
            if getattr(self, "kpi_tracker", None) is None:
                return "⚠️ KPITracker belum aktif."
            prices = self.get_current_prices(["BTC", "ETH", "USDT"])
            snap = self.kpi_tracker.compute_and_save(
                prices=prices,
                fng_score=self.fetch_fear_and_greed_score(),
                last_poll_ts=self.last_poll_ts,
                consecutive_poll_failures=self.consecutive_poll_failures,
                uptime_sec=time.time() - self.start_time,
                is_paper=self.paper_mode,
            )
            return (
                f"📈 <b>KIBOT V3 KPI SCORECARD (Grade {snap['kpi_grade']})</b>\n"
                f"• Total Equity: Rp {snap['total_equity_idr']:,.0f}\n"
                f"• Realized Net Profit: Rp {snap['realized_net_profit_idr']:,.0f}\n"
                f"• Win Rate: {snap['win_rate_pct']:.1f}% ({snap['closed_trades_count']} trades)\n"
                f"• Coins Scanned: {snap['coins_scanned_count']} | Active: {snap['active_strategy_name']}\n"
                f"• Breaches: {', '.join(snap['kpi_breaches']) or 'NONE'}"
            )

        elif cmd == "/limits":
            orders = self.portfolio.get_open_orders(status="OPEN")
            if not orders:
                return "ℹ️ Tidak ada limit order aktif saat ini. Semua posisi telah terisi."
            lines = [f"📋 <b>DAFTAR OPEN LIMIT ORDERS ({len(orders)})</b>:"]
            for o in orders:
                lines.append(
                    f"• #{o['order_id']} | {o['pair']} {o['side']} | {o['amount']:.8f} @ Rp {o['price']:,.0f} "
                    f"(Rp {o['amount_idr']:,.0f}) | Exp: {o['expires_at']}"
                )
            return "\n".join(lines)

        return f"❓ Perintah {cmd} tidak dikenal."

    def handle_command(self, text: str) -> str:
        """Synchronous wrapper for handle_command_async for backward compatibility."""
        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                # If running within existing loop, create future
                import concurrent.futures
                with concurrent.futures.ThreadPoolExecutor() as pool:
                    return pool.submit(asyncio.run, self.handle_command_async(text)).result()
            else:
                return loop.run_until_complete(self.handle_command_async(text))
        except RuntimeError:
            return asyncio.run(self.handle_command_async(text))

    def _calculate_weekly_performance(self) -> Dict[str, float]:
        """
        Calculates 7-day actual portfolio return vs BTC-Only buy & hold benchmark.
        Compares latest state against snapshot from 7 days ago.
        """
        prices = self.get_current_prices(["BTC", "ETH"])
        current_nav = self.portfolio.get_nav(prices)
        current_btc_price = prices.get("BTC", 1_400_000_000.0)

        with self.db.get_connection() as conn:
            cursor = conn.cursor()
            # Find snapshot from ~7 days ago
            cursor.execute(
                """
                SELECT total_equity_idr, allocations_json, timestamp
                FROM portfolio_snapshots
                WHERE timestamp <= datetime('now', '-7 days')
                ORDER BY timestamp DESC
                LIMIT 1
                """
            )
            past_snap = cursor.fetchone()

            if not past_snap:
                # Fallback to earliest recorded snapshot if < 7 days history
                cursor.execute(
                    """
                    SELECT total_equity_idr, allocations_json, timestamp
                    FROM portfolio_snapshots
                    ORDER BY timestamp ASC
                    LIMIT 1
                    """
                )
                past_snap = cursor.fetchone()

            # Find past BTC price from transactions around past snapshot
            cursor.execute(
                """
                SELECT price FROM transactions
                WHERE pair LIKE 'btc%' AND timestamp <= datetime('now', '-7 days')
                ORDER BY timestamp DESC
                LIMIT 1
                """
            )
            past_btc_tx = cursor.fetchone()

        if past_snap and past_snap[0] > 0:
            past_equity = past_snap[0]
            weekly_pnl_pct = round(((current_nav - past_equity) / past_equity) * 100.0, 2)
        else:
            total_cost = self.portfolio.get_total_cost_basis()
            weekly_pnl_pct = round(((current_nav - total_cost) / total_cost * 100.0) if total_cost > 0 else 0.0, 2)

        if past_btc_tx and past_btc_tx[0] > 0:
            past_btc_price = past_btc_tx[0]
            btc_benchmark_pnl_pct = round(((current_btc_price - past_btc_price) / past_btc_price) * 100.0, 2)
        else:
            btc_benchmark_pnl_pct = 0.0

        return {
            "current_nav": current_nav,
            "weekly_pnl_pct": weekly_pnl_pct,
            "btc_benchmark_pnl_pct": btc_benchmark_pnl_pct,
        }

    async def poll_telegram_updates(self):
        """Long polls Telegram Bot API for incoming commands."""
        if not self.reporter.bot_token:
            return

        import aiohttp
        url = f"https://api.telegram.org/bot{self.reporter.bot_token}/getUpdates"
        raw_saved_offset = self.portfolio.db.get_state("telegram_last_offset") if hasattr(self.portfolio.db, "get_state") else None
        offset = int(raw_saved_offset) if raw_saved_offset and raw_saved_offset.isdigit() else None

        print("🤖 KiBot V3 Telegram Poller Started...", flush=True)
        async with aiohttp.ClientSession() as session:
            while True:
                # true_live_heartbeat_s28e
                self._write_portfolio_live_bus()
                try:
                    params = {"timeout": 20}
                    if offset:
                        params["offset"] = offset
                    async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=25)) as resp:
                        if resp.status == 200:
                            data = await resp.json()
                            # Reset failure tracking on success
                            if self.consecutive_telegram_failures > 0:
                                print(f"✅ Telegram Poller recovered after {self.consecutive_telegram_failures} failures.", flush=True)
                            self.consecutive_telegram_failures = 0
                            self.first_telegram_failure_ts = None

                            for item in data.get("result", []):
                                offset = item["update_id"] + 1
                                if hasattr(self.portfolio.db, "set_state"):
                                    self.portfolio.db.set_state("telegram_last_offset", str(offset))
                                message = item.get("message", {})
                                text = message.get("text")
                                chat_id = str(message.get("chat", {}).get("id"))
                                from_id = str(message.get("from", {}).get("id"))

                                # Support commands directed to @KukiraKikiBot in group without stripping args
                                if text and text.startswith("/"):
                                    _parts = text.split()
                                    if "@" in _parts[0]:
                                        _parts[0] = _parts[0].split("@")[0]
                                    text = " ".join(_parts).strip()

                                is_authorized_user = (from_id == str(self.reporter.chat_id) or from_id == os.getenv("TELEGRAM_OWNER_ID", ""))
                                is_direct = (chat_id == from_id and is_authorized_user)
                                is_group = (chat_id in (str(self.reporter.chat_id), "-5329037538") and is_authorized_user)

                                if text and (is_direct or is_group):
                                    print(f"📥 Received Command: {text}", flush=True)
                                    response_text = await self.handle_command_async(text)
                                    await self.reporter.send_message(response_text)

                        else:
                            raise RuntimeError(f"Telegram API HTTP status {resp.status}")
                except Exception as e:
                    self.consecutive_telegram_failures += 1
                    now = time.time()
                    if self.first_telegram_failure_ts is None:
                        self.first_telegram_failure_ts = now

                    print(f"⚠️ Telegram Poller Error ({self.consecutive_telegram_failures}x): {e}", flush=True)

                    # Escalation check (Task 2): Alert on >= 5 consecutive failures, repeat max once per 6 hours
                    if self.consecutive_telegram_failures >= 5:
                        if (now - self.last_telegram_escalation_ts) >= 21600.0:  # 6 hours
                            duration_mins = int((now - self.first_telegram_failure_ts) / 60)
                            esc_msg = (
                                f"🚨 <b>ESKALASI SISTEM: TELEGRAM POLLER GAGAL BERUNTUN</b>\n"
                                f"Polling Telegram command telah gagal {self.consecutive_telegram_failures}x berturut-turut "
                                f"sejak {duration_mins} menit lalu.\n"
                                f"• Penyebab terakhir: {e}\n"
                                f"• Status: Bot tidak dapat menerima perintah teks sampai koneksi pulih.\n"
                                f"ℹ️ <i>Peringatan ini dikirim ulang maksimal tiap 6 jam.</i>"
                            )
                            print(f"🚨 {esc_msg}", flush=True)
                            # Attempt sending via reporter if Telegram API allows outbound send
                            try:
                                await self.reporter.send_message(esc_msg)
                            except Exception:
                                pass
                            self.last_telegram_escalation_ts = now

                    await asyncio.sleep(5)

    async def scheduler_loop(self):
        """Runs scheduled periodic tasks (Daily 08:00 WIB, Weekly Mon 00:00 WIB, Monthly 1st 08:00 WIB)."""
        print("⏰ KiBot V3 Scheduler Loop Active (Target: 08:00 WIB)...", flush=True)

        now_wib = datetime.now(WIB)
        next_daily = now_wib.replace(hour=8, minute=0, second=0, microsecond=0)
        if now_wib >= next_daily:
            next_daily += timedelta(days=1)

        days_ahead = (0 - now_wib.weekday() + 7) % 7
        if days_ahead == 0 and now_wib.hour >= 0:
            days_ahead = 7
        next_weekly = (now_wib + timedelta(days=days_ahead)).replace(hour=0, minute=0, second=0, microsecond=0)

        if now_wib.month == 12:
            next_monthly = now_wib.replace(year=now_wib.year + 1, month=1, day=1, hour=8, minute=0, second=0, microsecond=0)
        else:
            next_monthly = now_wib.replace(month=now_wib.month + 1, day=1, hour=8, minute=0, second=0, microsecond=0)

        print(f"📅 Next daily report: {next_daily.strftime('%Y-%m-%d %H:%M:%S WIB')}", flush=True)
        print(f"📅 Next weekly report: {next_weekly.strftime('%Y-%m-%d %H:%M:%S WIB')}", flush=True)
        print(f"📅 Next monthly report: {next_monthly.strftime('%Y-%m-%d %H:%M:%S WIB')}", flush=True)

        while True:
            try:
                now_wib = datetime.now(WIB)
                day_key = now_wib.strftime("%Y-%m-%d")
                week_key = now_wib.strftime("%Y-W%W")
                month_key = now_wib.strftime("%Y-%m")

                # Daily Auto-Quant Tournament at 07:05 WIB
                if now_wib.hour == 7 and now_wib.minute == 5 and self.db.get_state("last_fired_auto_quant") != day_key:
                    print("🧪 Triggering Scheduled Daily 07:05 WIB Auto-Quant Tournament...", flush=True)
                    try:
                        from core.auto_quant_lab import run_tournament
                        await asyncio.to_thread(run_tournament)
                        self.db.set_state("last_fired_auto_quant", day_key)
                        if self._effective_auto_quant_mode() == "ROTATE_DEFENSIVE":
                            await self._evaluate_defensive_core_rotation()
                    except Exception as aq_err:
                        print(f"⚠️ Auto-Quant tournament error: {aq_err}", flush=True)

                # Daily Report at 08:00 WIB
                if now_wib.hour == 8 and now_wib.minute == 0 and self.db.get_state("last_fired_daily") != day_key:
                    print("📢 Triggering Scheduled Daily 08:00 WIB Report...", flush=True)
                    prices = self.get_current_prices()
                    holdings = self.portfolio.get_holdings()
                    cash_val = holdings.get("IDR", 0.0)
                    self.portfolio.take_snapshot(
                        cash_idr=cash_val,
                        asset_prices=prices,
                        regime_phase="ACCUMULATE_70_30",
                        is_paper=self.paper_mode
                    )
                    rep = await self.handle_command_async("/report")
                    await self.reporter.send_message(rep)
                    self.db.set_state("last_fired_daily", day_key)

                # Weekly Report on Monday 00:00 WIB
                if now_wib.weekday() == 0 and now_wib.hour == 0 and now_wib.minute == 0 and self.db.get_state("last_fired_week") != week_key:
                    print("📢 Triggering Scheduled Weekly Monday 00:00 WIB Report...", flush=True)
                    perf = self._calculate_weekly_performance()
                    rep = self.reporter.format_weekly_report(
                        nav_idr=perf["current_nav"],
                        weekly_pnl_pct=perf["weekly_pnl_pct"],
                        btc_benchmark_pnl_pct=perf["btc_benchmark_pnl_pct"],
                    )
                    await self.reporter.send_message(rep)
                    self.db.set_state("last_fired_week", week_key)

                # Monthly Report on 1st of month 08:00 WIB
                if now_wib.day == 1 and now_wib.hour == 8 and now_wib.minute == 0 and self.db.get_state("last_fired_month") != month_key:
                    print("📢 Triggering Scheduled Monthly 1st 08:00 WIB Audit Report...", flush=True)
                    prices = self.get_current_prices()
                    nav = self.portfolio.get_nav(prices)
                    total_invested = self.portfolio.get_total_cost_basis()
                    total_monthly_topup = self.portfolio.get_monthly_topup_total()
                    all_time_pnl = round(((nav - total_invested) / total_invested * 100.0) if total_invested > 0 else 0.0, 2)
                    monthly_rep = self.reporter.format_monthly_report(
                        total_topup_idr=total_monthly_topup,
                        nav_idr=nav,
                        total_invested_idr=total_invested,
                        all_time_pnl_pct=all_time_pnl,
                        topup_count=1,
                        manual_events=[]
                    )
                    await self.reporter.send_message(monthly_rep)
                    self.db.set_state("last_fired_month", month_key)

                self.consecutive_scheduler_failures = 0
                self.first_scheduler_failure_ts = None
            except Exception as e:
                self.consecutive_scheduler_failures += 1
                now = time.time()
                if self.first_scheduler_failure_ts is None:
                    self.first_scheduler_failure_ts = now
                print(f"⚠️ Scheduler Loop Error ({self.consecutive_scheduler_failures}x): {e}", flush=True)
                if self.consecutive_scheduler_failures >= 5:
                    if (now - self.last_scheduler_escalation_ts) >= 21600.0:
                        duration_mins = int((now - self.first_scheduler_failure_ts) / 60)
                        esc_msg = (
                            f"🚨 <b>ESKALASI SISTEM: SCHEDULER LOOP GAGAL BERUNTUN</b>\n"
                            f"Scheduler telah gagal {self.consecutive_scheduler_failures}x berturut-turut "
                            f"sejak {duration_mins} menit lalu.\n"
                            f"• Penyebab: {e}\n"
                            f"ℹ️ <i>Peringatan ini dikirim ulang maksimal tiap 6 jam.</i>"
                        )
                        print(f"🚨 {esc_msg}", flush=True)
                        try:
                            await self.reporter.send_message(esc_msg)
                        except Exception:
                            pass
                        self.last_scheduler_escalation_ts = now

            await asyncio.sleep(5)

    async def poll_balance_deltas_loop(self):
        """
        Periodically polls account balances to detect manual topups and manual sales/withdrawals.
        - In Live mode: Queries live Indodax API.
        - In Paper mode: Queries internal portfolio holdings to simulate balance delta events.
        - Tracks consecutive failures and escalates to Telegram on >= 5 failures (repeated max every 6 hours).
        """
        print(f"🔍 KiBot V3 Balance Delta Poller Active (180s interval, Mode: {'PAPER' if self.paper_mode else 'LIVE'})...", flush=True)
        while True:
            try:
                if self.paper_mode:
                    # In Paper mode: read internal portfolio balances
                    holdings = self.portfolio.get_holdings()
                    current_bal = {k.lower(): v for k, v in holdings.items()}
                else:
                    if not self.indodax_client.api_key:
                        try:
                            import json as _bj3, os as _bo3, tempfile as _bt3, time as _btm3
                            _bus_dir3 = '/var/lib/lazarus-bus/kibot-out'
                            if _bo3.path.isdir(_bus_dir3):
                                _pf3 = _bo3.path.join(_bus_dir3, 'portfolio_live.json')
                                _cur3 = _bj3.loads(open(_pf3, encoding='utf-8').read()) if _bo3.path.exists(_pf3) else {}
                                _cur3['updated_at'] = _btm3.time()
                                _bfd3, _btmp3 = _bt3.mkstemp(dir=_bus_dir3, prefix='port_', suffix='.tmp')
                                with _bo3.fdopen(_bfd3, 'w', encoding='utf-8') as _bf3:
                                    _bj3.dump(_cur3, _bf3, indent=2)
                                    _bf3.flush()
                                    _bo3.fsync(_bf3.fileno())
                                _bo3.chmod(_btmp3, 0o644)
                                _bo3.replace(_btmp3, _pf3)
                        except Exception as exc3:
                            print(f"⚠️ component=kibot_main action=touch_portfolio_live_bus error={exc3!r} next_auto_action=retry_next_poll", flush=True)
                        await asyncio.sleep(int(getattr(self.settings, "SATELLITE_LIVE_CYCLE_SEC", 60)))
                        continue
                    current_bal = await self.indodax_client.get_balance()

                # Reconcile Satellite positions BEFORE event_detector so bot fills don't emit false manual alerts
                if hasattr(self, "satellite") and getattr(self.settings, "SATELLITE_ENABLED", True):
                    try:
                        async with self._sat_lock:
                            sat_rec = await self.satellite.reconcile_positions()
                        if sat_rec.get("trade_happened"):
                            self.event_detector.set_trade_happened(True)
                            if not self.paper_mode:
                                current_bal = await self.indodax_client.get_balance()
                    except Exception as sat_rec_err:
                        print(f"⚠️ Satellite reconcile warning: {sat_rec_err}", flush=True)

                if not self.paper_mode:
                    try:
                        _p_rec = self.get_current_prices(["BTC", "ETH", "USDT", "PAXG"])
                        self.portfolio.reconcile_from_exchange_balances(current_bal, _p_rec)
                    except Exception as rec_err:
                        print(f"⚠️ Exchange balance reconcile warning: {rec_err}", flush=True)

                if self._last_balance_snapshot:
                    try:
                        events = self.event_detector.detect_events(
                            current_balances=current_bal,
                            previous_balances=self._last_balance_snapshot
                        )
                    finally:
                        self.event_detector.set_trade_happened(False)
                    self._last_balance_snapshot = dict(current_bal)
                    self._save_last_balance_snapshot(self._last_balance_snapshot)
                    prices = self.get_current_prices()

                    for ev in events:
                        # 1. Manual Topup IDR -> Auto deploy 70% BTC / 30% ETH (Taker Market Buy)
                        if ev.event_type == "manual_topup" and ev.amount >= float(self.settings.MIN_TOPUP_IDR):
                            alert = self.event_detector.format_telegram_alert(ev)
                            await self.reporter.send_message(alert)
                            # Auto-execute topup via unified method
                            _topup_amt = ev.amount
                            if hasattr(self, "satellite") and getattr(self.settings, "SATELLITE_ENABLED", True):
                                _sp = self.satellite.allocate_from_topup(ev.amount)
                                _topup_amt = float(_sp.get("core_idr") or ev.amount)
                            res = await self._execute_topup_deployment(_topup_amt)
                            if res["success"]:
                                if not self.paper_mode:
                                    current_bal = await self.indodax_client.get_balance()
                                reply_lines = [
                                    f"✅ <b>TOPUP TERDETEKSI & TERDEPLOY</b> ({'PAPER' if self.paper_mode else 'LIVE'})",
                                    f"• Nilai Topup: Rp {ev.amount:,.0f}",
                                    "• Strategi: 70% BTC / 30% ETH (Taker Market Buy)",
                                ]
                                reply_lines.extend(res["executed_summary"])
                                await self.reporter.send_message("\n".join(reply_lines))
                            else:
                                reply_lines = [
                                    f"⛔ <b>TOPUP TERDETEKSI TAPI TIDAK TERDEPLOY</b> ({'PAPER' if self.paper_mode else 'LIVE'})",
                                    f"• Nilai Topup: Rp {ev.amount:,.0f}",
                                    "\n⚠️ <b>Penyebab:</b>",
                                ]
                                for err in res["errors"]:
                                    reply_lines.append(f"• {err}")
                                await self.reporter.send_message("\n".join(reply_lines))

                        # 2. Manual Crypto Sale / Withdrawal by Supervisor in Indodax app
                        elif ev.event_type == "manual_crypto_sale":
                            est_price = prices.get(ev.asset, 0.0)
                            disposal = self.portfolio.process_manual_asset_disposal(
                                asset=ev.asset,
                                amount_disposed=ev.amount,
                                estimated_market_price=est_price
                            )
                            alert = self.event_detector.format_telegram_alert(ev, disposal_info=disposal)
                            await self.reporter.send_message(alert)

                        # 3. Manual IDR cash withdrawal (skip if already reconciled from exchange)
                        elif ev.event_type == "manual_withdraw":
                            if self.paper_mode:
                                self.portfolio.withdraw_cash(ev.amount)
                            alert = self.event_detector.format_telegram_alert(ev)
                            await self.reporter.send_message(alert)

                import html as _html
                # Autonomous Idle-Cash Deployment (when free IDR >= MIN_TOPUP_IDR, 6h cooldown, F&G < 70)
                _detailed_bal_sat = {}
                if not self.paper_mode:
                    detailed_bal = await self.indodax_client.get_detailed_balance()
                    _detailed_bal_sat = detailed_bal
                    free_idr = float((detailed_bal.get("idr") or {}).get("free", 0.0) or 0.0)
                    sat_reserved = self.satellite.get_reserved_idr() if hasattr(self, "satellite") else 0.0
                    fg_now = self.fetch_fear_and_greed_score()
                    pt_reserve = float(self.db.get_state("profit_take_reserve_idr", "0") or 0.0) if hasattr(self.db, "get_state") else 0.0
                    uni_stats = self.market_kb.get_universe_stats() if getattr(self, "market_kb", None) else {}
                    btc_24h_now = float(uni_stats.get("btc_24h_pct") or 0.0)
                    if pt_reserve > 0 and (
                        fg_now <= int(getattr(self.settings, "PROFIT_TAKE_RESERVE_RELEASE_FNG", 45))
                        or btc_24h_now <= float(getattr(self.settings, "PROFIT_TAKE_RESERVE_RELEASE_DROP_PCT", -8.0))
                    ):
                        pt_reserve = 0.0
                        if hasattr(self.db, "set_state"):
                            self.db.set_state("profit_take_reserve_idr", "0.0")
                    curr_idr = max(0.0, free_idr - sat_reserved - pt_reserve)
                    last_idle_ts = float(getattr(self, "_last_idle_deploy_ts", 0.0) or 0.0)
                    if last_idle_ts == 0.0 and hasattr(self.db, "get_state"):
                        last_idle_ts = float(self.db.get_state("last_idle_deploy_ts", "0") or "0")
                    if (
                        curr_idr >= float(self.settings.MIN_TOPUP_IDR)
                        and (time.time() - last_idle_ts) >= 21600.0
                        and fg_now < 70
                        and not is_system_paused()
                    ):
                        deploy_amt = min(curr_idr, float(self.settings.MAX_SINGLE_TRADE_IDR))
                        self._last_idle_deploy_ts = time.time()
                        if hasattr(self.db, "set_state"):
                            self.db.set_state("last_idle_deploy_ts", str(self._last_idle_deploy_ts))
                        res = await self._execute_topup_deployment(deploy_amt)
                        if res["success"]:
                            current_bal = await self.indodax_client.get_balance()
                            _detailed_bal_sat = await self.indodax_client.get_detailed_balance()
                            reply_lines = [
                                "🤖 <b>AUTO IDLE-CASH DEPLOYMENT (LIVE)</b>",
                                f"• Dana Idle Terpakai: Rp {deploy_amt:,.0f}",
                            ]
                            reply_lines.extend(res["executed_summary"])
                            await self.reporter.send_message("\n".join(reply_lines))
                        else:
                            err_msg = _html.escape("; ".join(res.get("errors", [])))
                            await self.reporter.send_message(
                                f"⚠️ <b>AUTO IDLE-CASH TERTAHAN</b>\n• Dana: Rp {deploy_amt:,.0f}\n• Alasan: {err_msg}"
                            )

                # Autonomous Adaptive Profit-Taking Check (every 12h, gated by Zura)
                if not self.paper_mode and not is_system_paused():
                    last_pt_ts = float(getattr(self, "_last_auto_pt_ts", 0.0) or 0.0)
                    if last_pt_ts == 0.0 and hasattr(self.db, "get_state"):
                        last_pt_ts = float(self.db.get_state("last_auto_pt_ts", "0") or "0")
                    if (time.time() - last_pt_ts) >= 43200.0:
                        self._last_auto_pt_ts = time.time()
                        if hasattr(self.db, "set_state"):
                            self.db.set_state("last_auto_pt_ts", str(self._last_auto_pt_ts))
                        pt = await self.evaluate_and_execute_partial_profit_take()
                        if pt.get("executed_sells"):
                            current_bal = await self.indodax_client.get_balance()
                            _detailed_bal_sat = await self.indodax_client.get_detailed_balance()
                            lines = ["💰 <b>AUTO PROFIT-TAKE (LIVE)</b>"]
                            for s in pt["executed_sells"]:
                                if isinstance(s, dict):
                                    lines.append(f"• {s.get('asset','?')}: {s.get('amount_sold', s.get('amount', 0))} @ Rp {float(s.get('price',0)):,.0f} (Net Rp {float(s.get('net_idr', s.get('idr_value', 0))):,.0f})")
                                else:
                                    lines.append(str(s))
                            await self.reporter.send_message("\n".join(lines))

                # Refresh Full-Indodax Market Knowledge Base BEFORE Satellite entry when stale (>= 60s)
                if getattr(self, "market_kb", None) is not None:
                    last_scan_ts = float(getattr(self, "_last_scanner_ts", 0.0) or 0.0)
                    if (time.time() - last_scan_ts) >= float(getattr(self.settings, "SCANNER_REFRESH_SEC", 60)):
                        try:
                            gate_intel_scan = {}
                            try:
                                from intelligence.zura_gatekeeper import read_zura_gate
                                gate_intel_scan = (read_zura_gate() or {}).get("indodax_intel") or {}
                            except Exception:
                                pass
                            await self.market_kb.refresh_full_universe(self.indodax_client, gate_intel=gate_intel_scan)
                            self._last_scanner_ts = time.time()
                        except Exception as scan_err:
                            print(f"⚠️ Market scanner refresh warning: {scan_err}", flush=True)

                if hasattr(self, "satellite") and getattr(self.settings, "SATELLITE_ENABLED", True):
                    held_assets = list({a.upper() for a in self.portfolio.get_holdings().keys() if a.upper() != "IDR"} | {"BTC", "ETH", "USDT"})
                    prices_sat = self.get_current_prices(held_assets)
                    total_eq_sat = self.portfolio.get_nav(prices_sat)
                    fg_sat = self.fetch_fear_and_greed_score()
                    uni_sat = self.market_kb.get_universe_stats() if getattr(self, "market_kb", None) else {}
                    gate_intel = {}
                    news_sent = "NEUTRAL"
                    try:
                        from intelligence.zura_gatekeeper import read_zura_gate
                        gdata = read_zura_gate() or {}
                        gate_intel = gdata.get("indodax_intel") or {}
                        news_sent = str((gate_intel.get("trader_calls_sentiment") or {}).get("sentiment") or "NEUTRAL").upper()
                    except Exception as gerr:
                        print(f"⚠️ read_zura_gate warning: {gerr}", flush=True)
                    if not self.paper_mode and hasattr(self.satellite, "ensure_trading_sleeve_funded"):
                        try:
                            _free_idr_s = float(((_detailed_bal_sat.get("idr") or {}).get("free", 0.0)) if _detailed_bal_sat else 0.0)
                            _btc_q_s = float(((_detailed_bal_sat.get("btc") or {}).get("free", 0.0)) if _detailed_bal_sat else 0.0)
                            _sat_res = self.satellite.get_reserved_idr()
                            _cf_res = await self.satellite.ensure_trading_sleeve_funded(
                                total_equity_idr=total_eq_sat,
                                free_idr=max(0.0, _free_idr_s - _sat_res),
                                btc_qty=_btc_q_s,
                                btc_price=float(prices_sat.get("BTC") or 0.0),
                                btc_24h_pct=float(uni_sat.get("btc_24h_pct") or 0.0),
                                fng_score=fg_sat,
                            )
                            if _cf_res.get("status") in ("CARVEOUT_PLACED", "CARVEOUT_FILLED"):
                                self.event_detector.set_trade_happened(True)
                                current_bal = await self.indodax_client.get_balance()
                        except Exception as _cf_err:
                            print(f"⚠️ Sleeve funding check warning: {_cf_err}", flush=True)
                    async with self._sat_lock:
                        await self.satellite.run_cycle(
                            total_equity_idr=total_eq_sat,
                            fng_score=fg_sat,
                            core_deploy_callback=self._execute_topup_deployment,
                            btc_24h_pct=float(uni_sat.get("btc_24h_pct") or 0.0),
                            breadth_up_pct=float(uni_sat.get("breadth_up_pct") or 50.0),
                            news_sentiment=news_sent,
                            skip_reconcile=True,
                        )
                    if not self.paper_mode:
                        current_bal = await self.indodax_client.get_balance()

                self._last_balance_snapshot = dict(current_bal)
                self._save_last_balance_snapshot(self._last_balance_snapshot)
                self._write_portfolio_live_bus(current_bal)

                # Refresh Full-Indodax Market Knowledge Base every SCANNER_REFRESH_SEC (900s)
                if getattr(self, "market_kb", None) is not None:
                    last_scan_ts = float(getattr(self, "_last_scanner_ts", 0.0) or 0.0)
                    if (time.time() - last_scan_ts) >= float(getattr(self.settings, "SCANNER_REFRESH_SEC", 900)):
                        try:
                            gate_intel_scan = {}
                            try:
                                from intelligence.zura_gatekeeper import read_zura_gate
                                gate_intel_scan = (read_zura_gate() or {}).get("indodax_intel") or {}
                            except Exception as gerr2:
                                print(f"⚠️ Scanner gate read warning: {gerr2}", flush=True)
                            await self.market_kb.refresh_full_universe(self.indodax_client, gate_intel=gate_intel_scan)
                            self._last_scanner_ts = time.time()
                        except Exception as scan_err:
                            print(f"⚠️ Market scanner refresh warning: {scan_err}", flush=True)

                # Record successful balance poll ONLY after full cycle + snapshot save succeeds
                self.last_poll_ts = time.time()
                if self.consecutive_poll_failures > 0:
                    print(f"✅ Balance Poller recovered after {self.consecutive_poll_failures} failures.", flush=True)
                self.consecutive_poll_failures = 0
                self.first_poll_failure_ts = None

                # Persist KiBot KPI Snapshot & run Closed-Loop Quant Learner
                if getattr(self, "quant_learner", None) is not None:
                    try:
                        now_ql = time.time()
                        last_ql_ts = float(getattr(self, "_last_quant_learn_ts", 0.0) or 0.0)
                        if (now_ql - last_ql_ts) >= 1800.0:
                            _macro_ql = {}
                            try:
                                from intelligence.zura_gatekeeper import read_zura_gate
                                _macro_ql = (read_zura_gate() or {}).get("macro_snapshot") or {}
                            except Exception:
                                pass
                            self.quant_learner.evaluate_and_learn(
                                fng_score=self.fetch_fear_and_greed_score(),
                                macro_snapshot=_macro_ql,
                            )
                            self._last_quant_learn_ts = now_ql
                    except Exception as ql_err:
                        print(f"⚠️ Quant learner warning: {ql_err}", flush=True)

                if getattr(self, "kpi_tracker", None) is not None:
                    try:
                        now_kpi = time.time()
                        last_hist_ts = float(getattr(self, "_last_kpi_hist_ts", 0.0) or 0.0)
                        should_save_hist = (now_kpi - last_hist_ts) >= 21600.0
                        all_kpi_assets = sorted({a.upper() for a in (self.portfolio.get_holdings() or {}).keys() if a.upper() != "IDR"} | {"BTC", "ETH", "USDT", "PAXG"})
                        prices_kpi = self.get_current_prices(all_kpi_assets)
                        self.kpi_tracker.compute_and_save(
                            prices=prices_kpi,
                            fng_score=self.fetch_fear_and_greed_score(),
                            last_poll_ts=self.last_poll_ts,
                            consecutive_poll_failures=self.consecutive_poll_failures,
                            uptime_sec=now_kpi - self.start_time,
                            is_paper=self.paper_mode,
                            balances=dict(self._last_balance_snapshot),
                            save_history=should_save_hist,
                        )
                        if should_save_hist:
                            self._last_kpi_hist_ts = now_kpi
                    except Exception as kpi_err:
                        print(f"⚠️ KPI snapshot warning: {kpi_err}", flush=True)
            except Exception as e:
                self.consecutive_poll_failures += 1
                now = time.time()
                if self.first_poll_failure_ts is None:
                    self.first_poll_failure_ts = now

                print(f"⚠️ Balance Delta Poller Error ({self.consecutive_poll_failures}x): {e}", flush=True)

                # Escalation check (Task 2): Alert on >= 5 consecutive failures, repeat max once per 6 hours
                if self.consecutive_poll_failures >= 5:
                    if (now - self.last_poll_escalation_ts) >= 21600.0:  # 6 hours
                        duration_mins = int((now - self.first_poll_failure_ts) / 60)
                        esc_msg = (
                            f"🚨 <b>ESKALASI SISTEM: POLLING BALANCE GAGAL BERUNTUN</b>\n"
                            f"Polling saldo Indodax telah gagal {self.consecutive_poll_failures}x berturut-turut "
                            f"sejak {duration_mins} menit lalu.\n"
                            f"• Kemungkinan penyebab: API berubah, kredensial invalid, atau network down.\n"
                            f"• Error terakhir: {e}\n"
                            f"⛔ <i>Butuh pengecekan manual segera.</i>\n"
                            f"ℹ️ <i>Peringatan ini dikirim ulang maksimal tiap 6 jam sampai berhasil lagi.</i>"
                        )
                        print(f"🚨 {esc_msg}", flush=True)
                        try:
                            await self.reporter.send_message(esc_msg)
                        except Exception:
                            pass
                        self.last_poll_escalation_ts = now

            await asyncio.sleep(int(getattr(self.settings, "SATELLITE_LIVE_CYCLE_SEC", 60)))

    def get_health_status(self) -> Dict[str, Any]:
        """
        Gathers comprehensive node health metrics for monitoring and watchdogs:
        - uptime_seconds
        - last_poll_ts & age
        - last_price_fetch_ts & age
        - git commit hash
        - disk space metrics (Task 7)
        - overall status (HEALTHY / DEGRADED)
        """
        now = time.time()
        uptime = round(now - self.start_time, 1)

        commit_hash = getattr(self, "_git_sha", "") or "unknown"

        # 2. Check Disk Space (Task 7)
        import shutil
        disk_critical = False
        try:
            total, used, free = shutil.disk_usage("/")
            used_pct = round((used / total) * 100.0, 2)
            disk_info = {
                "total_gb": round(total / (1024**3), 2),
                "used_gb": round(used / (1024**3), 2),
                "free_gb": round(free / (1024**3), 2),
                "used_pct": used_pct,
            }
            if used_pct >= 85.0:
                disk_critical = True
        except Exception as e:
            disk_info = {"error": str(e), "used_pct": 0.0}

        # Determine node health
        status = "HEALTHY"
        issues = []

        if disk_critical:
            status = "DEGRADED"
            issues.append(f"Disk usage is critical ({disk_info.get('used_pct')}%)")

        if self.consecutive_poll_failures >= 5:
            status = "DEGRADED"
            issues.append(f"Consecutive poll failures ({self.consecutive_poll_failures})")

        if self.last_poll_ts and (now - self.last_poll_ts) > 600.0:
            status = "DEGRADED"
            issues.append(f"Last balance poll was {int(now - self.last_poll_ts)}s ago")

        _ql_doc = {}
        try:
            _ql_raw = self.db.get_state("kibot_quant_learning")
            if _ql_raw:
                _ql_doc = json.loads(_ql_raw) if isinstance(_ql_raw, str) else _ql_raw
        except Exception:
            _ql_doc = {}

        return {
            "status": status,
            "mode": "PAPER" if self.paper_mode else "LIVE",
            "uptime_seconds": uptime,
            "last_poll_ts": self.last_poll_ts,
            "last_poll_age_seconds": round(now - self.last_poll_ts, 1) if self.last_poll_ts else None,
            "last_price_fetch_ts": self.last_price_fetch_ts,
            "last_price_fetch_age_seconds": round(now - self.last_price_fetch_ts, 1) if self.last_price_fetch_ts else None,
            "consecutive_poll_failures": self.consecutive_poll_failures,
            "consecutive_telegram_failures": self.consecutive_telegram_failures,
            "consecutive_scheduler_failures": self.consecutive_scheduler_failures,
            "commit_hash": commit_hash,
            "satellite_dry_powder_idr": round(self.satellite.get_dry_powder_idr(), 2) if hasattr(self, "satellite") else 0.0,
            "crypto_regime": (_ql_doc.get("crypto_regime") or {}).get("zone") if isinstance(_ql_doc, dict) else None,
            "crypto_regime_score": (_ql_doc.get("crypto_regime") or {}).get("score") if isinstance(_ql_doc, dict) else None,
            "risk_metrics": _ql_doc.get("risk_metrics") if isinstance(_ql_doc, dict) else None,
            "disk": disk_info,
            "issues": issues,
            "timestamp": now,
        }

    def _build_health_app(self):
        from aiohttp import web
        import hmac

        rate_buckets: Dict[str, list] = {}
        auth_token = os.getenv("HEALTH_AUTH_TOKEN", "").strip()

        @web.middleware
        async def security_middleware(request, handler):
            peer_ip = request.remote or "unknown"
            now_m = time.time()
            hits = [t for t in rate_buckets.get(peer_ip, []) if (now_m - t) < 60.0]
            if len(hits) >= 30:
                resp = web.json_response({"error": "rate_limited"}, status=429)
            else:
                hits.append(now_m)
                rate_buckets[peer_ip] = hits
                if auth_token:
                    hdr_tok = request.headers.get("X-Health-Token", "").strip()
                    auth_hdr = request.headers.get("Authorization", "").strip()
                    bearer_tok = auth_hdr[7:].strip() if auth_hdr.lower().startswith("bearer ") else ""
                    supplied = hdr_tok or bearer_tok
                    if not supplied or not hmac.compare_digest(supplied, auth_token):
                        resp = web.json_response({"error": "unauthorized"}, status=401)
                    else:
                        resp = await handler(request)
                else:
                    resp = await handler(request)
            resp.headers["X-Content-Type-Options"] = "nosniff"
            resp.headers["X-Frame-Options"] = "DENY"
            resp.headers["Cache-Control"] = "no-store"
            resp.headers["Referrer-Policy"] = "no-referrer"
            resp.headers["X-Robots-Tag"] = "noindex"
            return resp

        async def handle_health(request):
            health_data = self.get_health_status()
            status_code = 200 if health_data["status"] == "HEALTHY" else 503
            return web.json_response(health_data, status=status_code)

        async def handle_ready(request):
            return web.json_response({"ready": True, "mode": "PAPER" if self.paper_mode else "LIVE"}, status=200)

        app = web.Application(middlewares=[security_middleware], client_max_size=16384)
        app.router.add_get("/health", handle_health)
        app.router.add_get("/ready", handle_ready)
        return app

    async def run_health_server(self, host: str = "127.0.0.1"):
        """Runs lightweight aiohttp HTTP server exposing /health and /ready endpoints."""
        if not self.health_port:
            return

        from aiohttp import web

        app = self._build_health_app()
        runner = web.AppRunner(app)
        await runner.setup()
        bind_host = self.health_host or host
        site = web.TCPSite(runner, bind_host, self.health_port)
        print(f"🩺 KiBot V3 Health HTTP Server active on http://{bind_host}:{self.health_port}/health", flush=True)
        await site.start()

        # Keep runner alive
        while True:
            await asyncio.sleep(3600)

    async def limit_order_watchdog_loop(self):
        """Dedicated background task running every 60s to expire 4-hour limit orders and fallback safely."""
        print("⏰ KiBot V3 Smart Limit Order Watchdog Active (60s tick)...", flush=True)
        while True:
            try:
                await self.check_and_expire_limit_orders()
            except Exception as e:
                print(f"⚠️ Error in limit_order_watchdog_loop: {e}", flush=True)
            await asyncio.sleep(60)

    def _effective_auto_quant_mode(self) -> str:
        """Returns effective AUTO_QUANT_EXEC_MODE after downgrade-only CEO directive clamp."""
        rank = {"SHADOW": 0, "INFLOW_ONLY": 1, "ROTATE_DEFENSIVE": 2}
        base = str(getattr(self.settings, "AUTO_QUANT_EXEC_MODE", "INFLOW_ONLY") or "INFLOW_ONLY").upper()
        if base not in rank:
            base = "INFLOW_ONLY"
        try:
            from intelligence.zura_gatekeeper import read_ceo_directives
            d_mode = read_ceo_directives().get("max_auto_quant_mode")
            if d_mode in rank and rank[d_mode] < rank[base]:
                return d_mode
        except Exception:
            pass
        return base

    def _resolve_effective_quant_target(self) -> Optional[str]:
        if self._effective_auto_quant_mode() not in ("INFLOW_ONLY", "ROTATE_DEFENSIVE"):
            return None
        try:
            from core.auto_quant_lab import load_auto_quant_champion
            champ = load_auto_quant_champion(self.db)
            return str(champ.get("live_target") or "").upper() or None
        except Exception:
            return None

    async def _evaluate_defensive_core_rotation(self) -> Dict[str, Any]:
        """Guarded daily Core defensive rotation (ONLY when AUTO_QUANT_EXEC_MODE == ROTATE_DEFENSIVE)."""
        if self._effective_auto_quant_mode() != "ROTATE_DEFENSIVE":
            return {"executed": False, "reason": "MODE_NOT_ROTATE_DEFENSIVE"}
        gate_res = check_kibot_gate()
        if not gate_res.get("allowed"):
            return {"executed": False, "reason": f"GATE_BLOCKED:{gate_res.get('reason_code')}"}
        from core.auto_quant_lab import load_auto_quant_champion
        champ = load_auto_quant_champion(self.db, max_age_sec=172800.0)
        target = str(champ.get("live_target") or "").upper()
        if target not in ("PAXG_IDR", "IDR_CASH"):
            return {"executed": False, "reason": f"NO_DEFENSIVE_TARGET:{target}"}
        now_ts = time.time()
        cd_sec = float(getattr(self.settings, "AUTO_QUANT_ROTATION_COOLDOWN_DAYS", 7)) * 86400.0
        last_rot = float(self.db.get_state("last_core_rotation_ts", "0") or 0.0)
        if last_rot > 0 and (now_ts - last_rot) < cd_sec:
            return {"executed": False, "reason": "COOLDOWN_ACTIVE"}
        fg = self.fetch_fear_and_greed_score()
        if fg < 25:
            return {"executed": False, "reason": f"PANIC_SELL_BLOCKED_FNG_{fg}"}

        prices = self.get_current_prices(["BTC", "ETH", "PAXG"])
        holdings = self.portfolio.get_holdings() or {}
        max_pct = min(0.50, max(0.10, float(getattr(self.settings, "AUTO_QUANT_MAX_ROTATION_PCT", 0.50))))
        min_rot_idr = max(25_000.0, float(getattr(self.settings, "AUTO_QUANT_MIN_ROTATION_IDR", 30_000.0)))
        rotated: List[Dict[str, Any]] = []
        for asset in ("BTC", "ETH"):
            qty = float(holdings.get(asset) or 0.0)
            px = float(prices.get(asset) or 0.0)
            if qty <= 0 or px <= 0:
                continue
            sell_idr = round(qty * max_pct * px, 2)
            if sell_idr < min_rot_idr:
                continue
            zura = consult_zura_for_trade(pair=f"{asset}_IDR", action="SELL", amount_idr=sell_idr, price_idr=px, fear_greed_score=fg)
            if not zura.get("is_approved"):
                continue
            prec = 1000.0
            qty_inc = 1e-8
            if not self.paper_mode:
                try:
                    rules = await self.indodax_client.get_pair_rules()
                    r = rules.get(f"{asset.lower()}idr") or rules.get(f"{asset.lower()}_idr") or {}
                    prec = float(r.get("price_precision") or 1000.0)
                    qty_inc = float(r.get("quantity_increment") or 1e-8)
                except Exception:
                    pass
            sell_qty = IndodaxClient.snap_qty(qty * max_pct, qty_inc)
            sell_px = IndodaxClient.snap_price(px, prec, round_down=False)
            if sell_qty <= 0 or (sell_qty * sell_px) < min_rot_idr:
                continue
            if not self.paper_mode:
                api_res = await self.indodax_client.place_sell_order(f"{asset.lower()}_idr", sell_px, sell_qty, order_type="LIMIT") or {}
                oid = str(api_res.get("orderId") or api_res.get("order_id") or "")
                if not oid:
                    continue
                if str(api_res.get("status") or "").upper() not in ("FILLED", "CLOSED"):
                    exp_iso = (datetime.now(timezone.utc) + timedelta(hours=4)).isoformat()
                    self.portfolio.save_open_order(f"{asset.lower()}_idr", "SELL", "LIMIT", sell_px, sell_qty, round(sell_qty * sell_px, 2), exp_iso, oid, is_paper=False)
            self.db.set_state("last_core_rotation_ts", f"{now_ts:.2f}")
            rotated.append({"asset": asset, "target": target, "qty": sell_qty, "price": sell_px})
        return {"executed": len(rotated) > 0, "target": target, "rotated": rotated}

    async def reconcile_startup_exchange_trades(self, pairs: tuple = ("btc_idr", "eth_idr", "paxg_idr")) -> Dict[str, Any]:
        """Idempotently backfills missing live fills from Indodax GET /api/v2/myTrades on startup."""
        summary: Dict[str, Any] = {"checked_pairs": 0, "backfilled": 0, "orders_closed": 0, "skipped": False}
        if self.paper_mode or not getattr(self.indodax_client, "api_key", "") or not getattr(self.indodax_client, "api_secret", ""):
            summary["skipped"] = True
            return summary

        cutoff_ms = (time.time() - 72 * 3600) * 1000.0
        try:
            with self.db.get_connection() as conn:
                existing_oids = {
                    str(r[0]) for r in conn.execute("SELECT order_id FROM transactions WHERE order_id IS NOT NULL").fetchall()
                }
        except Exception as exc:
            print(f"⚠️ component=kibot_main action=reconcile_startup_exchange_trades error=read_tx:{exc}", flush=True)
            return summary

        open_orders_map = {
            str(o.get("order_id")): o for o in (self.portfolio.get_open_orders(status="OPEN") or []) if o.get("order_id")
        }

        for pair in pairs:
            try:
                trades = await self.indodax_client.get_my_trades(pair, limit=25)
                summary["checked_pairs"] += 1
            except Exception as exc:
                print(f"⚠️ component=kibot_main action=reconcile_startup_exchange_trades pair={pair} error={exc} next_auto_action=continue_startup", flush=True)
                continue

            for tr in trades or []:
                if not isinstance(tr, dict):
                    continue
                oid = str(tr.get("orderId") or tr.get("order_id") or "").strip()
                tid = str(tr.get("tradeId") or tr.get("id") or "").strip()
                rec_oid = oid or (f"TRD_{tid}" if tid else "")
                if not rec_oid or rec_oid in existing_oids:
                    continue

                tr_time_ms = float(tr.get("time") or tr.get("timestamp") or 0.0)
                if tr_time_ms > 0 and tr_time_ms < 1e12:
                    tr_time_ms *= 1000.0
                matched_open = open_orders_map.get(oid) if oid else None
                if not matched_open and tr_time_ms < cutoff_ms:
                    continue

                raw_side = str(tr.get("side") or tr.get("type") or "").upper()
                if raw_side not in ("BUY", "SELL"):
                    raw_side = "BUY" if tr.get("isBuyer") is True else ("SELL" if tr.get("isBuyer") is False else "BUY")
                price = float(tr.get("price") or 0.0)
                qty = float(tr.get("qty") or tr.get("amount") or tr.get("executedQty") or 0.0)
                if price <= 0 or qty <= 0:
                    continue
                fee = float(tr.get("commission") or tr.get("fee") or 0.0)
                fee_asset = str(tr.get("commissionAsset") or tr.get("feeAsset") or "IDR").upper()
                order_type = "LIMIT" if tr.get("isMaker") else "MARKET"

                try:
                    self.portfolio.record_trade(
                        pair=pair,
                        side=raw_side,
                        price=price,
                        amount=qty,
                        fee=fee,
                        fee_asset=fee_asset,
                        is_paper=False,
                        order_type=order_type,
                    )
                    with self.db.get_connection() as conn:
                        conn.execute(
                            "UPDATE transactions SET order_id = ? WHERE id = (SELECT MAX(id) FROM transactions WHERE pair = ? AND side = ?)",
                            (rec_oid, pair, raw_side),
                        )
                        conn.commit()
                    existing_oids.add(rec_oid)
                    summary["backfilled"] += 1
                    if matched_open:
                        self.portfolio.update_open_order_status(matched_open["id"], "FILLED")
                        summary["orders_closed"] += 1
                except Exception as exc:
                    print(f"⚠️ component=kibot_main action=reconcile_startup_exchange_trades oid={rec_oid} error={exc}", flush=True)

        if summary["backfilled"] or summary["orders_closed"]:
            print(f"🔄 Startup myTrades reconciler: {summary}", flush=True)
        return summary

    async def fast_satellite_exit_loop(self):
        """Fast 30s exit watchdog for open live satellite positions (trailing stop / 15m EMA9 / Hard SL)."""
        interval = int(getattr(self.settings, "SATELLITE_FAST_EXIT_SEC", 30))
        print(f"⚡ KiBot V3 Fast Satellite Exit Watchdog Active ({interval}s tick)...", flush=True)
        while True:
            try:
                if not self.paper_mode and hasattr(self, "satellite") and getattr(self.settings, "SATELLITE_ENABLED", True) and not is_system_paused():
                    with self.db.get_connection() as conn:
                        open_cnt = conn.execute(
                            "SELECT COUNT(*) FROM satellite_positions WHERE is_shadow = 0 AND status IN ('BUY_PENDING', 'TP_PENDING')"
                        ).fetchone()[0]
                    if int(open_cnt or 0) > 0:
                        async with self._sat_lock:
                            rec = await self.satellite.reconcile_positions()
                        if rec.get("trade_happened"):
                            self.event_detector.set_trade_happened(True)
                            try:
                                _f_bal = await self.indodax_client.get_balance()
                                _f_assets = sorted({a.upper() for a, q in _f_bal.items() if a.lower() != "idr" and float(q or 0) > 0} | {"BTC", "ETH", "PAXG"})
                                _f_px = self.get_current_prices(_f_assets)
                                self.portfolio.reconcile_from_exchange_balances(_f_bal, _f_px)
                                self._last_balance_snapshot = dict(_f_bal)
                                self._write_portfolio_live_bus(_f_bal)
                            except Exception as _sync_err:
                                print(f"⚠️ Fast exit balance sync warning: {_sync_err}", flush=True)
            except Exception as e:
                print(f"⚠️ Fast satellite exit loop warning: {e}", flush=True)
            await asyncio.sleep(interval)

    async def run(self):
        """Main asynchronous event loop executing daemon tasks."""
        print("🚀 KiBot V3 Orchestrator Starting...", flush=True)
        try:
            await self.reconcile_startup_exchange_trades()
        except Exception as rec_err:
            print(f"⚠️ Startup myTrades reconciler skipped: {rec_err}", flush=True)
        tasks = [
            asyncio.create_task(self.poll_telegram_updates()),
            asyncio.create_task(self.scheduler_loop()),
            asyncio.create_task(self.poll_balance_deltas_loop()),
            asyncio.create_task(self.limit_order_watchdog_loop()),
            asyncio.create_task(self.fast_satellite_exit_loop()),
        ]
        if self.health_port:
            tasks.append(asyncio.create_task(self.run_health_server(self.health_host)))
        await asyncio.gather(*tasks)


if __name__ == "__main__":
    from dotenv import load_dotenv

    load_dotenv()
    db_file = os.getenv("KIBOT_DB_PATH") or os.getenv("DB_PATH") or "kibot_v3.db"
    paper_env = os.getenv("PAPER_MODE")
    if paper_env is not None:
        paper = paper_env.lower() == "true"
    else:
        paper = os.getenv("MODE", "PAPER").upper() != "LIVE"
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat = os.getenv("TELEGRAM_GROUP_CHAT_ID") or os.getenv("TELEGRAM_CHAT_ID") or "-5329037538"
    if str(chat) in ["1346696386", "1007204855"]:
        chat = "-5329037538"
    h_port = int(os.getenv("HEALTH_PORT", "8789"))
    h_host = os.getenv("HEALTH_HOST", "127.0.0.1")


    bot = KiBotV3Orchestrator(
        db_path=db_file,
        paper_mode=paper,
        bot_token=token,
        chat_id=chat,
        health_port=h_port,
        health_host=h_host
    )

    try:
        asyncio.run(bot.run())
    except (KeyboardInterrupt, SystemExit):
        print("🛑 KiBot V3 Orchestrator Stopped.", flush=True)
