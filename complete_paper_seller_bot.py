import os
import sqlite3
import time
from datetime import datetime
from zoneinfo import ZoneInfo
import pandas as pd
import requests

BASE_URL = "https://api.india.delta.exchange"
HEADERS = {"Accept": "application/json", "User-Agent": "btc-complete-option-seller/2.2"}
IST = ZoneInfo("Asia/Kolkata")
DB_PATH = "btc_options_history.db"
REPORT_PATH = "paper_trading_report.txt"

LOTS = 10
POLL_SECONDS = 120
SLIPPAGE_PER_LEG = 0.25
FEE_PER_LEG_USD = 0.15
MAX_RUNTIME_SECONDS = int(os.environ.get("BOT_MAX_RUNTIME_SECONDS", "0"))


def ensure_schema_columns(conn: sqlite3.Connection):
    existing_cols = {row[1] for row in conn.execute("PRAGMA table_info(paper_trades)").fetchall()}
    migrations = {
        "exit_oi": "ALTER TABLE paper_trades ADD COLUMN exit_oi REAL",
        "exit_spot": "ALTER TABLE paper_trades ADD COLUMN exit_spot REAL",
        "gross_pnl_usd": "ALTER TABLE paper_trades ADD COLUMN gross_pnl_usd REAL",
        "fees_usd": "ALTER TABLE paper_trades ADD COLUMN fees_usd REAL",
    }
    for col, ddl in migrations.items():
        if col not in existing_cols:
            conn.execute(ddl)


def init_db(db_path: str = DB_PATH):
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS paper_trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                strategy TEXT NOT NULL,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                lots INTEGER NOT NULL,
                entry_time_ist TEXT NOT NULL,
                entry_ts REAL NOT NULL,
                entry_price REAL NOT NULL,
                entry_oi REAL,
                entry_spot REAL,
                sl_price REAL,
                tp_price REAL,
                status TEXT NOT NULL,
                exit_time_ist TEXT,
                exit_ts REAL,
                exit_price REAL,
                exit_oi REAL,
                exit_spot REAL,
                exit_reason TEXT,
                pnl_per_unit REAL,
                gross_pnl_usd REAL,
                fees_usd REAL,
                total_pnl_usd REAL,
                win INTEGER
            )
            """
        )
        ensure_schema_columns(conn)
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS spot_ticks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                dt_ist TEXT NOT NULL,
                spot REAL NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS strategy_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                dt_ist TEXT NOT NULL,
                spot REAL NOT NULL,
                trend TEXT NOT NULL,
                open_trades INTEGER NOT NULL,
                closed_trades INTEGER NOT NULL,
                win_rate_pct REAL NOT NULL,
                net_pnl_usd REAL NOT NULL
            )
            """
        )
        conn.commit()
    finally:
        conn.close()


def extract_strike(symbol: str) -> str:
    for part in str(symbol).split("-"):
        if part.isdigit() and len(part) >= 4:
            return f"{int(part):,}"
    return "-"


def fmt_num(val, decimals: int = 2, prefix: str = "") -> str:
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return "N/A"
    return f"{prefix}{float(val):.{decimals}f}"


def fmt_oi(val) -> str:
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return "N/A"
    return f"{float(val):,.0f}"


def fmt_oi_change(entry_oi, exit_or_cur_oi) -> str:
    if entry_oi is None or exit_or_cur_oi is None:
        return "N/A"
    if pd.isna(entry_oi) or pd.isna(exit_or_cur_oi) or float(entry_oi) <= 0:
        return "N/A"
    pct = ((float(exit_or_cur_oi) - float(entry_oi)) / float(entry_oi)) * 100.0
    return f"{pct:+.1f}%"


