"""
Module: core.market_knowledge
Full-Indodax All-Coins Market Scanner & Knowledge Base.
Scans all ~434 IDR pairs, classifies liquidity tiers, filters stablecoins & maintenance,
tracks historical trade win-rates per coin, and computes strategy eligibility tags.
"""

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

STABLECOIN_ASSETS = {
    "USDT", "USDC", "IDRT", "DAI", "BUSD", "FDUSD",
    "TUSD", "USDE", "EURT", "XAUT",
}


class MarketKnowledgeBase:
    """Full-Indodax universe scanner & persistent coin knowledge base."""

    def __init__(self, db):
        self.db = db

    @staticmethod
    def _classify_tier(
        vol_idr: float,
        spread_pct: float,
        range_24h_pct: float,
        last_price: float,
        is_maintenance: bool,
        is_suspended: bool,
        is_stablecoin: bool,
    ) -> str:
        if (
            is_maintenance
            or is_suspended
            or is_stablecoin
            or last_price <= 0
            or vol_idr < 100_000_000.0
            or spread_pct > 1.50
        ):
            return "BLOCKED_ILLIQUID"
        if range_24h_pct > 35.0:
            return "TIER3_WATCHLIST"
        if vol_idr >= 2_000_000_000.0 and spread_pct <= 0.30:
            return "TIER1_BLUECHIP"
        if vol_idr >= 500_000_000.0 and spread_pct <= 0.60:
            return "TIER2_LIQUID_MIDCAP"
        return "TIER3_WATCHLIST"

    @staticmethod
    def _compute_eligibility_tags(
        tier: str,
        vol_idr: float,
        spread_pct: float,
        range_24h_pct: float,
        change_24h_pct: float,
        change_7d_pct: float,
        rpos: float,
        pullback_pct: float,
    ) -> List[str]:
        tags: List[str] = []
        if tier != "BLOCKED_ILLIQUID":
            if (
                vol_idr >= 1_000_000_000.0
                and spread_pct <= 0.45
                and 3.5 <= change_24h_pct <= 28.0
                and 0.55 <= rpos <= 0.96
                and pullback_pct <= 12.0
            ):
                tags.append("EARLY_BREAKOUT_IGNITION")
        if tier not in ("TIER1_BLUECHIP", "TIER2_LIQUID_MIDCAP"):
            return tags

        if spread_pct <= 0.40 and range_24h_pct <= 35.0 and 2.5 <= pullback_pct <= 6.5 and rpos <= 0.30 and -8.0 <= change_24h_pct <= 1.0:
            tags.append("DIP_MEAN_REVERSION")

        if vol_idr >= 1_500_000_000.0 and spread_pct <= 0.30 and (change_24h_pct >= 1.0 or change_7d_pct >= 3.0) and 1.5 <= pullback_pct <= 3.5 and 0.40 <= rpos <= 0.85:
            tags.append("MOMENTUM_PULLBACK")

        if tier == "TIER1_BLUECHIP" and vol_idr >= 2_000_000_000.0 and spread_pct <= 0.20 and 2.0 <= range_24h_pct <= 10.0 and abs(change_24h_pct) <= 3.0 and rpos <= 0.65:
            tags.append("RANGE_GRID_HARVESTER")

        if tier == "TIER1_BLUECHIP" and vol_idr >= 2_000_000_000.0 and spread_pct <= 0.30 and rpos <= 0.22 and (6.0 <= pullback_pct <= 14.0 or change_24h_pct <= -4.5):
            tags.append("CAPITULATION_SNIPER")

        return tags

    async def refresh_full_universe(
        self,
        indodax_client,
        gate_intel: Optional[Dict[str, Any]] = None,
        output_path: Optional[Path] = None,
    ) -> Dict[str, Any]:
        """Scans all Indodax IDR pairs, persists to indodax_coin_knowledge, and writes summary JSON."""
        pair_rules = await indodax_client.get_pair_rules()
        summaries = await indodax_client.get_summaries()
        tickers = summaries.get("tickers", {}) if isinstance(summaries, dict) else {}
        prices_24h = summaries.get("prices_24h", {}) if isinstance(summaries, dict) else {}
        prices_7d = summaries.get("prices_7d", {}) if isinstance(summaries, dict) else {}

        # Deduplicate rules by ticker_id (only IDR quote pairs)
        idr_rules: Dict[str, Dict[str, Any]] = {}
        for _, r in (pair_rules or {}).items():
            if not isinstance(r, dict):
                continue
            if str(r.get("base_currency") or "").lower() != "idr":
                continue
            tid = str(r.get("ticker_id") or "").lower()
            if tid:
                idr_rules[tid] = r

        news_mentions_map: Dict[str, int] = {}
        news_sentiment_score = 0.0
        if isinstance(gate_intel, dict):
            tc = gate_intel.get("trader_calls_sentiment") or {}
            sent_str = str(tc.get("sentiment") or "NEUTRAL").upper()
            news_sentiment_score = 1.0 if sent_str == "BULLISH" else (-1.0 if sent_str == "BEARISH" else 0.0)
            for hp in gate_intel.get("called_indodax_coins") or gate_intel.get("hot_pairs") or []:
                sym = str(hp.get("symbol") or "").upper()
                if sym:
                    news_mentions_map[sym] = int(hp.get("mentions", 0) or 0)

        # Load existing historical stats to preserve them
        existing_hist: Dict[str, Dict[str, Any]] = {}
        with self.db.get_connection() as conn:
            for row in conn.execute(
                "SELECT pair, historical_wins, historical_losses, historical_win_rate, avg_net_roi_pct, consecutive_losses FROM indodax_coin_knowledge"
            ).fetchall():
                existing_hist[row["pair"]] = dict(row)

        tier_counts = {
            "TIER1_BLUECHIP": 0,
            "TIER2_LIQUID_MIDCAP": 0,
            "TIER3_WATCHLIST": 0,
            "BLOCKED_ILLIQUID": 0,
        }
        rows_to_upsert = []
        btc_24h_pct = 0.0
        up_count = 0
        active_count = 0

        for tid, rule in idr_rules.items():
            t = tickers.get(tid) or tickers.get(rule.get("compact_id", "")) or {}
            last_p = float(t.get("last") or 0.0)
            buy_p = float(t.get("buy") or 0.0)
            sell_p = float(t.get("sell") or 0.0)
            high_p = float(t.get("high") or last_p or 0.0)
            low_p = float(t.get("low") or last_p or 0.0)
            vol_idr = float(t.get("vol_idr") or 0.0)

            p24 = float(prices_24h.get(rule.get("compact_id", ""), 0.0) or prices_24h.get(tid, 0.0) or 0.0)
            p7d = float(prices_7d.get(rule.get("compact_id", ""), 0.0) or prices_7d.get(tid, 0.0) or 0.0)

            spread_pct = ((sell_p - buy_p) / buy_p * 100.0) if (buy_p > 0 and sell_p >= buy_p) else 999.0
            range_24h_pct = ((high_p - low_p) / low_p * 100.0) if low_p > 0 else 0.0
            rpos = ((last_p - low_p) / (high_p - low_p)) if high_p > low_p else 0.5
            pullback_pct = ((high_p - last_p) / high_p * 100.0) if high_p > 0 else 0.0
            chg_24h = ((last_p - p24) / p24 * 100.0) if (p24 > 0 and last_p > 0) else 0.0
            chg_7d = ((last_p - p7d) / p7d * 100.0) if (p7d > 0 and last_p > 0) else 0.0

            base_asset = str(rule.get("traded_currency_unit") or "").upper()
            pair_upper = str(rule.get("pair_upper") or f"{base_asset}_IDR")
            is_stable = 1 if base_asset in STABLECOIN_ASSETS else 0
            is_maint = 1 if (rule.get("is_maintenance") or rule.get("is_market_suspended")) else 0

            if base_asset == "BTC":
                btc_24h_pct = round(chg_24h, 2)
            if last_p > 0 and not is_maint and not is_stable:
                active_count += 1
                if chg_24h > 0:
                    up_count += 1

            tier = self._classify_tier(
                vol_idr=vol_idr,
                spread_pct=spread_pct,
                range_24h_pct=range_24h_pct,
                last_price=last_p,
                is_maintenance=bool(rule.get("is_maintenance")),
                is_suspended=bool(rule.get("is_market_suspended")),
                is_stablecoin=bool(is_stable),
            )
            tier_counts[tier] = tier_counts.get(tier, 0) + 1

            tags = self._compute_eligibility_tags(
                tier=tier,
                vol_idr=vol_idr,
                spread_pct=spread_pct,
                range_24h_pct=range_24h_pct,
                change_24h_pct=chg_24h,
                change_7d_pct=chg_7d,
                rpos=rpos,
                pullback_pct=pullback_pct,
            )

            hist = existing_hist.get(pair_upper, {})
            rows_to_upsert.append((
                pair_upper,
                tid,
                str(rule.get("compact_id") or tid.replace("_", "")),
                base_asset,
                float(rule.get("price_precision") or 1.0),
                float(rule.get("quantity_increment") or 1e-8),
                float(rule.get("trade_min_base_currency") or 10000.0),
                float(rule.get("trade_min_traded_currency") or 0.0),
                last_p,
                buy_p,
                sell_p,
                high_p,
                low_p,
                vol_idr,
                round(spread_pct, 4),
                round(range_24h_pct, 2),
                round(chg_24h, 2),
                round(chg_7d, 2),
                round(rpos, 4),
                round(pullback_pct, 2),
                tier,
                is_stable,
                is_maint,
                int(hist.get("historical_wins", 0)),
                int(hist.get("historical_losses", 0)),
                float(hist.get("historical_win_rate", 0.5)),
                float(hist.get("avg_net_roi_pct", 0.0)),
                int(hist.get("consecutive_losses", 0)),
                int(news_mentions_map.get(base_asset, 0)),
                float(news_sentiment_score),
                json.dumps(tags),
            ))

        with self.db.get_connection() as conn:
            conn.executemany(
                """
                INSERT INTO indodax_coin_knowledge (
                    pair, ticker_id, compact_id, base_asset,
                    price_precision, quantity_increment, trade_min_base_currency, trade_min_traded_currency,
                    last_price_idr, best_bid_idr, best_ask_idr, high_24h_idr, low_24h_idr,
                    vol_24h_idr, spread_pct, range_24h_pct, change_24h_pct, change_7d_pct,
                    range_position, pullback_from_high_pct, liquidity_tier, is_stablecoin, is_maintenance,
                    historical_wins, historical_losses, historical_win_rate, avg_net_roi_pct, consecutive_losses,
                    news_mentions, news_sentiment_score, eligibility_tags_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(pair) DO UPDATE SET
                    ticker_id = excluded.ticker_id,
                    compact_id = excluded.compact_id,
                    base_asset = excluded.base_asset,
                    price_precision = excluded.price_precision,
                    quantity_increment = excluded.quantity_increment,
                    trade_min_base_currency = excluded.trade_min_base_currency,
                    trade_min_traded_currency = excluded.trade_min_traded_currency,
                    last_price_idr = excluded.last_price_idr,
                    best_bid_idr = excluded.best_bid_idr,
                    best_ask_idr = excluded.best_ask_idr,
                    high_24h_idr = excluded.high_24h_idr,
                    low_24h_idr = excluded.low_24h_idr,
                    vol_24h_idr = excluded.vol_24h_idr,
                    spread_pct = excluded.spread_pct,
                    range_24h_pct = excluded.range_24h_pct,
                    change_24h_pct = excluded.change_24h_pct,
                    change_7d_pct = excluded.change_7d_pct,
                    range_position = excluded.range_position,
                    pullback_from_high_pct = excluded.pullback_from_high_pct,
                    liquidity_tier = excluded.liquidity_tier,
                    is_stablecoin = excluded.is_stablecoin,
                    is_maintenance = excluded.is_maintenance,
                    news_mentions = excluded.news_mentions,
                    news_sentiment_score = excluded.news_sentiment_score,
                    eligibility_tags_json = excluded.eligibility_tags_json,
                    updated_at = CURRENT_TIMESTAMP
                """,
                rows_to_upsert,
            )
            conn.commit()

        breadth_up_pct = round((up_count / active_count * 100.0), 2) if active_count > 0 else 50.0
        stats = {
            "coins_scanned_count": len(rows_to_upsert),
            "tier_counts": tier_counts,
            "qualified_coins_count": tier_counts["TIER1_BLUECHIP"] + tier_counts["TIER2_LIQUID_MIDCAP"],
            "btc_24h_pct": btc_24h_pct,
            "breadth_up_pct": breadth_up_pct,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        self.db.set_state("indodax_universe_stats", json.dumps(stats))
        try:
            import os
            import tempfile
            out_path = Path(output_path) if output_path is not None else Path("data/indodax_coin_knowledge.json")
            out_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_p = tempfile.mkstemp(dir=str(out_path.parent), prefix="mk_", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(stats, indent=2))
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_p, out_path)
        except Exception as exc:
            import logging
            logging.getLogger("MarketKnowledgeBase").warning(
                "component=market_knowledge action=write_summary error=%r next_auto_action=continue_with_db_state",
                exc,
            )
        return stats

    def record_trade_outcome(self, pair: str, net_profit_idr: float, net_roi_pct: float) -> None:
        with self.db.get_connection() as conn:
            row = conn.execute(
                "SELECT historical_wins, historical_losses, avg_net_roi_pct, consecutive_losses FROM indodax_coin_knowledge WHERE pair = ?",
                (pair.upper(),),
            ).fetchone()
            if not row:
                return
            wins = int(row["historical_wins"] or 0)
            losses = int(row["historical_losses"] or 0)
            prev_avg = float(row["avg_net_roi_pct"] or 0.0)
            consec = int(row["consecutive_losses"] or 0)
            total_prev = wins + losses
            if net_profit_idr > 0:
                wins += 1
                consec = 0
            else:
                losses += 1
                consec += 1
            total_new = wins + losses
            win_rate = round(wins / total_new, 4) if total_new > 0 else 0.5
            new_avg = round(((prev_avg * total_prev) + net_roi_pct) / total_new, 4) if total_new > 0 else net_roi_pct
            conn.execute(
                """
                UPDATE indodax_coin_knowledge
                SET historical_wins = ?, historical_losses = ?, historical_win_rate = ?,
                    avg_net_roi_pct = ?, consecutive_losses = ?, updated_at = CURRENT_TIMESTAMP
                WHERE pair = ?
                """,
                (wins, losses, win_rate, new_avg, consec, pair.upper()),
            )
            conn.commit()

    def get_qualified_coins(self, strategy_name: str, limit: int = 20) -> List[Dict[str, Any]]:
        with self.db.get_connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM indodax_coin_knowledge
                WHERE is_maintenance = 0 AND is_stablecoin = 0 AND consecutive_losses < 3
                  AND liquidity_tier IN ('TIER1_BLUECHIP', 'TIER2_LIQUID_MIDCAP')
                ORDER BY vol_24h_idr DESC
                """,
            ).fetchall()
        matched: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            try:
                tags = json.loads(d.get("eligibility_tags_json") or "[]")
            except Exception:
                tags = []
            if strategy_name in tags:
                matched.append(d)
                if len(matched) >= limit:
                    break
        return matched

    def get_universe_stats(self) -> Dict[str, Any]:
        raw = self.db.get_state("indodax_universe_stats")
        if raw:
            try:
                return json.loads(raw)
            except Exception:
                pass
        with self.db.get_connection() as conn:
            total = conn.execute("SELECT COUNT(*) FROM indodax_coin_knowledge").fetchone()[0]
            q = conn.execute(
                "SELECT COUNT(*) FROM indodax_coin_knowledge WHERE liquidity_tier IN ('TIER1_BLUECHIP', 'TIER2_LIQUID_MIDCAP')"
            ).fetchone()[0]
        return {
            "coins_scanned_count": int(total or 0),
            "qualified_coins_count": int(q or 0),
            "tier_counts": {},
            "btc_24h_pct": 0.0,
            "breadth_up_pct": 50.0,
        }
