import json
import sqlite3
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import pandas as pd

IST = ZoneInfo("Asia/Kolkata")
DB_PATH = "btc_options_history.db"
REPORT_PATH = "optimizer_report.txt"
CONFIG_PATH = "bot_tuning_config.json"
MIN_TRADES_TO_PROMOTE = 20


def parse_expiry_date(symbol: str):
    parts = str(symbol).split("-")
    for p in reversed(parts):
        if len(p) == 6 and p.isdigit():
            try:
                return datetime.strptime(p, "%d%m%y").date()
            except ValueError:
                return None
    return None


def extract_strike(symbol: str):
    for p in str(symbol).split("-"):
        if p.isdigit() and len(p) >= 4:
            return float(p)
    return None


def classify_window(dt_str: str) -> str:
    dt = pd.to_datetime(dt_str, errors="coerce")
    if pd.isna(dt):
        return "UNKNOWN"
    hhmm = dt.hour * 100 + dt.minute
    if 600 <= hhmm < 1100:
        return "06_11_IST"
    if 1100 <= hhmm < 1500:
        return "11_15_IST"
    if 1500 <= hhmm < 1730:
        return "15_1730_PRE_EXP"
    if 1730 <= hhmm < 2100:
        return "1730_21_IST"
    return "21_06_OVERNIGHT"


def diagnose_mistake(row: pd.Series, today_d, tomorrow_d) -> str:
    pnl = float(row.get("total_pnl_usd") or 0.0)
    if pnl >= 0:
        return "NONE_WIN"

    reasons = []
    entry_px = float(row.get("entry_price") or 0.0)
    sl_px = float(row.get("sl_price") or 0.0)
    entry_oi = float(row.get("entry_oi") or 0.0)
    spot = float(row.get("entry_spot") or 0.0)
    strike = extract_strike(row.get("symbol", ""))
    exp_d = parse_expiry_date(row.get("symbol", ""))

    if entry_px > 0 and sl_px > 0 and (sl_px / entry_px) >= 2.8:
        reasons.append("WIDE_SL_MULT")
    if abs(pnl) >= 350.0:
        reasons.append("LARGE_LOSS_SPIKE")
    if entry_oi < 500:
        reasons.append("LOW_ENTRY_OI")
    if spot > 0 and strike is not None and (abs(strike - spot) / spot) <= 0.03:
        reasons.append("NEAR_SPOT_STRIKE")
    if exp_d is not None and exp_d not in {today_d, tomorrow_d}:
        reasons.append("BEYOND_TOMORROW_EXPIRY")

    if not reasons:
        return str(row.get("exit_reason") or "STANDARD_LOSS")
    return "+".join(reasons)


def max_drawdown_series(series: pd.Series) -> float:
    if series.empty:
        return 0.0
    cum = series.astype(float).cumsum()
    dd = cum - cum.cummax()
    return float(dd.min())


def rank_strategies(df: pd.DataFrame) -> list[dict]:
    ranked = []
    if df.empty:
        return ranked
    for name, grp in df.groupby("source"):
        ordered = grp.sort_values("id")
        cnt = len(ordered)
        wins = int((ordered["total_pnl_usd"] > 0).sum())
        losses = cnt - wins
        net = float(ordered["total_pnl_usd"].sum())
        gp = float(ordered.loc[ordered["total_pnl_usd"] > 0, "total_pnl_usd"].sum())
        gl = float(ordered.loc[ordered["total_pnl_usd"] < 0, "total_pnl_usd"].sum())
        pf = (gp / abs(gl)) if gl < 0 else (5.0 if gp > 0 else 0.0)
        mdd = max_drawdown_series(ordered["total_pnl_usd"])
        wr = (wins / cnt) * 100.0 if cnt else 0.0
        exp = net / cnt if cnt else 0.0

        # Composite score: rewards net profit, positive expectancy, profit factor, and sample depth; penalizes drawdown.
        sample_factor = min(cnt / MIN_TRADES_TO_PROMOTE, 1.0)
        score = (net * 0.6) + (exp * 8.0) + (min(pf, 5.0) * 25.0) - (abs(mdd) * 0.35)
        adj_score = score * (0.4 + 0.6 * sample_factor)

        ranked.append(
            {
                "strategy_or_variant": str(name),
                "trades": cnt,
                "w_l": f"{wins}/{losses}",
                "win_pct": round(wr, 1),
                "pf": "INF" if (gl == 0 and gp > 0) else f"{pf:.2f}",
                "max_dd": f"${mdd:+.2f}",
                "exp_usd": f"${exp:+.2f}",
                "net_pnl_usd": round(net, 2),
                "rank_score": round(adj_score, 2),
                "qualified": cnt >= MIN_TRADES_TO_PROMOTE,
            }
        )
    return sorted(ranked, key=lambda r: (r["qualified"], r["rank_score"], r["net_pnl_usd"]), reverse=True)