def fetch_option_tickers() -> pd.DataFrame:
    resp = requests.get(
        f"{BASE_URL}/v2/tickers",
        params={"contract_types": "call_options,put_options", "underlying_asset_symbols": "BTC"},
        headers=HEADERS,
        timeout=15,
    )
    resp.raise_for_status()
    payload = resp.json()
    if not payload.get("success") or not payload.get("result"):
        return pd.DataFrame()
    df = pd.DataFrame(payload["result"])
    for col in ["spot_price", "mark_price", "close", "oi", "delta", "iv"]:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    df["price"] = df["mark_price"].fillna(df["close"])
    return df.dropna(subset=["symbol", "price", "spot_price"])


def record_spot_and_trend(conn: sqlite3.Connection, spot: float, now_ts: float, now_ist_str: str) -> str:
    conn.execute("INSERT INTO spot_ticks (ts, dt_ist, spot) VALUES (?, ?, ?)", (now_ts, now_ist_str, spot))
    rows = conn.execute(
        "SELECT spot FROM spot_ticks WHERE ts >= ? ORDER BY ts ASC",
        (now_ts - 4 * 3600,),
    ).fetchall()
    conn.commit()
    if len(rows) < 3:
        return "NEUTRAL"
    s_start, s_end = float(rows[0][0]), float(rows[-1][0])
    pct_move = ((s_end - s_start) / s_start) * 100.0 if s_start > 0 else 0.0
    if pct_move <= -0.6:
        return "BEARISH"
    if pct_move >= 0.6:
        return "BULLISH"
    return "RANGE"


def close_trade(
    conn: sqlite3.Connection,
    trade_id: int,
    entry_price: float,
    raw_exit_price: float,
    exit_oi: float,
    exit_spot: float,
    lots: int,
    exit_ts: float,
    exit_ist_str: str,
    reason: str,
):
    exit_price = max(0.0, raw_exit_price + SLIPPAGE_PER_LEG)
    pnl_per_unit = entry_price - exit_price
    gross_pnl_usd = pnl_per_unit * lots
    fees_usd = FEE_PER_LEG_USD * lots * 2
    total_pnl_usd = gross_pnl_usd - fees_usd
    win = 1 if total_pnl_usd > 0 else 0
    conn.execute(
        """
        UPDATE paper_trades
        SET status = 'CLOSED',
            exit_time_ist = ?,
            exit_ts = ?,
            exit_price = ?,
            exit_oi = ?,
            exit_spot = ?,
            exit_reason = ?,
            pnl_per_unit = ?,
            gross_pnl_usd = ?,
            fees_usd = ?,
            total_pnl_usd = ?,
            win = ?
        WHERE id = ?
        """,
        (
            exit_ist_str,
            exit_ts,
            round(exit_price, 4),
            round(exit_oi, 2),
            round(exit_spot, 2),
            reason,
            round(pnl_per_unit, 4),
            round(gross_pnl_usd, 2),
            round(fees_usd, 2),
            round(total_pnl_usd, 2),
            win,
            trade_id,
        ),
    )


def open_trade(
    conn: sqlite3.Connection,
    strategy: str,
    row: pd.Series,
    lots: int,
    now_ts: float,
    now_ist_str: str,
    sl_mult: float | None = None,
    tp_mult: float | None = None,
):
    entry_price = max(0.05, float(row["price"]) - SLIPPAGE_PER_LEG)
    sl_price = round(entry_price * sl_mult, 4) if sl_mult else None
    tp_price = round(entry_price * tp_mult, 4) if tp_mult else None
    oi_val = float(row["oi"]) if "oi" in row and pd.notna(row["oi"]) else 0.0
    spot_val = float(row["spot_price"])
    sym_str = str(row["symbol"])
    ctype = str(row.get("contract_type", "")).lower()
    side = "SELL_CALL" if ("-C-" in sym_str or "call" in ctype) else "SELL_PUT"

    conn.execute(
        """
        INSERT INTO paper_trades (
            strategy, symbol, side, lots, entry_time_ist, entry_ts,
            entry_price, entry_oi, entry_spot, sl_price, tp_price, status
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN')
        """,
        (
            strategy,
            sym_str,
            side,
            lots,
            now_ist_str,
            now_ts,
            round(entry_price, 4),
            round(oi_val, 2),
            round(spot_val, 2),
            sl_price,
            tp_price,
        ),
    )


