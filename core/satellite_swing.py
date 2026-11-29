"""Satellite Micro-Swing Harvester: Fee-Positive Backup Yield Strategy for KiBot V3.

Keeps 85% in Core BTC/ETH Adaptive DCA and uses a strict 15% Satellite sleeve
to harvest +4.5% gross (+4.05% net Maker-Maker) dips on liquid bluechip IDR pairs.
"""

from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from config.fees import IDR_BUY_FEES, IDR_SELL_FEES
from intelligence.zura_gatekeeper import consult_zura_for_trade, is_system_paused


class SatelliteSwingHarvester:
    def __init__(
        self,
        db: Any,
        indodax_client: Any,
        reporter: Any,
        event_detector: Any,
        settings_obj: Any,
        paper_mode: bool = True,
    ):
        self.db = db
        self.client = indodax_client
        self.reporter = reporter
        self.event_detector = event_detector
        self.settings = settings_obj
        self.paper_mode = paper_mode

    def is_enabled(self) -> bool:
        val = self.db.get_state("sat_enabled")
        if val is not None:
            return str(val).strip().lower() == "true"
        return bool(getattr(self.settings, "SATELLITE_ENABLED", True))

    def set_enabled(self, enabled: bool) -> None:
        self.db.set_state("sat_enabled", "true" if enabled else "false")

    def get_dry_powder_idr(self) -> float:
        return float(self.db.get_state("sat_dry_powder_idr", "0.0") or "0.0")

    def _set_dry_powder_idr(self, amount: float) -> None:
        self.db.set_state("sat_dry_powder_idr", f"{max(0.0, float(amount)):.2f}")

    def add_dry_powder(self, amount: float) -> float:
        new_val = self.get_dry_powder_idr() + max(0.0, float(amount))
        self._set_dry_powder_idr(new_val)
        return new_val

    def get_core_reinvest_pending_idr(self) -> float:
        return float(self.db.get_state("sat_core_reinvest_pending_idr", "0.0") or "0.0")

    def _set_core_reinvest_pending_idr(self, amount: float) -> None:
        self.db.set_state("sat_core_reinvest_pending_idr", f"{max(0.0, float(amount)):.2f}")

    def get_reserved_idr(self) -> float:
        """IDR ring-fenced for Satellite (dry powder + pending Core profit sweep)."""
        return self.get_dry_powder_idr() + self.get_core_reinvest_pending_idr()

    def allocate_from_topup(self, total_topup_idr: float) -> Dict[str, float]:
        if not self.is_enabled() or total_topup_idr <= 0:
            return {"core_idr": total_topup_idr, "satellite_idr": 0.0}
        alloc_pct = float(getattr(self.settings, "SATELLITE_ALLOC_PCT", 0.15))
        sat_slice = round(total_topup_idr * alloc_pct, 2)
        core_slice = round(total_topup_idr - sat_slice, 2)
        self.add_dry_powder(sat_slice)
        return {"core_idr": core_slice, "satellite_idr": sat_slice}

    def get_active_positions(self) -> List[Dict[str, Any]]:
        with self.db.get_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM satellite_positions WHERE status IN ('BUY_PENDING', 'TP_PENDING') ORDER BY id ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def get_open_cost_idr(self) -> float:
        return sum(float(p.get("total_cost_idr") or 0.0) for p in self.get_active_positions())

    def compute_slot_budget(self, total_equity_idr: float) -> Tuple[int, float]:
        dry_powder = self.get_dry_powder_idr()
        min_trade = float(getattr(self.settings, "SATELLITE_MIN_TRADE_IDR", 30000.0))
        max_trade = float(getattr(self.settings, "SATELLITE_MAX_TRADE_IDR", 500000.0))
        if dry_powder < min_trade:
            return 0, 0.0
        total_sat_val = dry_powder + self.get_open_cost_idr()
        max_slots = 3 if total_sat_val >= 240_000.0 else (2 if total_sat_val >= 120_000.0 else 1)
        active_cnt = len(self.get_active_positions())
        free_slots = max(0, max_slots - active_cnt)
        if free_slots == 0:
            return 0, 0.0
        per_slot = min(dry_powder / free_slots, max_trade)
        if per_slot < min_trade:
            per_slot = min(dry_powder, max_trade)
            if per_slot < min_trade:
                return 0, 0.0
        return free_slots, round(per_slot, 0)

    def get_status_summary(self, total_equity_idr: float = 0.0) -> Dict[str, Any]:
        dry = self.get_dry_powder_idr()
        min_trade = float(getattr(self.settings, "SATELLITE_MIN_TRADE_IDR", 30000.0))
        active = self.get_active_positions()
        return {
            "enabled": self.is_enabled(),
            "mode": "ACTIVE" if (dry >= min_trade or active) else "DORMANT_ACCUMULATING",
            "dry_powder_idr": dry,
            "core_reinvest_pending_idr": self.get_core_reinvest_pending_idr(),
            "active_positions": active,
            "total_realized_profit_idr": float(self.db.get_state("sat_total_realized_profit_idr", "0.0") or "0.0"),
            "total_core_swept_idr": float(self.db.get_state("sat_total_core_swept_idr", "0.0") or "0.0"),
        }

    def score_candidates(
        self,
        summaries: Dict[str, Any],
        pair_rules: Dict[str, Any],
        fng_score: int,
    ) -> Optional[Dict[str, Any]]:
        if fng_score > 72 or fng_score < 12:
            return None
        tickers = summaries.get("tickers") or {}
        held_pairs = {p["pair"] for p in self.get_active_positions()}
        allowed = tuple(getattr(self.settings, "SATELLITE_ALLOWED_PAIRS", ("ETH_IDR", "SOL_IDR", "XRP_IDR", "BTC_IDR")))
        min_vol = float(getattr(self.settings, "SATELLITE_MIN_VOL_BILLIONS", 2.0))
        max_spread = float(getattr(self.settings, "SATELLITE_MAX_SPREAD_PCT", 0.30))
        dip_min = float(getattr(self.settings, "SATELLITE_DIP_MIN_PCT", 0.025)) * 100.0
        dip_max = float(getattr(self.settings, "SATELLITE_DIP_MAX_PCT", 0.065)) * 100.0
        max_rpos = float(getattr(self.settings, "SATELLITE_MAX_RANGE_POS", 0.30))

        best: Optional[Dict[str, Any]] = None
        for pair in allowed:
            if pair in held_pairs:
                continue
            pid = pair.lower()
            t = tickers.get(pid)
            if not isinstance(t, dict):
                continue
            last = float(t.get("last") or 0.0)
            high = float(t.get("high") or 0.0)
            low = float(t.get("low") or 0.0)
            buy_b = float(t.get("buy") or 0.0)
            sell_b = float(t.get("sell") or 0.0)
            vol_idr = float(t.get("vol_idr") or 0.0)
            if last <= 0 or high <= low or buy_b <= 0 or sell_b <= 0:
                continue
            if (vol_idr / 1e9) < min_vol:
                continue
            spread_pct = ((sell_b - buy_b) / buy_b) * 100.0
            if spread_pct > max_spread:
                continue
            range_pos = (last - low) / (high - low)
            pullback_pct = ((high - last) / high) * 100.0
            if range_pos > max_rpos or not (dip_min <= pullback_pct <= dip_max):
                continue
            prec = int((pair_rules.get(pid.replace("_", "")) or {}).get("price_precision") or 1)
            raw_bid = min(last * 0.997, sell_b - prec)
            limit_price = self.client.snap_price(raw_bid, prec, round_down=True)
            if limit_price <= 0:
                continue
            score = pullback_pct - spread_pct
            if best is None or score > best["score"]:
                best = {
                    "pair": pair,
                    "asset": pair.split("_")[0],
                    "limit_price": limit_price,
                    "precision": prec,
                    "pullback_pct": pullback_pct,
                    "spread_pct": spread_pct,
                    "score": score,
                }
        return best

    async def run_cycle(
        self,
        total_equity_idr: float,
        fng_score: int,
        core_deploy_callback: Optional[Callable[[float], Any]] = None,
    ) -> Dict[str, Any]:
        """Executes 1 Satellite Micro-Swing cycle (reconcile -> sweep -> entry)."""
        summary: Dict[str, Any] = {"actions": [], "swept_to_core": 0.0}
        if not self.is_enabled() or is_system_paused():
            return summary

        # 1. Sweep accumulated 50% Core profits once >= MIN_TOPUP_IDR
        pending_core = self.get_core_reinvest_pending_idr()
        min_core = float(getattr(self.settings, "MIN_TOPUP_IDR", 25000.0))
        if pending_core >= min_core and core_deploy_callback is not None:
            res = await core_deploy_callback(pending_core)
            if isinstance(res, dict) and res.get("success"):
                self._set_core_reinvest_pending_idr(0.0)
                prev_swept = float(self.db.get_state("sat_total_core_swept_idr", "0.0") or "0.0")
                self.db.set_state("sat_total_core_swept_idr", f"{prev_swept + pending_core:.2f}")
                summary["swept_to_core"] = pending_core
                summary["actions"].append(f"Swept Rp {pending_core:,.0f} Satellite profit -> Core BTC/ETH")

        # 2. Check free slots & dry powder
        free_slots, slot_budget = self.compute_slot_budget(total_equity_idr)
        if free_slots <= 0 or slot_budget < float(getattr(self.settings, "SATELLITE_MIN_TRADE_IDR", 30000.0)):
            return summary

        try:
            summaries = await self.client.get_summaries()
            pair_rules = await self.client.get_pair_rules()
        except Exception:
            return summary

        cand = self.score_candidates(summaries, pair_rules, fng_score)
        if not cand:
            return summary

        gate = consult_zura_for_trade(
            pair=cand["pair"], side="BUY", amount_idr=slot_budget, price_idr=cand["limit_price"]
        )
        if not gate.get("is_approved", False):
            return summary

        buy_fee_pct = IDR_BUY_FEES.maker_pct / 100.0
        notional = round(slot_budget / (1.0 + buy_fee_pct), 0)
        qty = round(notional / cand["limit_price"], 8)
        if qty <= 0:
            return summary

        order_id = f"PAPER-SAT-{int(datetime.now(timezone.utc).timestamp())}"
        if not self.paper_mode:
            if self.event_detector:
                self.event_detector.set_trade_happened(True)
            try:
                api_res = await self.client.place_buy_order(
                    cand["pair"], cand["limit_price"], qty, order_type="LIMIT"
                )
                order_id = str(api_res.get("orderId") or api_res.get("order_id") or order_id)
            except Exception as exc:
                summary["actions"].append(f"Satellite buy failed: {exc}")
                return summary
            finally:
                if self.event_detector:
                    self.event_detector.set_trade_happened(False)

        self._set_dry_powder_idr(self.get_dry_powder_idr() - slot_budget)
        tp_pct = float(getattr(self.settings, "SATELLITE_TP_PCT", 0.045))
        be_pct = float(getattr(self.settings, "SATELLITE_BE_PCT", 0.007))
        tp_price = self.client.snap_price(cand["limit_price"] * (1.0 + tp_pct), cand["precision"], round_down=False)
        be_price = self.client.snap_price(cand["limit_price"] * (1.0 + be_pct), cand["precision"], round_down=False)
        expires_at = (datetime.now(timezone.utc) + timedelta(hours=int(getattr(self.settings, "SATELLITE_BUY_TTL_HOURS", 6)))).isoformat()

        with self.db.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO satellite_positions
                (pair, asset, status, is_paper, buy_order_id, entry_price, qty, notional_idr, buy_fee_idr, total_cost_idr, tp_price, be_price, buy_expires_at)
                VALUES (?, ?, 'BUY_PENDING', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cand["pair"],
                    cand["asset"],
                    1 if self.paper_mode else 0,
                    order_id,
                    cand["limit_price"],
                    qty,
                    notional,
                    round(slot_budget - notional, 2),
                    slot_budget,
                    tp_price,
                    be_price,
                    expires_at,
                ),
            )
            conn.commit()
        summary["actions"].append(f"Placed Satellite LIMIT BUY {cand['pair']} @ Rp {cand['limit_price']:,.0f} (TP +4.5%)")
        return summary
