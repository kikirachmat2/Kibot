"""
Module: core.satellite_swing
Satellite Micro-Swing Harvester (15% of topup/equity, 50/50 Core/Satellite flywheel).
Supports full lifecycle:
  reconcile_positions (BUY_PENDING -> TP_PENDING -> CLOSED_TP / CLOSED_BE / CANCELLED_EXPIRED)
  -> sweep_core_profits -> execute_entries (via StrategyRouter) + Shadow Trial ticks.
"""

import json
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional

from config.fees import IDR_BUY_FEES, IDR_SELL_FEES
from config.settings import settings
from ingestion.indodax_client import IndodaxClient
from intelligence.zura_gatekeeper import consult_zura_for_trade


class SatelliteSwingManager:
    """Manages Satellite Micro-Swing & 5-Strategy rotating positions with strict fee-positive math."""

    def __init__(
        self,
        db,
        portfolio_or_client,
        indodax_client=None,
        reporter=None,
        settings_override=None,
        paper_mode: bool = True,
        market_kb=None,
        strategy_router=None,
    ):
        self.db = db
        if isinstance(portfolio_or_client, IndodaxClient):
            self.portfolio = None
            self.client = portfolio_or_client
            self.reporter = indodax_client
        else:
            self.portfolio = portfolio_or_client
            self.client = indodax_client
            self.reporter = reporter
        self.paper_mode = paper_mode
        self.market_kb = market_kb
        self.strategy_router = strategy_router

    # ------------------------------------------------------------------
    # State Helpers
    # ------------------------------------------------------------------
    def _get_float_state(self, key: str, default: float = 0.0) -> float:
        raw = self.db.get_state(key)
        if raw is None:
            return default
        try:
            return float(raw)
        except (TypeError, ValueError):
            return default

    def _set_float_state(self, key: str, val: float) -> None:
        self.db.set_state(key, f"{float(val):.4f}")

    def get_dry_powder_idr(self) -> float:
        return self._get_float_state("sat_dry_powder_idr", 0.0)

    def add_dry_powder(self, amount_idr: float) -> float:
        new_val = max(0.0, self.get_dry_powder_idr() + float(amount_idr or 0.0))
        self._set_float_state("sat_dry_powder_idr", new_val)
        return new_val

    def get_core_reinvest_pending_idr(self) -> float:
        return self._get_float_state("sat_core_reinvest_pending_idr", 0.0)

    def _set_core_reinvest_pending_idr(self, val: float) -> None:
        self._set_float_state("sat_core_reinvest_pending_idr", max(0.0, val))

    def get_reserved_idr(self) -> float:
        """IDR reserved by Satellite (dry powder + pending Core sweep), protected from Core idle-cash sweep."""
        return round(self.get_dry_powder_idr() + self.get_core_reinvest_pending_idr(), 2)

    def is_enabled(self) -> bool:
        raw = self.db.get_state("sat_enabled")
        if raw is not None:
            return str(raw).strip().lower() in ("1", "true", "yes", "on")
        return bool(getattr(settings, "SATELLITE_ENABLED", True))

    def set_enabled(self, enabled: bool) -> None:
        self.db.set_state("sat_enabled", "true" if enabled else "false")

    # ------------------------------------------------------------------
    # Capital Allocation & Scaling
    # ------------------------------------------------------------------
    def allocate_from_topup(self, topup_idr: float, total_equity_idr: float = 0.0) -> Dict[str, float]:
        """Splits topup into Core (85%) and Satellite (15%) when enabled and equity >= 200k."""
        topup = float(topup_idr or 0.0)
        if topup <= 0:
            return {"core_idr": 0.0, "sat_idr": 0.0}
        if not self.is_enabled():
            return {"core_idr": topup, "sat_idr": 0.0}

        alloc_pct = float(getattr(settings, "SATELLITE_ALLOC_PCT", 0.15))
        sat_idr = round(topup * alloc_pct, 2)
        core_idr = round(topup - sat_idr, 2)
        self.add_dry_powder(sat_idr)
        return {"core_idr": core_idr, "sat_idr": sat_idr}

    def compute_slot_budget(self, total_equity_idr: float) -> tuple:
        """Computes (slots, slot_budget_idr) based on equity & available dry powder."""
        dry = self.get_dry_powder_idr()
        min_trade = float(getattr(settings, "SATELLITE_MIN_TRADE_IDR", 30000.0))
        max_trade = float(getattr(settings, "SATELLITE_MAX_TRADE_IDR", 500000.0))
        if dry < min_trade:
            return (0, 0.0)
        target_cap = max(min_trade, min(max_trade, round(total_equity_idr * 0.15, 0)))
        budget = min(dry, target_cap)
        slots = max(1, int(dry // budget)) if budget > 0 else 0
        return (slots, budget)

    def get_status_summary(self, total_equity_idr: float = 0.0) -> Dict[str, Any]:
        slots, budget = self.compute_slot_budget(total_equity_idr)
        if not self.is_enabled():
            mode = "DISABLED"
        elif slots > 0:
            mode = "ACTIVE"
        else:
            mode = "DORMANT_ACCUMULATING"
        return {
            "mode": mode,
            "dry_powder_idr": self.get_dry_powder_idr(),
            "reserved_idr": self.get_reserved_idr(),
            "pending_core_idr": self.get_core_reinvest_pending_idr(),
            "slots": slots,
            "slot_budget_idr": budget,
        }

    # ------------------------------------------------------------------
    # Legacy Dip Scorer (kept for backward-compatibility with unit tests)
    # ------------------------------------------------------------------
    def score_candidates(
        self,
        summaries: Dict[str, Any],
        pair_rules: Dict[str, Any],
        fng_score: int,
        open_pairs: Optional[set] = None,
    ) -> Optional[List[Dict[str, Any]]]:
        if fng_score > 72:
            return None
        tickers = summaries.get("tickers", {}) if isinstance(summaries, dict) else {}
        open_p = open_pairs or set()
        allowed = set(getattr(settings, "SATELLITE_ALLOWED_PAIRS", ("ETH_IDR", "SOL_IDR", "XRP_IDR", "BTC_IDR")))
        out = []
        for pair in allowed:
            if pair in open_p:
                continue
            tid = pair.lower()
            cid = tid.replace("_", "")
            t = tickers.get(tid) or tickers.get(cid)
            if not t:
                continue
            last_p = float(t.get("last") or 0.0)
            buy_p = float(t.get("buy") or 0.0)
            sell_p = float(t.get("sell") or 0.0)
            high_p = float(t.get("high") or 0.0)
            low_p = float(t.get("low") or 0.0)
            vol_idr = float(t.get("vol_idr") or 0.0)
            if last_p <= 0 or buy_p <= 0 or sell_p <= 0 or high_p <= low_p:
                continue
            spread_pct = (sell_p - buy_p) / buy_p * 100.0
            rpos = (last_p - low_p) / (high_p - low_p)
            dip_pct = (high_p - last_p) / high_p * 100.0
            if vol_idr < 2_000_000_000.0 or spread_pct > 0.30 or rpos > 0.30 or not (2.5 <= dip_pct <= 6.5):
                continue
            rule = pair_rules.get(cid) or pair_rules.get(tid) or {}
            prec = float(rule.get("price_precision") or 1.0)
            raw_bid = min(last_p * 0.997, max(prec, sell_p - prec))
            limit_price = IndodaxClient.snap_price(raw_bid, prec, round_down=True)
            tp_price = IndodaxClient.snap_price(limit_price * 1.045, prec, round_down=False)
            be_price = IndodaxClient.snap_price(limit_price * 1.007, prec, round_down=False)
            out.append({
                "pair": pair,
                "asset": pair.split("_")[0],
                "strategy_name": "DIP_MEAN_REVERSION",
                "limit_price": limit_price,
                "tp_price": tp_price,
                "be_price": be_price,
                "tp_pct": 0.045,
                "be_pct": 0.007,
                "be_days": 14,
                "buy_ttl_hours": 6,
                "price_precision": prec,
                "quantity_increment": float(rule.get("quantity_increment") or 1e-8),
                "score": round(dip_pct * 10.0 + (vol_idr / 1e9) - spread_pct * 5.0, 2),
            })
        out.sort(key=lambda x: x["score"], reverse=True)
        return out[0] if out else None

    # ------------------------------------------------------------------
    # Step 1: Full Lifecycle Reconciliation (BUY_PENDING & TP_PENDING)
    # ------------------------------------------------------------------
    async def reconcile_positions(
        self,
        summaries: Optional[Dict[str, Any]] = None,
        pair_rules: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        summaries = summaries if summaries is not None else await self.client.get_summaries()
        pair_rules = pair_rules if pair_rules is not None else await self.client.get_pair_rules()
        tickers = summaries.get("tickers", {}) if isinstance(summaries, dict) else {}

        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        f_b = IDR_BUY_FEES.maker_pct / 100.0
        f_s = IDR_SELL_FEES.maker_pct / 100.0

        reconciled_fills = 0
        closed_positions = 0
        expired_buys = 0
        be_ratchets = 0
        trade_happened = False

        with self.db.get_connection() as conn:
            open_rows = conn.execute(
                "SELECT * FROM satellite_positions WHERE status IN ('BUY_PENDING', 'TP_PENDING') ORDER BY id ASC"
            ).fetchall()

        for row in open_rows:
            pos = dict(row)
            pid = pos["id"]
            pair = str(pos["pair"]).upper()
            asset = str(pos["asset"]).upper()
            status = str(pos["status"])
            is_shadow = int(pos.get("is_shadow") or 0) == 1
            is_paper = int(pos.get("is_paper") or 1) == 1 or is_shadow or self.paper_mode
            tid = pair.lower()
            cid = tid.replace("_", "")
            t = tickers.get(tid) or tickers.get(cid) or {}
            last_p = float(t.get("last") or 0.0)
            best_bid = float(t.get("buy") or last_p or 0.0)
            rule = pair_rules.get(cid) or pair_rules.get(tid) or pair_rules.get(pair) or {}
            prec = float(rule.get("price_precision") or 1.0)

            if status == "BUY_PENDING":
                buy_oid = pos.get("buy_order_id")
                filled = False
                if not is_paper and buy_oid:
                    try:
                        st = await self.client.get_order_status(pair, str(buy_oid))
                        ostatus = str(st.get("status") or "").upper()
                        if ostatus in ("FILLED", "CLOSED"):
                            filled = True
                    except Exception:
                        pass
                else:
                    if 0 < last_p <= float(pos["entry_price"]):
                        filled = True

                if filled:
                    reconciled_fills += 1
                    if not is_shadow:
                        trade_happened = True
                    qty = float(pos["qty"])
                    entry_p = float(pos["entry_price"])
                    notional = round(qty * entry_p, 2)
                    buy_fee = round(notional * f_b, 2)
                    total_cost = round(notional + buy_fee, 2)
                    tp_price = float(pos["tp_price"])

                    if not is_shadow and self.portfolio is not None:
                        self.portfolio.record_trade(
                            pair=pair.lower(),
                            side="BUY",
                            price=entry_p,
                            amount=qty,
                            fee=buy_fee,
                            fee_asset="IDR",
                            is_paper=is_paper,
                            order_type="LIMIT",
                        )

                    tp_oid = f"PAPER-TP-{pid}" if is_paper else None
                    if not is_paper:
                        try:
                            res = await self.client.place_sell_order(pair, tp_price, qty, order_type="LIMIT")
                            tp_oid = str(res.get("orderId") or res.get("order_id") or "") or None
                        except Exception:
                            tp_oid = None

                    with self.db.get_connection() as conn:
                        conn.execute(
                            """
                            UPDATE satellite_positions
                            SET status = 'TP_PENDING', tp_order_id = ?, notional_idr = ?, buy_fee_idr = ?,
                                total_cost_idr = ?, filled_at = ?, updated_at = CURRENT_TIMESTAMP
                            WHERE id = ?
                            """,
                            (tp_oid, notional, buy_fee, total_cost, now_iso, pid),
                        )
                        conn.commit()
                    continue

                # Check 6h TTL expiry
                exp_raw = pos.get("buy_expires_at")
                if exp_raw:
                    try:
                        exp_dt = datetime.fromisoformat(str(exp_raw).replace("Z", "+00:00"))
                        if exp_dt.tzinfo is None:
                            exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                    except Exception:
                        exp_dt = now_dt + timedelta(hours=1)
                    if now_dt >= exp_dt:
                        if not is_paper and buy_oid:
                            try:
                                st = await self.client.get_order_status(pair, str(buy_oid))
                                if str(st.get("status") or "").upper() in ("FILLED", "CLOSED"):
                                    continue
                                await self.client.cancel_order(pair, str(buy_oid))
                            except Exception:
                                pass
                        if not is_shadow:
                            self.add_dry_powder(float(pos["total_cost_idr"]))
                        with self.db.get_connection() as conn:
                            conn.execute(
                                "UPDATE satellite_positions SET status = 'CANCELLED_EXPIRED', closed_at = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                                (now_iso, pid),
                            )
                            conn.commit()
                        expired_buys += 1
                continue

            if status == "TP_PENDING":
                tp_oid = pos.get("tp_order_id")
                if not is_paper and not tp_oid:
                    try:
                        res = await self.client.place_sell_order(pair, float(pos["tp_price"]), float(pos["qty"]), order_type="LIMIT")
                        tp_oid = str(res.get("orderId") or res.get("order_id") or "") or None
                        if tp_oid:
                            with self.db.get_connection() as conn:
                                conn.execute("UPDATE satellite_positions SET tp_order_id = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?", (tp_oid, pid))
                                conn.commit()
                    except Exception:
                        pass

                tp_filled = False
                exit_p = float(pos["tp_price"])
                if not is_paper and tp_oid:
                    try:
                        st = await self.client.get_order_status(pair, str(tp_oid))
                        if str(st.get("status") or "").upper() in ("FILLED", "CLOSED"):
                            tp_filled = True
                            if float(st.get("price") or 0.0) > 0:
                                exit_p = float(st["price"])
                    except Exception:
                        pass
                else:
                    if last_p >= float(pos["tp_price"]):
                        tp_filled = True

                if tp_filled:
                    closed_positions += 1
                    if not is_shadow:
                        trade_happened = True
                    qty = float(pos["qty"])
                    total_cost = float(pos["total_cost_idr"])
                    gross = round(qty * exit_p, 2)
                    sell_fee = round(gross * f_s, 2)
                    net_proceeds = round(gross - sell_fee, 2)
                    net_profit = round(net_proceeds - total_cost, 2)
                    net_roi_pct = round((net_profit / total_cost) * 100.0, 2) if total_cost > 0 else 0.0

                    core_split = 0.0
                    sat_split = 0.0
                    if not is_shadow:
                        if self.portfolio is not None:
                            self.portfolio.record_trade(
                                pair=pair.lower(),
                                side="SELL",
                                price=exit_p,
                                amount=qty,
                                fee=sell_fee,
                                fee_asset="IDR",
                                is_paper=is_paper,
                                order_type="LIMIT",
                            )
                        if net_profit > 0:
                            split_ratio = float(getattr(settings, "SATELLITE_CORE_PROFIT_SPLIT", 0.50))
                            core_split = round(net_profit * split_ratio, 2)
                            sat_split = round(net_profit - core_split, 2)
                            self.add_dry_powder(total_cost + sat_split)
                            self._set_core_reinvest_pending_idr(self.get_core_reinvest_pending_idr() + core_split)
                            prev_realized = self._get_float_state("sat_total_realized_profit_idr", 0.0)
                            self._set_float_state("sat_total_realized_profit_idr", prev_realized + net_profit)
                        else:
                            self.add_dry_powder(net_proceeds)
                            prev_realized = self._get_float_state("sat_total_realized_profit_idr", 0.0)
                            self._set_float_state("sat_total_realized_profit_idr", prev_realized + net_profit)
                    else:
                        # Update shadow trial counters in strategy_sandbox
                        sname = str(pos.get("strategy_name") or "")
                        with self.db.get_connection() as conn:
                            sb = conn.execute("SELECT shadow_trades, shadow_wins, shadow_net_profit_idr FROM strategy_sandbox WHERE strategy_id = ?", (sname,)).fetchone()
                            if sb:
                                st_n = int(sb["shadow_trades"] or 0) + 1
                                sw_n = int(sb["shadow_wins"] or 0) + (1 if net_profit > 0 else 0)
                                sp_n = round(float(sb["shadow_net_profit_idr"] or 0.0) + net_profit, 2)
                                sroi = round((sp_n / max(1.0, total_cost * st_n)) * 100.0, 2)
                                conn.execute(
                                    "UPDATE strategy_sandbox SET shadow_trades = ?, shadow_wins = ?, shadow_net_profit_idr = ?, shadow_net_roi_pct = ?, updated_at = CURRENT_TIMESTAMP WHERE strategy_id = ?",
                                    (st_n, sw_n, sp_n, sroi, sname),
                                )
                                conn.commit()
                        if self.strategy_router:
                            self.strategy_router.evaluate_shadow_graduation(sname)

                    if self.market_kb and not is_shadow:
                        self.market_kb.record_trade_outcome(pair, net_profit, net_roi_pct)

                    close_status = "CLOSED_BE" if int(pos.get("be_ratcheted") or 0) == 1 else "CLOSED_TP"
                    with self.db.get_connection() as conn:
                        conn.execute(
                            """
                            UPDATE satellite_positions
                            SET status = ?, exit_price = ?, sell_fee_idr = ?, net_proceeds_idr = ?,
                                net_profit_idr = ?, core_split_idr = ?, sat_split_idr = ?,
                                closed_at = ?, updated_at = CURRENT_TIMESTAMP
                            WHERE id = ?
                            """,
                            (close_status, exit_p, sell_fee, net_proceeds, net_profit, core_split, sat_split, now_iso, pid),
                        )
                        conn.commit()
                    continue

                # Day-14 Fee-Positive Breakeven Ratchet
                if int(pos.get("be_ratcheted") or 0) == 0 and pos.get("filled_at"):
                    try:
                        f_dt = datetime.fromisoformat(str(pos["filled_at"]).replace("Z", "+00:00"))
                        if f_dt.tzinfo is None:
                            f_dt = f_dt.replace(tzinfo=timezone.utc)
                    except Exception:
                        f_dt = now_dt
                    be_days = int(pos.get("be_days") or getattr(settings, "SATELLITE_BE_DAYS", 14))
                    if (now_dt - f_dt).total_seconds() >= be_days * 86400:
                        be_price = float(pos["be_price"])
                        new_tp = be_price
                        if not is_paper and tp_oid:
                            try:
                                await self.client.cancel_order(pair, str(tp_oid))
                            except Exception:
                                pass
                            if best_bid >= be_price:
                                new_tp = max(be_price, IndodaxClient.snap_price(best_bid + prec, prec, round_down=False))
                            try:
                                res = await self.client.place_sell_order(pair, new_tp, float(pos["qty"]), order_type="LIMIT")
                                tp_oid = str(res.get("orderId") or res.get("order_id") or "") or tp_oid
                            except Exception:
                                pass
                        with self.db.get_connection() as conn:
                            conn.execute(
                                "UPDATE satellite_positions SET tp_price = ?, tp_order_id = ?, be_ratcheted = 1, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                                (new_tp, tp_oid, pid),
                            )
                            conn.commit()
                        be_ratchets += 1

        return {
            "reconciled_fills": reconciled_fills,
            "closed_positions": closed_positions,
            "expired_buys": expired_buys,
            "be_ratchets": be_ratchets,
            "trade_happened": trade_happened,
        }

    # ------------------------------------------------------------------
    # Step 2: Sweep 50% Profit -> Core BTC/ETH
    # ------------------------------------------------------------------
    async def sweep_core_profits(
        self,
        core_deploy_callback: Optional[Callable[[float], Awaitable[Dict[str, Any]]]] = None,
    ) -> float:
        pending = self.get_core_reinvest_pending_idr()
        min_topup = float(getattr(settings, "MIN_TOPUP_IDR", 25000.0))
        if pending < min_topup or core_deploy_callback is None:
            return 0.0
        if self.paper_mode and self.portfolio is not None:
            self.portfolio.deposit_cash(pending, record_event=False)
        res = await core_deploy_callback(pending)
        if isinstance(res, dict) and res.get("success"):
            self._set_core_reinvest_pending_idr(0.0)
            prev_swept = self._get_float_state("sat_total_core_swept_idr", 0.0)
            self._set_float_state("sat_total_core_swept_idr", prev_swept + pending)
            return pending
        return 0.0

    # ------------------------------------------------------------------
    # Step 3: Entry Execution (5 Strategies + Zura Sandbox Shadow)
    # ------------------------------------------------------------------
    async def run_cycle(
        self,
        total_equity_idr: float,
        fng_score: int = 50,
        core_deploy_callback: Optional[Callable[[float], Awaitable[Dict[str, Any]]]] = None,
        btc_24h_pct: float = 0.0,
        breadth_up_pct: float = 50.0,
        news_sentiment: str = "NEUTRAL",
    ) -> Dict[str, Any]:
        if not self.is_enabled():
            return {"status": "DISABLED"}

        summaries = await self.client.get_summaries()
        pair_rules = await self.client.get_pair_rules()

        rec = await self.reconcile_positions(summaries=summaries, pair_rules=pair_rules)
        swept = await self.sweep_core_profits(core_deploy_callback)

        if self.strategy_router:
            self.strategy_router.sync_proposals_from_gate()
            self._run_shadow_entries(fng_score, btc_24h_pct, breadth_up_pct, news_sentiment)

        _, slot_budget = self.compute_slot_budget(total_equity_idr)
        entries_placed = 0
        if slot_budget > 0:
            with self.db.get_connection() as conn:
                open_rows = conn.execute(
                    "SELECT pair, strategy_name, entry_price FROM satellite_positions WHERE is_shadow = 0 AND status IN ('BUY_PENDING', 'TP_PENDING')"
                ).fetchall()
            open_pairs = {str(r["pair"]).upper() for r in open_rows}
            open_rung1 = {
                str(r["pair"]).upper(): float(r["entry_price"])
                for r in open_rows
                if str(r["strategy_name"]) == "RANGE_GRID_HARVESTER"
            }

            cand = None
            if self.strategy_router:
                cand = self.strategy_router.pick_best_entry(
                    fng_score=fng_score,
                    btc_24h_pct=btc_24h_pct,
                    breadth_up_pct=breadth_up_pct,
                    news_sentiment=news_sentiment,
                    open_pairs=open_pairs,
                    open_rung1_prices=open_rung1,
                )
            else:
                cand = self.score_candidates(summaries, pair_rules, fng_score, open_pairs=open_pairs)

            if cand:
                zura = consult_zura_for_trade(
                    pair=cand["pair"],
                    action="BUY",
                    amount_idr=slot_budget,
                    price_idr=cand["limit_price"],
                    fear_greed_score=fng_score,
                )
                if zura.get("is_approved", False):
                    f_b = IDR_BUY_FEES.maker_pct / 100.0
                    notional = round(slot_budget / (1.0 + f_b), 2)
                    qty = IndodaxClient.snap_qty(notional / cand["limit_price"], cand.get("quantity_increment", 1e-8))
                    if qty > 0:
                        actual_notional = round(qty * cand["limit_price"], 2)
                        buy_fee = round(actual_notional * f_b, 2)
                        total_cost = round(actual_notional + buy_fee, 2)
                        buy_oid = f"PAPER-SAT-{int(datetime.now(timezone.utc).timestamp())}"
                        placed_ok = True
                        if not self.paper_mode:
                            try:
                                res = await self.client.place_buy_order(
                                    pair=cand["pair"],
                                    price=cand["limit_price"],
                                    amount_asset=qty,
                                    order_type="LIMIT",
                                )
                                buy_oid = str(res.get("orderId") or res.get("order_id") or buy_oid)
                            except Exception:
                                placed_ok = False
                        if placed_ok:
                            self.add_dry_powder(-total_cost)
                            ttl_h = int(cand.get("buy_ttl_hours") or getattr(settings, "SATELLITE_BUY_TTL_HOURS", 6))
                            exp_iso = (datetime.now(timezone.utc) + timedelta(hours=ttl_h)).isoformat()
                            with self.db.get_connection() as conn:
                                conn.execute(
                                    """
                                    INSERT INTO satellite_positions (
                                        pair, asset, status, is_paper, buy_order_id,
                                        entry_price, qty, notional_idr, buy_fee_idr, total_cost_idr,
                                        tp_price, be_price, buy_expires_at, strategy_name, is_shadow,
                                        regime_at_entry, range_pos_at_entry, be_days
                                    ) VALUES (?, ?, 'BUY_PENDING', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                                    """,
                                    (
                                        cand["pair"],
                                        cand["asset"],
                                        1 if self.paper_mode else 0,
                                        buy_oid,
                                        cand["limit_price"],
                                        qty,
                                        actual_notional,
                                        buy_fee,
                                        total_cost,
                                        cand["tp_price"],
                                        cand["be_price"],
                                        exp_iso,
                                        cand.get("strategy_name", "DIP_MEAN_REVERSION"),
                                        cand.get("regime", "NEUTRAL"),
                                        cand.get("rpos", 0.5),
                                        int(cand.get("be_days") or 14),
                                    ),
                                )
                                conn.commit()
                            entries_placed += 1

        return {
            "status": "OK",
            "reconcile": rec,
            "core_swept_idr": swept,
            "entries_placed": entries_placed,
            "dry_powder_idr": self.get_dry_powder_idr(),
        }

    def _run_shadow_entries(
        self,
        fng_score: int,
        btc_24h_pct: float = 0.0,
        breadth_up_pct: float = 50.0,
        news_sentiment: str = "NEUTRAL",
    ) -> int:
        """Simulates SHADOW_TRIAL sandbox proposals in real time without touching real IDR."""
        if not self.strategy_router:
            return 0
        with self.db.get_connection() as conn:
            trials = conn.execute(
                "SELECT strategy_id, spec_json FROM strategy_sandbox WHERE status = 'SHADOW_TRIAL'"
            ).fetchall()
            open_shadow = {
                str(r["strategy_name"])
                for r in conn.execute(
                    "SELECT strategy_name FROM satellite_positions WHERE is_shadow = 1 AND status IN ('BUY_PENDING', 'TP_PENDING')"
                ).fetchall()
            }
            coins = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM indodax_coin_knowledge WHERE liquidity_tier = 'TIER1_BLUECHIP' ORDER BY vol_24h_idr DESC"
                ).fetchall()
            ]
        placed = 0
        f_b = IDR_BUY_FEES.maker_pct / 100.0

        # Always run parallel shadow trials across all 4 built-in tactical strategies + sandbox trials
        trial_specs: List[tuple] = [
            (str(tr["strategy_id"]), json.loads(tr["spec_json"]))
            for tr in trials
            if tr["spec_json"]
        ]
        for builtin_id in ("DIP_MEAN_REVERSION", "MOMENTUM_PULLBACK", "RANGE_GRID_HARVESTER", "CAPITULATION_SNIPER"):
            if all(sid != builtin_id for sid, _ in trial_specs):
                trial_specs.append((builtin_id, None))

        for sid, spec in trial_specs:
            if sid in open_shadow:
                continue
            for coin in coins:
                cand = self.strategy_router._score_coin_for_strategy(
                    strategy_name=sid,
                    coin=coin,
                    fng_score=fng_score,
                    btc_24h_pct=btc_24h_pct,
                    open_pairs=set(),
                    open_rung1_prices={},
                    spec_override=spec,
                )
                if cand:
                    notional = 100_000.0
                    qty = IndodaxClient.snap_qty(notional / cand["limit_price"], cand.get("quantity_increment", 1e-8))
                    if qty <= 0:
                        continue
                    buy_fee = round(notional * f_b, 2)
                    exp_iso = (datetime.now(timezone.utc) + timedelta(hours=int(cand.get("buy_ttl_hours") or 6))).isoformat()
                    with self.db.get_connection() as conn:
                        conn.execute(
                            """
                            INSERT INTO satellite_positions (
                                pair, asset, status, is_paper, buy_order_id,
                                entry_price, qty, notional_idr, buy_fee_idr, total_cost_idr,
                                tp_price, be_price, buy_expires_at, strategy_name, is_shadow,
                                regime_at_entry, range_pos_at_entry, be_days
                            ) VALUES (?, ?, 'BUY_PENDING', 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                            """,
                            (
                                cand["pair"], cand["asset"], f"SHADOW-{sid}-{int(datetime.now(timezone.utc).timestamp())}",
                                cand["limit_price"], qty, notional, buy_fee, round(notional + buy_fee, 2),
                                cand["tp_price"], cand["be_price"], exp_iso, sid, "SHADOW", cand.get("rpos", 0.5), int(cand.get("be_days") or 14),
                            ),
                        )
                        conn.commit()
                    placed += 1
                    break
        return placed


SatelliteSwingHarvester = SatelliteSwingManager