def evaluate_cycle(conn: sqlite3.Connection, df: pd.DataFrame, now_ist: datetime):
    if df.empty:
        return 0.0, "NEUTRAL", {}

    now_ts = now_ist.timestamp()
    now_ist_str = now_ist.strftime("%Y-%m-%d %H:%M:%S")
    hhmm = now_ist.hour * 100 + now_ist.minute
    spot = float(df["spot_price"].iloc[0])
    trend = record_spot_and_trend(conn, spot, now_ts, now_ist_str)

    ticker_map = df.set_index("symbol").to_dict(orient="index")

    open_rows = conn.execute("SELECT * FROM paper_trades WHERE status = 'OPEN'").fetchall()
    col_names = [d[0] for d in conn.execute("SELECT * FROM paper_trades LIMIT 1").description] if open_rows else []
    for raw_t in open_rows:
        t = dict(zip(col_names, raw_t))
        sym = t["symbol"]
        if sym not in ticker_map:
            continue
        cur_price = float(ticker_map[sym]["price"])
        cur_oi = float(ticker_map[sym].get("oi") or 0.0)
        entry_price = float(t["entry_price"])
        entry_oi = float(t["entry_oi"] or 0.0)
        strat = t["strategy"]

        if t["sl_price"] is not None and cur_price >= float(t["sl_price"]):
            close_trade(conn, t["id"], entry_price, cur_price, cur_oi, spot, t["lots"], now_ts, now_ist_str, "STOP_LOSS_HIT")
            continue

        if t["tp_price"] is not None and cur_price <= float(t["tp_price"]):
            close_trade(conn, t["id"], entry_price, cur_price, cur_oi, spot, t["lots"], now_ts, now_ist_str, "TAKE_PROFIT_HIT")
            continue

        if strat == "WIN_09_15_PREM_8_15" and hhmm >= 1500:
            close_trade(conn, t["id"], entry_price, cur_price, cur_oi, spot, t["lots"], now_ts, now_ist_str, "TIME_EXIT_1500_IST")
        elif strat == "HIGH_OI_EXIT_OI_DROP" and entry_oi > 0 and cur_oi <= entry_oi * 0.92:
            close_trade(conn, t["id"], entry_price, cur_price, cur_oi, spot, t["lots"], now_ts, now_ist_str, "OI_DROPPED_8PCT")
        elif strat == "EXPIRY_1600_4X_SL" and hhmm >= 1730:
            close_trade(conn, t["id"], entry_price, cur_price, cur_oi, spot, t["lots"], now_ts, now_ist_str, "EXPIRY_EXIT_1730_IST")
        elif strat == "OVERNIGHT_2100_1500" and (1455 <= hhmm <= 1530) and ((now_ts - float(t["entry_ts"])) >= 6 * 3600):
            close_trade(conn, t["id"], entry_price, cur_price, cur_oi, spot, t["lots"], now_ts, now_ist_str, "OVERNIGHT_EXIT_1500_IST")
        elif (now_ts - float(t["entry_ts"])) >= 8 * 3600:
            close_trade(conn, t["id"], entry_price, cur_price, cur_oi, spot, t["lots"], now_ts, now_ist_str, "MAX_HOLD_8H")

    active_syms = {r[0] for r in conn.execute("SELECT symbol FROM paper_trades WHERE status = 'OPEN'").fetchall()}
    open_strats = {r[0] for r in conn.execute("SELECT strategy FROM paper_trades WHERE status = 'OPEN'").fetchall()}

    if "WIN_09_15_PREM_8_15" not in open_strats and 900 <= hhmm <= 959:
        cands = df[(df["price"] >= 8.0) & (df["price"] <= 15.0) & (~df["symbol"].isin(active_syms))]
        if not cands.empty:
            open_trade(conn, "WIN_09_15_PREM_8_15", cands.iloc[0], LOTS, now_ts, now_ist_str, sl_mult=3.0, tp_mult=0.4)

    if "HIGH_OI_EXIT_OI_DROP" not in open_strats and "oi" in df.columns:
        cands = (
            df[(df["price"] >= 8.0) & (df["price"] <= 25.0) & (df["oi"] > 0) & (~df["symbol"].isin(active_syms))]
            .sort_values("oi", ascending=False)
        )
        if not cands.empty:
            open_trade(conn, "HIGH_OI_EXIT_OI_DROP", cands.iloc[0], LOTS, now_ts, now_ist_str, sl_mult=4.0, tp_mult=0.35)

    if "EXPIRY_1600_4X_SL" not in open_strats and 1600 <= hhmm <= 1615:
        cands = df[(df["price"] >= 5.0) & (df["price"] <= 25.0) & (~df["symbol"].isin(active_syms))]
        if not cands.empty:
            open_trade(conn, "EXPIRY_1600_4X_SL", cands.iloc[0], LOTS, now_ts, now_ist_str, sl_mult=4.0)

    if "OVERNIGHT_2100_1500" not in open_strats and 2100 <= hhmm <= 2159:
        cands = df[(df["price"] >= 8.0) & (df["price"] <= 15.0) & (~df["symbol"].isin(active_syms))]
        if not cands.empty:
            open_trade(conn, "OVERNIGHT_2100_1500", cands.iloc[0], LOTS, now_ts, now_ist_str, sl_mult=3.5, tp_mult=0.4)

    if "SPOT_TREND_DIRECTIONAL" not in open_strats and trend in {"BEARISH", "BULLISH"}:
        want_call = trend == "BEARISH"
        dir_df = df[df["symbol"].str.contains("-C-", na=False)] if want_call else df[df["symbol"].str.contains("-P-", na=False)]
        cands = dir_df[(dir_df["price"] >= 8.0) & (dir_df["price"] <= 20.0) & (~dir_df["symbol"].isin(active_syms))]
        if not cands.empty:
            open_trade(conn, "SPOT_TREND_DIRECTIONAL", cands.iloc[0], LOTS, now_ts, now_ist_str, sl_mult=3.0, tp_mult=0.4)

    if "RANGE_STRANGLE_LEG" not in open_strats and trend == "RANGE":
        cands = df[(df["price"] >= 6.0) & (df["price"] <= 18.0) & (~df["symbol"].isin(active_syms))]
        if not cands.empty:
            open_trade(conn, "RANGE_STRANGLE_LEG", cands.iloc[0], LOTS, now_ts, now_ist_str, sl_mult=3.0, tp_mult=0.45)

    conn.commit()
    return spot, trend, ticker_map


