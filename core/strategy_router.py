"""
Module: core.strategy_router
5 Active Rotating Fee-Positive Strategies + Zura Experimental Strategy Sandbox.
"""

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from config.fees import IDR_BUY_FEES, IDR_SELL_FEES, ROUNDTRIP_MAKER_MAKER_PCT
from config.settings import settings
from core.allocator import get_regime_weights
from core.quant_learner import KiBotQuantLearner
from ingestion.indodax_client import IndodaxClient


BUILTIN_SATELLITE_STRATEGIES = (
    "RS_MOMENTUM_LEADER",
    "EARLY_BREAKOUT_IGNITION",
    "DIP_MEAN_REVERSION",
    "MOMENTUM_PULLBACK",
    "RANGE_GRID_HARVESTER",
    "CAPITULATION_SNIPER",
)


def compute_net_roi_pct(gross_tp_pct: float) -> float:
    f_b = IDR_BUY_FEES.maker_pct / 100.0
    f_s = IDR_SELL_FEES.maker_pct / 100.0
    return round((((1.0 + gross_tp_pct) * (1.0 - f_s) / (1.0 + f_b)) - 1.0) * 100.0, 2)


class StrategyRouter:
    """Routes regime -> 5 active strategies, ranks by KPI performance, and governs Zura Sandbox."""

    def __init__(self, db, market_kb, cfg=None):
        self.db = db
        self.market_kb = market_kb
        self.settings = cfg or settings

    def classify_regime(
        self,
        fng_score: int,
        btc_24h_pct: float = 0.0,
        breadth_up_pct: float = 50.0,
        news_sentiment: str = "NEUTRAL",
    ) -> str:
        # Canonical 4-Regime Classifier (identical to Personal AI/ops/indodax_intel.py)
        if btc_24h_pct <= -8.0 or (fng_score <= 25 and breadth_up_pct < 50.0 and btc_24h_pct <= 0.5):
            return "EXTREME_FEAR"
        if btc_24h_pct <= -4.0 or (fng_score <= 35 and breadth_up_pct < 35.0) or (breadth_up_pct < 25.0 and str(news_sentiment).upper() == "BEARISH"):
            return "BEARISH"
        if fng_score <= 82 and (
            (btc_24h_pct >= 2.0 and fng_score >= 30)
            or (breadth_up_pct >= 55.0 and fng_score >= 40 and str(news_sentiment).upper() != "BEARISH")
        ):
            return "BULLISH_MOMENTUM"
        return "NEUTRAL"

    def get_strategy_scores(self) -> Dict[str, Dict[str, Any]]:
        """Computes trailing KPI scores for all 5 built-in strategies + LIVE_ELIGIBLE sandbox strategies."""
        scores: Dict[str, Dict[str, Any]] = {
            "CORE_ADAPTIVE_DCA": {
                "trades": 0,
                "wins": 0,
                "win_rate_pct": None,
                "realized_net_profit_idr": 0.0,
                "avg_roi_pct": 0.0,
                "score": 60.0,
                "status": "ACTIVE",
            }
        }
        for sname in BUILTIN_SATELLITE_STRATEGIES:
            scores[sname] = {
                "trades": 0,
                "wins": 0,
                "win_rate_pct": None,
                "realized_net_profit_idr": 0.0,
                "avg_roi_pct": 0.0,
                "score": 50.0,
                "status": "STANDBY",
            }

        with self.db.get_connection() as conn:
            core_cnt = conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
            scores["CORE_ADAPTIVE_DCA"]["trades"] = int(core_cnt or 0)

            rows = conn.execute(
                """
                SELECT strategy_name, status, net_profit_idr, total_cost_idr, be_ratcheted
                FROM satellite_positions
                WHERE is_shadow = 0 AND status IN ('CLOSED_TP', 'CLOSED_BE', 'CLOSED_MFE', 'CLOSED_SL')
                """
            ).fetchall()

            grouped: Dict[str, List[Dict[str, Any]]] = {}
            for r in rows:
                sname = str(r["strategy_name"] or "DIP_MEAN_REVERSION")
                grouped.setdefault(sname, []).append(dict(r))

            for sname, items in grouped.items():
                trades = len(items)
                wins = sum(1 for x in items if float(x.get("net_profit_idr") or 0.0) > 0)
                be_exits = sum(1 for x in items if str(x.get("status")) == "CLOSED_BE" or int(x.get("be_ratcheted") or 0) == 1)
                net_profit = round(sum(float(x.get("net_profit_idr") or 0.0) for x in items), 2)
                rois = [
                    (float(x.get("net_profit_idr") or 0.0) / float(x.get("total_cost_idr") or 1.0) * 100.0)
                    for x in items
                    if float(x.get("total_cost_idr") or 0.0) > 0
                ]
                avg_roi = round(sum(rois) / len(rois), 2) if rois else 0.0
                wr = round((wins / trades) * 100.0, 2) if trades > 0 else 50.0
                be_rate = be_exits / trades if trades > 0 else 0.0
                sc = round(50.0 + (wr - 50.0) * 0.4 + avg_roi * 3.0 - be_rate * 15.0, 2)
                scores[sname] = {
                    "trades": trades,
                    "wins": wins,
                    "win_rate_pct": wr,
                    "realized_net_profit_idr": net_profit,
                    "avg_roi_pct": avg_roi,
                    "score": sc,
                    "status": "ACTIVE" if trades > 0 else "STANDBY",
                }

            # Include LIVE_ELIGIBLE sandbox strategies
            sb_rows = conn.execute(
                "SELECT strategy_id, live_trades, live_wins, live_net_profit_idr FROM strategy_sandbox WHERE status = 'LIVE_ELIGIBLE'"
            ).fetchall()
            for sr in sb_rows:
                sid = sr["strategy_id"]
                if sid in scores and scores[sid].get("trades", 0) > 0:
                    scores[sid]["status"] = "LIVE_ELIGIBLE"
                    continue
                lt = int(sr["live_trades"] or 0)
                lw = int(sr["live_wins"] or 0)
                wr = round((lw / lt) * 100.0, 2) if lt > 0 else None
                sc = round(50.0 + ((wr - 50.0) * 0.4 if wr is not None else 0.0), 2)
                scores[sid] = {
                    "trades": lt,
                    "wins": lw,
                    "win_rate_pct": wr,
                    "realized_net_profit_idr": float(sr["live_net_profit_idr"] or 0.0),
                    "avg_roi_pct": 0.0,
                    "score": sc,
                    "status": "LIVE_ELIGIBLE",
                }
        return scores

    def select_active_rotation(
        self,
        fng_score: int,
        btc_24h_pct: float = 0.0,
        breadth_up_pct: float = 50.0,
        news_sentiment: str = "NEUTRAL",
    ) -> Dict[str, Any]:
        regime = self.classify_regime(fng_score, btc_24h_pct, breadth_up_pct, news_sentiment)
        btc_w, eth_w = get_regime_weights(regime, fng_score)
        if regime == "EXTREME_FEAR":
            base_order = ["RS_MOMENTUM_LEADER", "CAPITULATION_SNIPER"]
        elif regime == "BEARISH":
            base_order = ["RS_MOMENTUM_LEADER", "DIP_MEAN_REVERSION"]
        elif regime == "BULLISH_MOMENTUM":
            base_order = ["RS_MOMENTUM_LEADER", "MOMENTUM_PULLBACK", "DIP_MEAN_REVERSION"]
        else:
            base_order = ["RS_MOMENTUM_LEADER", "RANGE_GRID_HARVESTER", "DIP_MEAN_REVERSION", "MOMENTUM_PULLBACK"]

        scores = self.get_strategy_scores()
        # Append matching LIVE_ELIGIBLE sandbox strategies
        with self.db.get_connection() as conn:
            sb_rows = conn.execute(
                "SELECT strategy_id, spec_json FROM strategy_sandbox WHERE status = 'LIVE_ELIGIBLE'"
            ).fetchall()
        for sr in sb_rows:
            try:
                spec = json.loads(sr["spec_json"])
                target_reg = str(spec.get("target_regime") or "ANY").upper()
                if target_reg in ("ANY", regime) and sr["strategy_id"] not in base_order:
                    base_order.append(sr["strategy_id"])
            except Exception:
                pass

        # Dynamic KPI demotion if primary strategy underperforms
        primary = base_order[0]
        p_stat = scores.get(primary, {})
        rotated = False
        if int(p_stat.get("trades") or 0) >= 3 and (
            float(p_stat.get("win_rate_pct") or 100.0) < 40.0
            or float(p_stat.get("realized_net_profit_idr") or 0.0) < 0.0
        ):
            ranked = sorted(base_order, key=lambda s: float(scores.get(s, {}).get("score", 50.0)), reverse=True)
            if ranked[0] != primary:
                base_order = ranked
                rotated = True
                prev_rot = int(self.db.get_state("strategy_rotations_count", "0") or 0)
                self.db.set_state("strategy_rotations_count", str(prev_rot + 1))

        aq_champ = {}
        try:
            from core.auto_quant_lab import load_auto_quant_champion
            aq_champ = load_auto_quant_champion(self.db)
        except Exception:
            aq_champ = {}
        return {
            "regime": regime,
            "core_target_weights": {"BTC": btc_w, "ETH": eth_w},
            "satellite_rotation": base_order,
            "active_strategy": base_order[0],
            "kpi_demoted_rotation": rotated,
            "strategy_scores": scores,
            "auto_quant_champion": aq_champ.get("champion", ""),
            "auto_quant_live_target": aq_champ.get("live_target", ""),
        }

    def _score_coin_for_strategy(
        self,
        strategy_name: str,
        coin: Dict[str, Any],
        fng_score: int,
        btc_24h_pct: float,
        open_pairs: set,
        open_rung1_prices: Dict[str, float],
        spec_override: Optional[Dict[str, Any]] = None,
        gate_data: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        pair = str(coin.get("pair") or "").upper()
        last_p = float(coin.get("last_price_idr") or 0.0)
        bid_p = float(coin.get("best_bid_idr") or 0.0)
        ask_p = float(coin.get("best_ask_idr") or 0.0)
        vol_idr = float(coin.get("vol_24h_idr") or 0.0)
        spread = float(coin.get("spread_pct") or 999.0)
        range_24h = float(coin.get("range_24h_pct") or 0.0)
        chg24 = float(coin.get("change_24h_pct") or 0.0)
        chg7d = float(coin.get("change_7d_pct") or 0.0)
        rpos = float(coin.get("range_position") or 0.5)
        pullback = float(coin.get("pullback_from_high_pct") or 0.0)
        tier = str(coin.get("liquidity_tier") or "BLOCKED_ILLIQUID")
        prec = float(coin.get("price_precision") or 1.0)

        allow_grid_rung2 = (strategy_name == "RANGE_GRID_HARVESTER" and pair in open_rung1_prices)
        if last_p <= 0 or (pair in open_pairs and not allow_grid_rung2) or int(coin.get("is_maintenance") or 0) == 1 or int(coin.get("is_stablecoin") or 0) == 1:
            return None
        if int(coin.get("consecutive_losses") or 0) >= 3:
            return None

        if gate_data is None:
            gate_data = self._read_gate_safe()
        if str(gate_data.get("drawdown_shield_mode") or "") == "CRITICAL_DEFENSE":
            return None

        core_defensive_mult = 1.0
        try:
            from core.auto_quant_lab import load_auto_quant_champion
            aq_d = load_auto_quant_champion(self.db)
            if aq_d.get("live_target") == "IDR_CASH":
                core_defensive_mult = 0.75
        except Exception:
            pass

        learning = KiBotQuantLearner.load_cached(self.db)
        cr = learning.get("crypto_regime") or {}
        if str(cr.get("zone") or "") == "RISK_OFF" and float(cr.get("score") or 50.0) < 20.0:
            if pair != "PAXG_IDR" and strategy_name != "CAPITULATION_SNIPER":
                return None

        # Liquidity deterioration guard (exit-strategies skill)
        min_liq_vol = 500_000_000.0 if pair == "PAXG_IDR" else 1_000_000_000.0
        if vol_idr < min_liq_vol or spread > 0.60:
            return None

        sym = str(coin.get("base_asset") or pair.split("_")[0]).upper()
        if sym not in ("BTC", "PAXG") and gate_data.get("allow_altcoins") is False:
            return None
        blacklist = {str(x).upper() for x in (gate_data.get("coin_blacklist") or [])}
        if sym in blacklist:
            return None

        limit_raw = 0.0
        tp_pct = 0.045
        be_pct = 0.007
        be_days = 14
        buy_ttl_hours = 6

        if strategy_name == "RS_MOMENTUM_LEADER":
            if tier == "BLOCKED_ILLIQUID" and pair != "PAXG_IDR":
                return None
            if tier == "TIER3_WATCHLIST":
                if vol_idr < 2_000_000_000.0 or spread > 0.35 or not (2.5 <= chg24 <= 25.0) or pullback > 12.0:
                    return None
            elif tier == "TIER2_LIQUID_MIDCAP":
                if vol_idr < 1_500_000_000.0 or spread > 0.35:
                    return None
            elif tier != "TIER1_BLUECHIP" and pair != "PAXG_IDR":
                return None
            min_vol = 500_000_000.0 if pair == "PAXG_IDR" else 1_500_000_000.0
            if vol_idr < min_vol or spread > 0.35:
                return None
            rel_strength = chg24 - btc_24h_pct
            if rel_strength < 1.5 or not (1.5 <= chg24 <= 25.0):
                return None
            limit_raw = bid_p if bid_p > 0 else last_p * 0.999
            tp_pct, be_pct, be_days, buy_ttl_hours = 0.075, 0.012, 10, 6
        elif strategy_name == "EARLY_BREAKOUT_IGNITION":
            if tier not in ("TIER1_BLUECHIP", "TIER2_LIQUID_MIDCAP", "TIER3_WATCHLIST"):
                return None
            if vol_idr < 1_000_000_000.0 or spread > 0.45:
                return None
            rel_strength = chg24 - btc_24h_pct
            if rel_strength < 2.5 or not (3.5 <= chg24 <= 28.0) or not (0.55 <= rpos <= 0.96) or pullback > 12.0:
                return None
            limit_raw = bid_p if bid_p > 0 else last_p * 0.9985
            tp_pct, be_pct, be_days, buy_ttl_hours = 0.18, 0.011, 5, 2
        elif strategy_name == "DIP_MEAN_REVERSION":
            allowed_tiers = ("TIER1_BLUECHIP",) if (fng_score <= 35 or btc_24h_pct <= -4.0) else ("TIER1_BLUECHIP", "TIER2_LIQUID_MIDCAP")
            if not (0 <= fng_score <= 72) or tier not in allowed_tiers:
                return None
            if spread > 0.40 or range_24h > 35.0 or not (2.5 <= pullback <= 6.5) or rpos > 0.30 or not (-8.0 <= chg24 <= 1.0):
                return None
            limit_raw = last_p * 0.997
            tp_pct = 0.045
        elif strategy_name == "MOMENTUM_PULLBACK":
            if not (40 <= fng_score <= 82) or tier not in ("TIER1_BLUECHIP", "TIER2_LIQUID_MIDCAP", "TIER3_WATCHLIST"):
                return None
            if tier == "TIER3_WATCHLIST" and (vol_idr < 2_000_000_000.0 or spread > 0.35 or not (1.5 <= pullback <= 8.0) or not (0.45 <= rpos <= 0.90)):
                return None
            if vol_idr < 1_500_000_000.0 or spread > 0.35 or not (chg24 >= 1.0 or chg7d >= 3.0) or not (1.5 <= pullback <= 8.0) or not (0.40 <= rpos <= 0.90):
                return None
            limit_raw = last_p * 0.9975
            tp_pct = 0.055
        elif strategy_name == "RANGE_GRID_HARVESTER":
            if not (35 <= fng_score <= 65) or abs(btc_24h_pct) >= 2.5 or tier != "TIER1_BLUECHIP":
                return None
            if vol_idr < 2_000_000_000.0 or spread > 0.25 or not (2.0 <= range_24h <= 10.0) or abs(chg24) > 3.0 or rpos > 0.65:
                return None
            if pair in open_rung1_prices:
                limit_raw = open_rung1_prices[pair] * 0.960
            else:
                limit_raw = last_p * 0.980
            tp_pct = 0.038
        elif strategy_name == "CAPITULATION_SNIPER":
            if not (fng_score <= 25 or btc_24h_pct <= -5.0) or tier != "TIER1_BLUECHIP":
                return None
            if vol_idr < 2_000_000_000.0 or spread > 0.30 or rpos > 0.22:
                return None
            if not ((6.0 <= pullback <= 14.0) or (fng_score <= 25 and chg24 <= -4.5)):
                return None
            limit_raw = min(last_p * 0.992, bid_p * 0.995 if bid_p > 0 else last_p * 0.992)
            tp_pct = 0.065
        elif spec_override is not None:
            if tier != "TIER1_BLUECHIP" or vol_idr < float(spec_override.get("min_vol_idr", 2e9)) or spread > float(spec_override.get("max_spread_pct", 0.30)):
                return None
            sname_u = strategy_name.upper()
            if any(k in sname_u for k in ("MOMENTUM", "BREAKOUT", "LEADER", "SURGE", "TREND")):
                if chg24 < 1.5 or rpos < 0.45:
                    return None
            else:
                if pullback < 2.0 or rpos > 0.40:
                    return None
            disc = float(spec_override.get("entry_discount_pct", 0.005))
            limit_raw = last_p * (1.0 - disc)
            tp_pct = float(spec_override.get("tp_pct", 0.045))
            be_pct = float(spec_override.get("be_pct", 0.007))
            be_days = int(spec_override.get("be_days", 14))
            buy_ttl_hours = int(spec_override.get("buy_ttl_hours", 6))
        else:
            return None

        # Anti-falling-knife guard for non-bluechip altcoins
        if tier != "TIER1_BLUECHIP":
            if vol_idr < 3_000_000_000.0:
                return None
            if chg24 < -5.0 or (rpos < 0.08 and chg24 <= 0.0):
                return None

        # Maker-safe cap strictly below best_ask
        if ask_p > 0 and limit_raw >= ask_p:
            limit_raw = max(prec, ask_p - prec)
        limit_price = IndodaxClient.snap_price(limit_raw, prec, round_down=True)
        if limit_price <= 0:
            return None

        # Fee-positive TP floor: >= max(2.5%, 3x maker RT fee + spread)
        min_tp_floor = max(0.025, 3.0 * (ROUNDTRIP_MAKER_MAKER_PCT / 100.0) + (max(0.0, spread) / 100.0))
        tp_pct = max(tp_pct, round(min_tp_floor, 4))

        tp_price = IndodaxClient.snap_price(limit_price * (1.0 + tp_pct), prec, round_down=False)
        be_price = IndodaxClient.snap_price(limit_price * (1.0 + be_pct), prec, round_down=False)
        hist_wr = float(coin.get("historical_win_rate") or 0.5)
        watchlist_boost = {str(x).upper() for x in (gate_data.get("coin_watchlist_boost") or [])}
        boost_bonus = 15.0 if sym in watchlist_boost else 0.0
        pair_bonus = float((learning.get("pair_adjustments") or {}).get(pair, 0.0))
        strat_bonus = float((learning.get("strategy_adjustments") or {}).get(strategy_name, 0.0))
        builtin_bonus = 5.0 if spec_override is None else 0.0
        bluechip_bonus = 12.0 if tier == "TIER1_BLUECHIP" else 0.0
        momentum_bonus = 8.0 if 0.5 <= chg24 <= 12.0 else 0.0
        capped_pullback = min(max(0.0, pullback), 4.0) * 1.0
        rank_score = (vol_idr / 1e9) * 0.4 + capped_pullback + hist_wr * 20.0 - spread * 10.0 + boost_bonus + pair_bonus + strat_bonus + builtin_bonus + bluechip_bonus + momentum_bonus
        return {
            "pair": pair,
            "asset": str(coin.get("base_asset") or pair.split("_")[0]),
            "strategy_name": strategy_name,
            "limit_price": limit_price,
            "tp_price": tp_price,
            "be_price": be_price,
            "tp_pct": tp_pct,
            "be_pct": be_pct,
            "be_days": be_days,
            "buy_ttl_hours": buy_ttl_hours,
            "core_defensive_mult": core_defensive_mult,
            "price_precision": prec,
            "quantity_increment": float(coin.get("quantity_increment") or 1e-8),
            "trade_min_base_currency": float(coin.get("trade_min_base_currency") or 10000.0),
            "trade_min_traded_currency": float(coin.get("trade_min_traded_currency") or 0.0),
            "max_capital_pct": float((spec_override or {}).get("max_capital_pct") or 0.15),
            "is_sandbox": spec_override is not None,
            "rpos": rpos,
            "score": round(rank_score, 3),
        }

    def pick_best_entry(
        self,
        fng_score: int,
        btc_24h_pct: float = 0.0,
        breadth_up_pct: float = 50.0,
        news_sentiment: str = "NEUTRAL",
        open_pairs: Optional[set] = None,
        open_rung1_prices: Optional[Dict[str, float]] = None,
    ) -> Optional[Dict[str, Any]]:
        rotation_info = self.select_active_rotation(fng_score, btc_24h_pct, breadth_up_pct, news_sentiment)
        open_p = open_pairs or set()
        rung1 = open_rung1_prices or {}

        with self.db.get_connection() as conn:
            all_coins = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM indodax_coin_knowledge WHERE liquidity_tier IN ('TIER1_BLUECHIP', 'TIER2_LIQUID_MIDCAP') ORDER BY vol_24h_idr DESC"
                ).fetchall()
            ]
            sb_map = {}
            for sr in conn.execute("SELECT strategy_id, spec_json FROM strategy_sandbox WHERE status = 'LIVE_ELIGIBLE'").fetchall():
                try:
                    sb_map[sr["strategy_id"]] = json.loads(sr["spec_json"])
                except Exception:
                    pass

        gate_data = self._read_gate_safe()
        for sname in rotation_info["satellite_rotation"]:
            cands = []
            spec_ov = sb_map.get(sname)
            for coin in all_coins:
                scored = self._score_coin_for_strategy(
                    strategy_name=sname,
                    coin=coin,
                    fng_score=fng_score,
                    btc_24h_pct=btc_24h_pct,
                    open_pairs=open_p,
                    open_rung1_prices=rung1,
                    spec_override=spec_ov,
                    gate_data=gate_data,
                )
                if scored:
                    scored["regime"] = rotation_info["regime"]
                    cands.append(scored)
            if cands:
                cands.sort(key=lambda x: x["score"], reverse=True)
                return cands[0]
        return None

    def pick_top_candidates(
        self,
        fng_score: int,
        btc_24h_pct: float = 0.0,
        breadth_up_pct: float = 50.0,
        news_sentiment: str = "NEUTRAL",
        open_pairs: Optional[set] = None,
        open_rung1_prices: Optional[Dict[str, float]] = None,
        limit: int = 8,
    ) -> List[Dict[str, Any]]:
        """Scans all liquid Indodax coins (>=Rp 500M vol, <=0.60% spread) and returns top deduplicated candidates."""
        rotation_info = self.select_active_rotation(fng_score, btc_24h_pct, breadth_up_pct, news_sentiment)
        open_p = open_pairs or set()
        rung1 = open_rung1_prices or {}

        with self.db.get_connection() as conn:
            all_coins = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT * FROM indodax_coin_knowledge
                    WHERE is_maintenance = 0 AND is_stablecoin = 0 AND consecutive_losses < 3
                      AND vol_24h_idr >= 500000000 AND spread_pct <= 0.60
                    ORDER BY vol_24h_idr DESC
                    """
                ).fetchall()
            ]
            sb_map = {}
            for sr in conn.execute("SELECT strategy_id, spec_json FROM strategy_sandbox WHERE status = 'LIVE_ELIGIBLE'").fetchall():
                try:
                    sb_map[sr["strategy_id"]] = json.loads(sr["spec_json"])
                except Exception:
                    pass

        gate_data = self._read_gate_safe()
        best_by_pair: Dict[str, Dict[str, Any]] = {}
        for sname in rotation_info["satellite_rotation"]:
            spec_ov = sb_map.get(sname)
            for coin in all_coins:
                scored = self._score_coin_for_strategy(
                    strategy_name=sname,
                    coin=coin,
                    fng_score=fng_score,
                    btc_24h_pct=btc_24h_pct,
                    open_pairs=open_p,
                    open_rung1_prices=rung1,
                    spec_override=spec_ov,
                    gate_data=gate_data,
                )
                if scored:
                    scored["regime"] = rotation_info["regime"]
                    p = scored["pair"]
                    if p not in best_by_pair or scored["score"] > best_by_pair[p]["score"]:
                        best_by_pair[p] = scored

        ranked = sorted(best_by_pair.values(), key=lambda x: x["score"], reverse=True)
        return ranked[:max(1, int(limit))]

    # ------------------------------------------------------------------
    # Zura Experimental Strategy Sandbox (Safety Gate + Shadow Trial)
    # ------------------------------------------------------------------

    def validate_and_register_proposal(self, proposal: Dict[str, Any]) -> Dict[str, Any]:
        sid = str(proposal.get("strategy_id") or "").strip()
        if not sid:
            return {"accepted": False, "status": "REJECTED_SAFETY", "reason": "missing_strategy_id"}

        with self.db.get_connection() as conn:
            existing = conn.execute("SELECT status FROM strategy_sandbox WHERE strategy_id = ?", (sid,)).fetchone()
            if existing and existing["status"] == "SHADOW_FAILED":
                return {"accepted": False, "status": "SHADOW_FAILED", "reason": "previously_failed_shadow_trial"}

        reasons: List[str] = []
        tp_pct = float(proposal.get("tp_pct") or 0.0)
        be_pct = float(proposal.get("be_pct") or 0.0)
        min_vol = float(proposal.get("min_vol_idr") or 0.0)
        max_spread = float(proposal.get("max_spread_pct") or 999.0)
        max_cap = float(proposal.get("max_capital_pct") or 0.0)
        order_type = str(proposal.get("order_type") or "").upper()
        disc = float(proposal.get("entry_discount_pct") or 0.0)
        ttl_h = int(proposal.get("buy_ttl_hours") or 0)
        be_days = int(proposal.get("be_days") or 0)
        tiers = [str(t).upper() for t in (proposal.get("allowed_tiers") or [])]

        if tp_pct < self.settings.SANDBOX_MIN_GROSS_TP_PCT:
            reasons.append(f"tp_pct_below_{self.settings.SANDBOX_MIN_GROSS_TP_PCT}")
        if be_pct < 0.007:
            reasons.append("be_pct_below_0.007")
        if min_vol < self.settings.SANDBOX_MIN_VOL_IDR:
            reasons.append("min_vol_idr_below_2B")
        if max_spread > self.settings.SANDBOX_MAX_SPREAD_PCT:
            reasons.append("max_spread_pct_above_0.30")
        if not (0.0 < max_cap <= self.settings.SANDBOX_MAX_CAPITAL_PCT):
            reasons.append("max_capital_pct_out_of_bounds")
        if order_type != "LIMIT":
            reasons.append("order_type_must_be_LIMIT")
        if not (0.001 <= disc <= 0.05):
            reasons.append("entry_discount_pct_out_of_bounds")
        if not (1 <= ttl_h <= 12):
            reasons.append("buy_ttl_hours_out_of_bounds")
        if not (7 <= be_days <= 21):
            reasons.append("be_days_out_of_bounds")
        if not tiers or any(t != "TIER1_BLUECHIP" for t in tiers):
            reasons.append("allowed_tiers_must_be_TIER1_BLUECHIP_only")

        status = "SHADOW_TRIAL" if not reasons else "REJECTED_SAFETY"
        reason_str = ";".join(reasons)
        with self.db.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO strategy_sandbox (strategy_id, spec_json, status, rejection_reason, updated_at)
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(strategy_id) DO UPDATE SET
                    spec_json = CASE
                        WHEN strategy_sandbox.status IN ('LIVE_ELIGIBLE', 'AWAITING_ZURA_APPROVAL')
                             AND excluded.status = 'REJECTED_SAFETY'
                        THEN strategy_sandbox.spec_json
                        ELSE excluded.spec_json
                    END,
                    status = CASE
                        WHEN strategy_sandbox.status IN ('LIVE_ELIGIBLE', 'AWAITING_ZURA_APPROVAL')
                        THEN strategy_sandbox.status
                        ELSE excluded.status
                    END,
                    rejection_reason = CASE
                        WHEN strategy_sandbox.status IN ('LIVE_ELIGIBLE', 'AWAITING_ZURA_APPROVAL')
                             AND excluded.status = 'REJECTED_SAFETY'
                        THEN strategy_sandbox.rejection_reason
                        ELSE excluded.rejection_reason
                    END,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (sid, json.dumps(proposal), status, reason_str),
            )
            conn.commit()
        return {"accepted": status == "SHADOW_TRIAL", "status": status, "reason": reason_str}

    def _read_gate_safe(self) -> Dict[str, Any]:
        from intelligence.zura_gatekeeper import read_zura_gate
        return read_zura_gate()

    def sync_proposals_from_gate(self) -> int:
        count = 0
        data = self._read_gate_safe()
        for prop in data.get("proposed_strategies") or []:
            if isinstance(prop, dict):
                self.validate_and_register_proposal(prop)
                count += 1
        with self.db.get_connection() as conn:
            awaiting = conn.execute(
                "SELECT strategy_id FROM strategy_sandbox WHERE status = 'AWAITING_ZURA_APPROVAL'"
            ).fetchall()
        for row in awaiting:
            self.evaluate_shadow_graduation(str(row["strategy_id"]))
        return count

    def evaluate_shadow_graduation(self, strategy_id: str) -> str:
        min_trades = int(self.settings.SANDBOX_SHADOW_MIN_TRADES)
        approved = {str(x).strip() for x in (self._read_gate_safe().get("approved_live_strategies") or [])}
        with self.db.get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM strategy_sandbox WHERE strategy_id = ?",
                (strategy_id,),
            ).fetchone()
            if not row:
                return "NOT_FOUND"
            st = str(row["status"])
            if st == "AWAITING_ZURA_APPROVAL":
                if strategy_id in approved:
                    conn.execute(
                        "UPDATE strategy_sandbox SET status = 'LIVE_ELIGIBLE', promoted_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP WHERE strategy_id = ?",
                        (strategy_id,),
                    )
                    conn.commit()
                    return "LIVE_ELIGIBLE"
                return "AWAITING_ZURA_APPROVAL"
            if st != "SHADOW_TRIAL":
                return st
            trades = int(row["shadow_trades"] or 0)
            wins = int(row["shadow_wins"] or 0)
            net_roi = float(row["shadow_net_roi_pct"] or 0.0)
            if trades < min_trades:
                return "SHADOW_TRIAL"
            stuck_bags = conn.execute(
                "SELECT COUNT(*) FROM satellite_positions WHERE is_shadow = 1 AND strategy_name = ? AND status = 'TP_PENDING'",
                (strategy_id,),
            ).fetchone()[0]
            if int(stuck_bags or 0) >= 2:
                return "SHADOW_TRIAL"
            wr = wins / trades if trades > 0 else 0.0
            if net_roi > 0.0 and wr >= 0.55:
                if strategy_id in approved:
                    new_status = "LIVE_ELIGIBLE"
                    conn.execute(
                        "UPDATE strategy_sandbox SET status = ?, promoted_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP WHERE strategy_id = ?",
                        (new_status, strategy_id),
                    )
                else:
                    new_status = "AWAITING_ZURA_APPROVAL"
                    conn.execute(
                        "UPDATE strategy_sandbox SET status = ?, updated_at = CURRENT_TIMESTAMP WHERE strategy_id = ?",
                        (new_status, strategy_id),
                    )
            else:
                new_status = "SHADOW_FAILED"
                conn.execute(
                    "UPDATE strategy_sandbox SET status = ?, rejection_reason = 'shadow_trial_unprofitable', updated_at = CURRENT_TIMESTAMP WHERE strategy_id = ?",
                    (new_status, strategy_id),
                )
            conn.commit()
            return new_status
