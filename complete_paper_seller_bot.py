import json
import os
import sqlite3
import time
from datetime import datetime
from zoneinfo import ZoneInfo
import numpy as np
import pandas as pd
import requests

BASE_URL = "https://api.india.delta.exchange"
HEADERS = {"Accept": "application/json", "User-Agent": "btc-complete-option-seller/2.0"}
IST = ZoneInfo("Asia/Kolkata")
DB_PATH = "btc_options_history.db"
REPORT_PATH = "paper_trading_report.txt"

LOTS = 10
POLL_SECONDS = 120
SLIPPAGE_PER_LEG = 0.25
MAX_RUNTIME_SECONDS = int(os.environ.get("BOT_MAX_RUNTIME_SECONDS", "0"))  # 0 = run forever until Ctrl+C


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
                exit_reason TEXT,
                pnl_per_unit REAL,
                total_pnl_usd REAL,
                win INTEGER
            )
            """
        )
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
    lots: int,
    exit_ts: float,
    exit_ist_str: str,
    reason: str,
):
    exit_price = max(0.0, raw_exit_price + SLIPPAGE_PER_LEG)
    pnl_per_unit = entry_price - exit_price
    total_pnl_usd = pnl_per_unit * lots
    win = 1 if pnl_per_unit > 0 else 0
    conn.execute(
        """
        UPDATE paper_trades
        SET status = 'CLOSED',
            exit_time_ist = ?,
            exit_ts = ?,
            exit_price = ?,
            exit_reason = ?,
            pnl_per_unit = ?,
            total_pnl_usd = ?,
            win = ?
        WHERE id = ?
        """,
        (
            exit_ist_str,
            exit_ts,
            round(exit_price, 4),
            reason,
            round(pnl_per_unit, 4),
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
            oi_val,
            spot_val,
            sl_price,
            tp_price,
        ),
    )


def evaluate_cycle(conn: sqlite3.Connection, df: pd.DataFrame, now_ist: datetime):
    if df.empty:
        return 0.0, "NEUTRAL"

    now_ts = now_ist.timestamp()
    now_ist_str = now_ist.strftime("%Y-%m-%d %H:%M:%S")
    hhmm = now_ist.hour * 100 + now_ist.minute
    spot = float(df["spot_price"].iloc[0])
    trend = record_spot_and_trend(conn, spot, now_ts, now_ist_str)

    ticker_map = df.set_index("symbol").to_dict(orient="index")

    # 1. Manage OPEN trades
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
            close_trade(conn, t["id"], entry_price, cur_price, t["lots"], now_ts, now_ist_str, "STOP_LOSS_HIT")
            continue

        if t["tp_price"] is not None and cur_price <= float(t["tp_price"]):
            close_trade(conn, t["id"], entry_price, cur_price, t["lots"], now_ts, now_ist_str, "TAKE_PROFIT_HIT")
            continue

        if strat == "WIN_09_15_PREM_8_15" and hhmm >= 1500:
            close_trade(conn, t["id"], entry_price, cur_price, t["lots"], now_ts, now_ist_str, "TIME_EXIT_1500_IST")
        elif strat == "HIGH_OI_EXIT_OI_DROP" and entry_oi > 0 and cur_oi <= entry_oi * 0.92:
            close_trade(conn, t["id"], entry_price, cur_price, t["lots"], now_ts, now_ist_str, "OI_DROPPED_8PCT")
        elif strat == "EXPIRY_1600_4X_SL" and hhmm >= 1730:
            close_trade(conn, t["id"], entry_price, cur_price, t["lots"], now_ts, now_ist_str, "EXPIRY_EXIT_1730_IST")
        elif strat == "OVERNIGHT_2100_1500" and (1455 <= hhmm <= 1530) and ((now_ts - float(t["entry_ts"])) >= 6 * 3600):
            close_trade(conn, t["id"], entry_price, cur_price, t["lots"], now_ts, now_ist_str, "OVERNIGHT_EXIT_1500_IST")
        elif (now_ts - float(t["entry_ts"])) >= 8 * 3600:
            close_trade(conn, t["id"], entry_price, cur_price, t["lots"], now_ts, now_ist_str, "MAX_HOLD_8H")

    active_syms = {r[0] for r in conn.execute("SELECT symbol FROM paper_trades WHERE status = 'OPEN'").fetchall()}
    open_strats = {r[0] for r in conn.execute("SELECT strategy FROM paper_trades WHERE status = 'OPEN'").fetchall()}

    # Strategy 1: 09:00 - 09:59 IST selling $8-$15 premium -> exit around 15:00 IST
    if "WIN_09_15_PREM_8_15" not in open_strats and 900 <= hhmm <= 959:
        cands = df[(df["price"] >= 8.0) & (df["price"] <= 15.0) & (~df["symbol"].isin(active_syms))]
        if not cands.empty:
            open_trade(conn, "WIN_09_15_PREM_8_15", cands.iloc[0], LOTS, now_ts, now_ist_str, sl_mult=3.0, tp_mult=0.4)

    # Strategy 2: Sell highest OI strikes ($8-$25) -> exit when OI drops >= 8%
    if "HIGH_OI_EXIT_OI_DROP" not in open_strats and "oi" in df.columns:
        cands = (
            df[(df["price"] >= 8.0) & (df["price"] <= 25.0) & (df["oi"] > 0) & (~df["symbol"].isin(active_syms))]
            .sort_values("oi", ascending=False)
        )
        if not cands.empty:
            open_trade(conn, "HIGH_OI_EXIT_OI_DROP", cands.iloc[0], LOTS, now_ts, now_ist_str, sl_mult=4.0, tp_mult=0.35)

    # Strategy 3: Sell around 16:00 IST with 4x SL, exit by 17:30 IST
    if "EXPIRY_1600_4X_SL" not in open_strats and 1600 <= hhmm <= 1615:
        cands = df[(df["price"] >= 5.0) & (df["price"] <= 25.0) & (~df["symbol"].isin(active_syms))]
        if not cands.empty:
            open_trade(conn, "EXPIRY_1600_4X_SL", cands.iloc[0], LOTS, now_ts, now_ist_str, sl_mult=4.0)

    # Strategy 4: Overnight 21:00 - 21:59 IST selling $8-$15 premium -> exit around 15:00 IST
    if "OVERNIGHT_2100_1500" not in open_strats and 2100 <= hhmm <= 2159:
        cands = df[(df["price"] >= 8.0) & (df["price"] <= 15.0) & (~df["symbol"].isin(active_syms))]
        if not cands.empty:
            open_trade(conn, "OVERNIGHT_2100_1500", cands.iloc[0], LOTS, now_ts, now_ist_str, sl_mult=3.5, tp_mult=0.4)

    # Strategy 5: Spot trend directional selling ($8-$20)
    if "SPOT_TREND_DIRECTIONAL" not in open_strats and trend in {"BEARISH", "BULLISH"}:
        want_call = trend == "BEARISH"
        dir_df = df[df["symbol"].str.contains("-C-", na=False)] if want_call else df[df["symbol"].str.contains("-P-", na=False)]
        cands = dir_df[(dir_df["price"] >= 8.0) & (dir_df["price"] <= 20.0) & (~dir_df["symbol"].isin(active_syms))]
        if not cands.empty:
            open_trade(conn, "SPOT_TREND_DIRECTIONAL", cands.iloc[0], LOTS, now_ts, now_ist_str, sl_mult=3.0, tp_mult=0.4)

    # Strategy 6: Range-bound dual-leg short strangle candidate when spot is in RANGE ($6-$18)
    if "RANGE_STRANGLE_LEG" not in open_strats and trend == "RANGE":
        cands = df[(df["price"] >= 6.0) & (df["price"] <= 18.0) & (~df["symbol"].isin(active_syms))]
        if not cands.empty:
            open_trade(conn, "RANGE_STRANGLE_LEG", cands.iloc[0], LOTS, now_ts, now_ist_str, sl_mult=3.0, tp_mult=0.45)

    conn.commit()
    return spot, trend


def build_report_text(conn: sqlite3.Connection, now_ist: datetime | None = None) -> str:
    now_str = (now_ist or datetime.now(IST)).strftime("%Y-%m-%d %H:%M:%S IST")
    closed_df = pd.read_sql_query("SELECT * FROM paper_trades WHERE status = 'CLOSED' ORDER BY id DESC", conn)
    open_df = pd.read_sql_query("SELECT * FROM paper_trades WHERE status = 'OPEN' ORDER BY id DESC", conn)

    lines = []
    lines.append("=" * 84)
    lines.append(f"COMPLETE 10-LOT BTC PAPER OPTION SELLER REPORT | {now_str}")
    lines.append("=" * 84)
    lines.append(f"Open Trades   : {len(open_df)}")
    lines.append(f"Closed Trades : {len(closed_df)}")

    if closed_df.empty:
        lines.append("
Status: Collecting live Delta Exchange data and waiting for strategy triggers.")
        lines.append("Once trades open and close, win rate, gross profit, gross loss, and net PnL appear here.")
        return "
".join(lines)

    total_trades = len(closed_df)
    wins = int(closed_df["win"].sum())
    losses = total_trades - wins
    win_rate = (wins / total_trades) * 100.0
    net_pnl = float(closed_df["total_pnl_usd"].sum())
    gross_profit = float(closed_df.loc[closed_df["total_pnl_usd"] > 0, "total_pnl_usd"].sum())
    gross_loss = float(closed_df.loc[closed_df["total_pnl_usd"] < 0, "total_pnl_usd"].sum())
    best_trade = float(closed_df["total_pnl_usd"].max())
    worst_trade = float(closed_df["total_pnl_usd"].min())

    lines.append(f"Win Rate      : {win_rate:.2f}% ({wins} Wins / {losses} Losses)")
    lines.append(f"Gross Profit  : +${gross_profit:.2f}")
    lines.append(f"Gross Loss    : -${abs(gross_loss):.2f}")
    lines.append(f"Net PnL       : ${net_pnl:+.2f} (10 lots per trade)")
    lines.append(f"Best / Worst  : +${best_trade:.2f} / ${worst_trade:+.2f}")

    lines.append("
--- PERFORMANCE BY STRATEGY ---")
    by_strat = (
        closed_df.groupby("strategy", as_index=False)
        .agg(
            trades=("id", "count"),
            wins=("win", "sum"),
            win_rate_pct=("win", lambda s: round(float(s.mean() * 100.0), 2)),
            gross_profit_usd=("total_pnl_usd", lambda s: round(float(s[s > 0].sum()), 2)),
            gross_loss_usd=("total_pnl_usd", lambda s: round(float(s[s < 0].sum()), 2)),
            net_pnl_usd=("total_pnl_usd", lambda s: round(float(s.sum()), 2)),
        )
    )
    lines.append(by_strat.to_string(index=False))

    lines.append("
--- RECENT CLOSED TRADES (UP TO 20) ---")
    recent = closed_df[
        ["id", "strategy", "symbol", "lots", "entry_price", "exit_price", "exit_reason", "total_pnl_usd", "win"]
    ].head(20)
    lines.append(recent.to_string(index=False))
    return "
".join(lines)


def save_report_and_snapshot(conn: sqlite3.Connection, spot: float, trend: str, now_ist: datetime):
    report_txt = build_report_text(conn, now_ist)
    with open(REPORT_PATH, "w", encoding="utf-8") as f:
        f.write(report_txt + "
")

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
                spot, trend = evaluate_cycle(conn, df, now_ist)
                report_txt = save_report_and_snapshot(conn, spot, trend, now_ist)
                cycle += 1
                print(
                    f"[{now_ist.strftime('%Y-%m-%d %H:%M:%S IST')}] Cycle #{cycle} | "
                    f"BTC Spot: ${spot:,.2f} | Trend: {trend} | Contracts: {len(df)}"
                )
                if cycle % 10 == 0:
                    print("
" + report_txt + "
")
            finally:
                conn.close()
        except KeyboardInterrupt:
            conn = sqlite3.connect(DB_PATH)
            try:
                report_txt = save_report_and_snapshot(conn, 0.0, "STOPPED", now_ist)
                print("
" + report_txt + "
")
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