def compute_max_drawdown(closed_df: pd.DataFrame) -> float:
    if closed_df.empty:
        return 0.0
    ordered = closed_df.sort_values("id")
    cum = ordered["total_pnl_usd"].astype(float).cumsum()
    peak = cum.cummax()
    dd = cum - peak
    return float(dd.min()) if not dd.empty else 0.0


def build_monthly_table(closed_df: pd.DataFrame) -> str:
    months = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
    if closed_df.empty:
        return "YEAR  " + " ".join(f"{m:>7}" for m in months) + f" {'TOTAL':>9}\n2026  " + " ".join(f"{'0.00':>7}" for _ in months) + f" {'$0.00':>9}"

    df_m = closed_df.copy()
    dt_col = pd.to_datetime(df_m["exit_time_ist"].fillna(df_m["entry_time_ist"]), errors="coerce")
    df_m["year"] = dt_col.dt.year.fillna(2026).astype(int)
    df_m["month"] = dt_col.dt.month.fillna(12).astype(int)

    out_lines = ["YEAR  " + " ".join(f"{m:>7}" for m in months) + f" {'TOTAL':>9}"]
    for yr, grp in sorted(df_m.groupby("year"), reverse=True):
        row_parts = [f"{yr:<4}"]
        yr_total = 0.0
        for m_idx in range(1, 13):
            val = float(grp.loc[grp["month"] == m_idx, "total_pnl_usd"].sum())
            yr_total += val
            row_parts.append(f"{val:>7.2f}")
        row_parts.append(f"{yr_total:>9.2f}")
        out_lines.append("  ".join(row_parts))
    return "\n".join(out_lines)