def score_groups(df: pd.DataFrame, group_col: str) -> list[dict]:
    results = []
    if df.empty:
        return results
    for key, grp in df.groupby(group_col):
        cnt = len(grp)
        wins = int((grp["total_pnl_usd"] > 0).sum())
        net = float(grp["total_pnl_usd"].sum())
        gp = float(grp.loc[grp["total_pnl_usd"] > 0, "total_pnl_usd"].sum())
        gl = float(grp.loc[grp["total_pnl_usd"] < 0, "total_pnl_usd"].sum())
        pf = f"{gp / abs(gl):.2f}" if gl < 0 else ("INF" if gp > 0 else "0.00")
        exp = net / cnt if cnt else 0.0
        wr = (wins / cnt) * 100.0 if cnt else 0.0
        results.append(
            {
                group_col: str(key),
                "trades": cnt,
                "win_pct": round(wr, 1),
                "pf": pf,
                "exp_usd": f"${exp:+.2f}",
                "net_pnl_usd": round(net, 2),
            }
        )
    return sorted(results, key=lambda r: (r["trades"] >= MIN_TRADES_TO_PROMOTE, r["net_pnl_usd"]), reverse=True)


def main():
    now_ist = datetime.now(IST)
    today_d = now_ist.date()
    tomorrow_d = today_d + timedelta(days=1)

    conn = sqlite3.connect(DB_PATH)
    try:
        main_closed = pd.read_sql_query("SELECT * FROM paper_trades WHERE status = 'CLOSED'", conn)
        lab_exists = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='lab_paper_trades'"
        ).fetchone()
        lab_closed = (
            pd.read_sql_query("SELECT * FROM lab_paper_trades WHERE status = 'CLOSED'", conn)
            if lab_exists
            else pd.DataFrame()
        )
    finally:
        conn.close()

    dfs = []
    if not main_closed.empty:
        m = main_closed.copy()
        m["source"] = "MAIN_" + m["strategy"].astype(str)
        dfs.append(m)
    if not lab_closed.empty:
        l = lab_closed.copy()
        l["source"] = "LAB_" + l["variant"].astype(str)
        dfs.append(l)

    combined = pd.concat(dfs, ignore_index=True) if dfs else pd.DataFrame()

    lines = [
        "=" * 116,
        f"STRATEGY RANKER & MISTAKE ANALYZER | {now_ist.strftime('%Y-%m-%d %H:%M:%S IST')}",
        f"Allowed Expiries: TODAY ({today_d}) & TOMORROW ({tomorrow_d}) | Daily Expiry Cutoff: 17:30 IST",
        "=" * 116,
    ]

    top_strategy = None
    best_window = None
    best_strike_band = None

    if combined.empty:
        lines.append("No closed trades yet across main or lab tables. Keep running to collect data.")
    else:
        combined["window"] = combined["entry_time_ist"].apply(classify_window)
        combined["strike"] = combined["symbol"].apply(extract_strike)
        combined["spot_dist_pct"] = (
            ((combined["strike"] - combined["entry_spot"]).abs() / combined["entry_spot"]) * 100.0
        ).round(1)
        combined["dist_band"] = pd.cut(
            combined["spot_dist_pct"],
            bins=[-1, 3, 8, 20, 999],
            labels=["0-3%_NEAR", "3-8%_MID_OTM", "8-20%_OTM", "20%+_FAR_OTM"],
        ).astype(str)
        combined["mistake_tag"] = combined.apply(lambda r: diagnose_mistake(r, today_d, tomorrow_d), axis=1)

        ranked = rank_strategies(combined)
        qualified_ranked = [r for r in ranked if r["qualified"] and r["net_pnl_usd"] > 0]
        if qualified_ranked:
            top_strategy = qualified_ranked[0]["strategy_or_variant"]
            lines.append(
                f"TOP QUALIFIED STRATEGY (#1): {top_strategy} | Net PnL: ${qualified_ranked[0]['net_pnl_usd']:+.2f} "
                f"| Win%: {qualified_ranked[0]['win_pct']}% | PF: {qualified_ranked[0]['pf']}"
            )
        else:
            lines.append(
                f"TOP STRATEGY SO FAR (PROVISIONAL - <{MIN_TRADES_TO_PROMOTE} trades): {ranked[0]['strategy_or_variant']} "
                f"| Net PnL: ${ranked[0]['net_pnl_usd']:+.2f} | Trades: {ranked[0]['trades']}"
            )

        lines.append("\n[STRATEGY & VARIANT RANKING]")
        lines.append(pd.DataFrame(ranked).to_string(index=False))

        mistakes_df = combined[combined["total_pnl_usd"] < 0]
        if not mistakes_df.empty:
            m_summary = []
            for tag, grp in mistakes_df.groupby("mistake_tag"):
                m_summary.append(
                    {
                        "mistake_tag": tag,
                        "loss_trades": len(grp),
                        "total_loss_usd": round(float(grp["total_pnl_usd"].sum()), 2),
                        "avg_loss_usd": round(float(grp["total_pnl_usd"].mean()), 2),
                    }
                )
            m_summary = sorted(m_summary, key=lambda x: x["total_loss_usd"])
            lines.append("\n[MISTAKE / LOSS DIAGNOSIS]")
            lines.append(pd.DataFrame(m_summary).to_string(index=False))

        win_scores = score_groups(combined, "window")
        dist_scores = score_groups(combined, "dist_band")
        lines.append("\n[BEST TIME INTERVALS]")
        lines.append(pd.DataFrame(win_scores).to_string(index=False))
        lines.append("\n[BEST STRIKE DISTANCE BANDS]")
        lines.append(pd.DataFrame(dist_scores).to_string(index=False))

        q_w = [r for r in win_scores if r["trades"] >= MIN_TRADES_TO_PROMOTE and r["net_pnl_usd"] > 0]
        q_d = [r for r in dist_scores if r["trades"] >= MIN_TRADES_TO_PROMOTE and r["net_pnl_usd"] > 0]
        best_window = q_w[0]["window"] if q_w else None
        best_strike_band = q_d[0]["dist_band"] if q_d else None

    config = {
        "updated_ist": now_ist.strftime("%Y-%m-%d %H:%M:%S IST"),
        "expiry_policy": {
            "allowed_expiries": ["TODAY", "TOMORROW"],
            "daily_expiry_hard_exit_hhmm": 1730,
            "rollover_to_tomorrow_hhmm": 1730,
        },
        "risk_guardrails": {
            "max_sl_mult": 2.5,
            "min_oi": 500,
            "min_trades_to_promote": MIN_TRADES_TO_PROMOTE,
        },
        "rankings": {
            "top_strategy": top_strategy,
            "best_time_window": best_window,
            "best_strike_distance_band": best_strike_band,
        },
    }

    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2)

    with open(REPORT_PATH, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


if __name__ == "__main__":
    main()