def build_report_text(
    conn: sqlite3.Connection,
    now_ist: datetime | None = None,
    ticker_map: dict | None = None,
    spot: float = 0.0,
    trend: str = "NEUTRAL",
) -> str:
    now_str = (now_ist or datetime.now(IST)).strftime("%Y-%m-%d %H:%M:%S IST")
    ticker_map = ticker_map or {}
    closed_df = pd.read_sql_query("SELECT * FROM paper_trades WHERE status = 'CLOSED' ORDER BY id DESC", conn)
    open_df = pd.read_sql_query("SELECT * FROM paper_trades WHERE status = 'OPEN' ORDER BY id DESC", conn)

    lines = []
    lines.append("=" * 132)
    lines.append(f"PROFESSIONAL 10-LOT BTC OPTION SELLER BACKTEST & FORWARD-TEST REPORT | {now_str}")
    lines.append("=" * 132)
    lines.append(f"BTC Spot Price : ${spot:,.2f} | Market Regime (4H): {trend} | Lots Per Trade: {LOTS}")
    lines.append(f"Open Trades    : {len(open_df)} | Closed Trades: {len(closed_df)}")

    if closed_df.empty:
        lines.append("Portfolio PnL  : Waiting for first closed trade (see active open legs below).")
    else:
        total_trades = len(closed_df)
        wins = int(closed_df["win"].sum())
        losses = total_trades - wins
        win_rate = (wins / total_trades) * 100.0
        net_pnl = float(closed_df["total_pnl_usd"].sum())
        gross_profit = float(closed_df.loc[closed_df["total_pnl_usd"] > 0, "total_pnl_usd"].sum())
        gross_loss = float(closed_df.loc[closed_df["total_pnl_usd"] < 0, "total_pnl_usd"].sum())
        total_fees = float(closed_df["fees_usd"].fillna(0.0).sum()) if "fees_usd" in closed_df.columns else 0.0
        profit_factor = (gross_profit / abs(gross_loss)) if gross_loss < 0 else float("inf")
        pf_str = f"{profit_factor:.2f}" if profit_factor != float("inf") else "INF"
        max_dd = compute_max_drawdown(closed_df)
        expectancy = net_pnl / total_trades
        best_trade = float(closed_df["total_pnl_usd"].max())
        worst_trade = float(closed_df["total_pnl_usd"].min())

        lines.append(f"Net PnL (USD)  : ${net_pnl:+.2f} | Win Rate: {win_rate:.2f}% ({wins}W / {losses}L) | Trades: {total_trades}")
        lines.append(f"Profit Factor  : {pf_str} | Max Drawdown: ${max_dd:+.2f} | Total Fees: ${total_fees:.2f} | Expectancy: ${expectancy:+.2f}/trade")
        lines.append(f"Gross Profit   : +${gross_profit:.2f} | Gross Loss: -${abs(gross_loss):.2f} | Best/Worst: +${best_trade:.2f} / ${worst_trade:+.2f}")

    lines.append("\n--- YEAR-WISE & MONTHLY NET PNL (USD) ---")
    lines.append(build_monthly_table(closed_df))

    all_strategies = sorted(set(open_df["strategy"].tolist() + closed_df["strategy"].tolist()))
    if not all_strategies:
        lines.append("\nNo trades recorded yet. Collecting live Delta Exchange option ticks...")
        return "\n".join(lines)

    for strat in all_strategies:
        s_closed = closed_df[closed_df["strategy"] == strat]
        s_open = open_df[open_df["strategy"] == strat]

        lines.append("\n" + "=" * 132)
        lines.append(f"STRATEGY: {strat}  |  Open Legs: {len(s_open)}  |  Closed Legs: {len(s_closed)}")
        lines.append("=" * 132)

        if not s_closed.empty:
            c_cnt = len(s_closed)
            c_wins = int(s_closed["win"].sum())
            c_losses = c_cnt - c_wins
            c_wr = (c_wins / c_cnt) * 100.0
            c_gp = float(s_closed.loc[s_closed["total_pnl_usd"] > 0, "total_pnl_usd"].sum())
            c_gl = float(s_closed.loc[s_closed["total_pnl_usd"] < 0, "total_pnl_usd"].sum())
            c_net = float(s_closed["total_pnl_usd"].sum())
            c_pf = f"{(c_gp / abs(c_gl)):.2f}" if c_gl < 0 else "INF"
            c_dd = compute_max_drawdown(s_closed)
            c_exp = c_net / c_cnt
            lines.append(
                f"Metrics -> Trades: {c_cnt} | Wins: {c_wins} | Losses: {c_losses} | Win Rate: {c_wr:.2f}% | "
                f"Profit Factor: {c_pf} | Max DD: ${c_dd:+.2f} | Expectancy: ${c_exp:+.2f}"
            )
            lines.append(
                f"PnL     -> Net PnL: ${c_net:+.2f} | Gross Profit: +${c_gp:.2f} | Gross Loss: -${abs(c_gl):.2f}"
            )
        else:
            lines.append("Metrics -> 0 closed trades yet for this strategy.")

        if not s_open.empty:
            lines.append("\n[OPEN LEGS]")
            open_rows_fmt = []
            for idx, (_, r) in enumerate(s_open.iterrows(), start=1):
                sym = str(r["symbol"])
                live = ticker_map.get(sym, {})
                cur_px = live.get("price")
                cur_oi = live.get("oi")
                leg_type = "SELL CALL" if "CALL" in str(r["side"]) else "SELL PUT"
                unrealized = ((float(r["entry_price"]) - float(cur_px)) * int(r["lots"])) if cur_px is not None else None
                open_rows_fmt.append(
                    {
                        "Leg": f"#{idx}",
                        "ID": int(r["id"]),
                        "Leg_Action": f"{leg_type} @ {extract_strike(sym)}",
                        "Symbol": sym,
                        "Entry_Time_IST": r["entry_time_ist"],
                        "Entry_$": fmt_num(r["entry_price"], 2, "$"),
                        "Live_$": fmt_num(cur_px, 2, "$"),
                        "SL_$": fmt_num(r["sl_price"], 2, "$"),
                        "TP_$": fmt_num(r["tp_price"], 2, "$"),
                        "Entry_OI": fmt_oi(r["entry_oi"]),
                        "Live_OI": fmt_oi(cur_oi),
                        "OI_Chg": fmt_oi_change(r["entry_oi"], cur_oi),
                        "Lots": int(r["lots"]),
                        "Unrealized_$": fmt_num(unrealized, 2, "$") if unrealized is not None else "N/A",
                    }
                )
            lines.append(pd.DataFrame(open_rows_fmt).to_string(index=False))

        if not s_closed.empty:
            lines.append("\n[CLOSED TRADE & LEG LOG]")
            closed_rows_fmt = []
            for idx, (_, r) in enumerate(s_closed.iterrows(), start=1):
                sym = str(r["symbol"])
                leg_type = "SELL CALL" if "CALL" in str(r["side"]) else "SELL PUT"
                fees_val = float(r["fees_usd"]) if "fees_usd" in r and pd.notna(r["fees_usd"]) else 0.0
                closed_rows_fmt.append(
                    {
                        "Leg": f"#{idx}",
                        "ID": int(r["id"]),
                        "Leg_Action": f"{leg_type} @ {extract_strike(sym)}",
                        "Symbol": sym,
                        "Entry_Time_IST": r["entry_time_ist"],
                        "Exit_Time_IST": r["exit_time_ist"] or "N/A",
                        "Entry_$": fmt_num(r["entry_price"], 2, "$"),
                        "Exit_$": fmt_num(r["exit_price"], 2, "$"),
                        "SL_$": fmt_num(r["sl_price"], 2, "$"),
                        "TP_$": fmt_num(r["tp_price"], 2, "$"),
                        "Entry_OI": fmt_oi(r["entry_oi"]),
                        "Exit_OI": fmt_oi(r["exit_oi"]),
                        "OI_Chg": fmt_oi_change(r["entry_oi"], r["exit_oi"]),
                        "Fees_$": fmt_num(fees_val, 2, "$"),
                        "Net_$": f"${float(r['total_pnl_usd']):+.2f}",
                        "Exit_Reason": r["exit_reason"] or "N/A",
                        "Result": "WIN" if int(r["win"]) == 1 else "LOSS",
                    }
                )
            lines.append(pd.DataFrame(closed_rows_fmt).to_string(index=False))

    return "\n".join(lines)


def save_report_and_snapshot(
    conn: sqlite3.Connection,
    spot: float,
    trend: str,
    now_ist: datetime,
    ticker_map: dict | None = None,
):
    report_txt = build_report_text(conn, now_ist, ticker_map=ticker_map, spot=spot, trend=trend)
    with open(REPORT_PATH, "w", encoding="utf-8") as f:
        f.write(report_txt + "\n")

    closed_cnt = conn.execute("SELECT COUNT(*) FROM paper_trades WHERE status = 'CLOSED'").fetchone()[0]
    open_cnt = conn.execute("SELECT COUNT(*) FROM paper_trades WHERE status = 'OPEN'").fetchone()[0]
    if closed_cnt > 0:
        wins = conn.execute("SELECT COALESCE(SUM(win), 0) FROM paper_trades WHERE status = 'CLOSED'").fetchone()[0]
        net_pnl = conn.execute("SELECT COALESCE(SUM(total_pnl_usd), 0.0) FROM paper_trades WHERE status = 'CLOSED'").fetchone()[0]
        win_rate = (float(wins) / float(closed_cnt)) * 100.0
    else:
        win_rate = 0.0
        net_pnl = 0.0

    conn.execute(
        """
        INSERT INTO strategy_snapshots (ts, dt_ist, spot, trend, open_trades, closed_trades, win_rate_pct, net_pnl_usd)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            now_ist.timestamp(),
            now_ist.strftime("%Y-%m-%d %H:%M:%S"),
            float(spot),
            trend,
            int(open_cnt),
            int(closed_cnt),
            round(win_rate, 2),
            round(float(net_pnl), 2),
        ),
    )
    conn.commit()
    return report_txt


def main():
    init_db()
    start_ts = time.time()
    print(f"Complete 10-Lot BTC Paper Option Seller Bot started (poll={POLL_SECONDS}s). Press Ctrl+C to stop.")
    cycle = 0
    while True:
        now_ist = datetime.now(IST)
        try:
            df = fetch_option_tickers()
            conn = sqlite3.connect(DB_PATH)
            try:
                spot, trend, ticker_map = evaluate_cycle(conn, df, now_ist)
                report_txt = save_report_and_snapshot(conn, spot, trend, now_ist, ticker_map=ticker_map)
                cycle += 1
                print(
                    f"[{now_ist.strftime('%Y-%m-%d %H:%M:%S IST')}] Cycle #{cycle} | "
                    f"BTC Spot: ${spot:,.2f} | Trend: {trend} | Contracts: {len(df)}"
                )
                if cycle % 10 == 0:
                    print("\n" + report_txt + "\n")
            finally:
                conn.close()
        except KeyboardInterrupt:
            conn = sqlite3.connect(DB_PATH)
            try:
                report_txt = save_report_and_snapshot(conn, 0.0, "STOPPED", now_ist)
                print("\n" + report_txt + "\n")
            finally:
                conn.close()
            break
        except Exception as exc:
            print(f"[{now_ist.strftime('%Y-%m-%d %H:%M:%S IST')}] Warning: {exc}")

        if MAX_RUNTIME_SECONDS > 0 and (time.time() - start_ts) >= MAX_RUNTIME_SECONDS:
            print("Reached scheduled runtime limit; saved database and report.")
            break

        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
