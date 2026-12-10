import os
import sqlite3
import sys
import time
from datetime import datetime
from zoneinfo import ZoneInfo
import pandas as pd
import requests

BASE_URL = "https://api.india.delta.exchange"
HEADERS = {"Accept": "application/json", "User-Agent": "btc-strategy-lab/1.0"}
IST = ZoneInfo("Asia/Kolkata")
DB_PATH = "btc_options_history.db"
LAB_REPORT_PATH = "strategy_lab_report.txt"

LOTS = 10
POLL_SECONDS = 120
SLIPPAGE_PER_LEG = 0.25
FEE_PER_LEG_USD = 0.15
MAX_RUNTIME_SECONDS = int(os.environ.get("LAB_MAX_RUNTIME_SECONDS", os.environ.get("BOT_MAX_RUNTIME_SECONDS", "0")))


def init_lab_db(db_path: str = DB_PATH):
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS lab_paper_trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                variant TEXT NOT NULL,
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
                gross_pnl_usd REAL,
                fees_usd REAL,
                total_pnl_usd REAL,
                win INTEGER
            )
            """
        )
        conn.commit()
    finally:
        conn.close()


def extract_strike_num(symbol: str) -> float | None:
    for part in str(symbol).split("-"):
        if part.isdigit() and len(part) >= 4:
            return float(part)
    return None


def fmt_strike(symbol: str) -> str:
    s = extract_strike_num(symbol)
    return f"{int(s):,}" if s is not None else "-"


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
    for col in ["spot_price", "mark_price", "close", "oi", "strike_price"]:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    df["price"] = df["mark_price"].fillna(df["close"])
    if "strike_price" not in df.columns or df["strike_price"].isna().all():
        df["strike_price"] = df["symbol"].apply(extract_strike_num)
    else:
        df["strike_price"] = df["strike_price"].fillna(df["symbol"].apply(extract_strike_num))
    return df.dropna(subset=["symbol", "price", "spot_price"])


def open_lab_trade(
    conn: sqlite3.Connection,
    variant: str,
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
        INSERT INTO lab_paper_trades (
            variant, symbol, side, lots, entry_time_ist, entry_ts,
            entry_price, entry_oi, entry_spot, sl_price, tp_price, status
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN')
        """,
        (
            variant,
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


def close_lab_trade(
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
    gross_pnl_usd = (entry_price - exit_price) * lots
    fees_usd = FEE_PER_LEG_USD * lots * 2
    total_pnl_usd = gross_pnl_usd - fees_usd
    win = 1 if total_pnl_usd > 0 else 0
    conn.execute(
        """
        UPDATE lab_paper_trades
        SET status = 'CLOSED',
            exit_time_ist = ?,
            exit_ts = ?,
            exit_price = ?,
            exit_oi = ?,
            exit_spot = ?,
            exit_reason = ?,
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
            round(gross_pnl_usd, 2),
            round(fees_usd, 2),
            round(total_pnl_usd, 2),
            win,
            trade_id,
        ),
    )


def pick_otm6(df: pd.DataFrame, is_call: bool, spot: float, active_syms: set[str]) -> pd.Series | None:
    sub = df[df["symbol"].str.contains("-C-" if is_call else "-P-", na=False) & (~df["symbol"].isin(active_syms))].dropna(
        subset=["strike_price"]
    )
    if is_call:
        otm = sub[sub["strike_price"] > spot].sort_values("strike_price", ascending=True)
    else:
        otm = sub[sub["strike_price"] < spot].sort_values("strike_price", ascending=False)
    if len(otm) >= 6:
        return otm.iloc[5]
    return None


def evaluate_lab_cycle(conn: sqlite3.Connection, df: pd.DataFrame, now_ist: datetime):
    if df.empty:
        return 0.0, {}

    now_ts = now_ist.timestamp()
    now_ist_str = now_ist.strftime("%Y-%m-%d %H:%M:%S")
    hhmm = now_ist.hour * 100 + now_ist.minute
    spot = float(df["spot_price"].iloc[0])
    ticker_map = df.set_index("symbol").to_dict(orient="index")

    open_rows = conn.execute("SELECT * FROM lab_paper_trades WHERE status = 'OPEN'").fetchall()
    col_names = [d[0] for d in conn.execute("SELECT * FROM lab_paper_trades LIMIT 1").description] if open_rows else []

    for raw_t in open_rows:
        t = dict(zip(col_names, raw_t))
        sym = t["symbol"]
        if sym not in ticker_map:
            continue
        cur_price = float(ticker_map[sym]["price"])
        cur_oi = float(ticker_map[sym].get("oi") or 0.0)
        entry_price = float(t["entry_price"])
        entry_oi = float(t["entry_oi"] or 0.0)
        var = t["variant"]

        if t["sl_price"] is not None and cur_price >= float(t["sl_price"]):
            close_lab_trade(conn, t["id"], entry_price, cur_price, cur_oi, spot, t["lots"], now_ts, now_ist_str, "STOP_LOSS_HIT")
            continue
        if t["tp_price"] is not None and cur_price <= float(t["tp_price"]):
            close_lab_trade(conn, t["id"], entry_price, cur_price, cur_oi, spot, t["lots"], now_ts, now_ist_str, "TAKE_PROFIT_HIT")
            continue

        if var == "HIGH_OI_DROP5_09_15" and entry_oi > 0 and cur_oi <= entry_oi * 0.95:
            close_lab_trade(conn, t["id"], entry_price, cur_price, cur_oi, spot, t["lots"], now_ts, now_ist_str, "OI_DROPPED_5PCT")
        elif var == "WIN_11_15_SL2X_TP50" and hhmm >= 1515:
            close_lab_trade(conn, t["id"], entry_price, cur_price, cur_oi, spot, t["lots"], now_ts, now_ist_str, "WIN_EXIT_1515_IST")
        elif var == "WIN_18_20_SL3X_TP40" and hhmm >= 2130:
            close_lab_trade(conn, t["id"], entry_price, cur_price, cur_oi, spot, t["lots"], now_ts, now_ist_str, "WIN_EXIT_2130_IST")
        elif var == "WIN_21_00_SL4X_EXIT1500" and (1455 <= hhmm <= 1530) and ((now_ts - float(t["entry_ts"])) >= 6 * 3600):
            close_lab_trade(conn, t["id"], entry_price, cur_price, cur_oi, spot, t["lots"], now_ts, now_ist_str, "OVERNIGHT_EXIT_1500_IST")
        elif (now_ts - float(t["entry_ts"])) >= 8 * 3600:
            close_lab_trade(conn, t["id"], entry_price, cur_price, cur_oi, spot, t["lots"], now_ts, now_ist_str, "MAX_HOLD_8H")

    active_syms = {r[0] for r in conn.execute("SELECT symbol FROM lab_paper_trades WHERE status = 'OPEN'").fetchall()}
    open_vars = {r[0] for r in conn.execute("SELECT variant FROM lab_paper_trades WHERE status = 'OPEN'").fetchall()}

    if "PREM_5_10_SL3X_TP50" not in open_vars:
        cands = df[(df["price"] >= 5.0) & (df["price"] <= 10.0) & (~df["symbol"].isin(active_syms))]
        if not cands.empty:
            open_lab_trade(conn, "PREM_5_10_SL3X_TP50", cands.iloc[0], LOTS, now_ts, now_ist_str, sl_mult=3.0, tp_mult=0.5)

    if "PREM_10_20_SL2_5X_TP60" not in open_vars:
        cands = df[(df["price"] >= 10.0) & (df["price"] <= 20.0) & (~df["symbol"].isin(active_syms))]
        if not cands.empty:
            open_lab_trade(conn, "PREM_10_20_SL2_5X_TP60", cands.iloc[0], LOTS, now_ts, now_ist_str, sl_mult=2.5, tp_mult=0.4)

    if "OTM6_CALL_SL3X_EXP" not in open_vars:
        row_c = pick_otm6(df, True, spot, active_syms)
        if row_c is not None:
            open_lab_trade(conn, "OTM6_CALL_SL3X_EXP", row_c, LOTS, now_ts, now_ist_str, sl_mult=3.0, tp_mult=0.35)

    if "OTM6_PUT_SL3X_EXP" not in open_vars:
        row_p = pick_otm6(df, False, spot, active_syms)
        if row_p is not None:
            open_lab_trade(conn, "OTM6_PUT_SL3X_EXP", row_p, LOTS, now_ts, now_ist_str, sl_mult=3.0, tp_mult=0.35)

    if "HIGH_OI_DROP5_09_15" not in open_vars and 900 <= hhmm <= 1500 and "oi" in df.columns:
        cands = df[(df["oi"] > 0) & (df["price"] >= 4.0) & (~df["symbol"].isin(active_syms))].sort_values("oi", ascending=False)
        if not cands.empty:
            open_lab_trade(conn, "HIGH_OI_DROP5_09_15", cands.iloc[0], LOTS, now_ts, now_ist_str, sl_mult=3.0, tp_mult=0.5)

    if "WIN_11_15_SL2X_TP50" not in open_vars and 1100 <= hhmm <= 1500:
        cands = df[(df["price"] >= 5.0) & (df["price"] <= 20.0) & (~df["symbol"].isin(active_syms))]
        if not cands.empty:
            open_lab_trade(conn, "WIN_11_15_SL2X_TP50", cands.iloc[0], LOTS, now_ts, now_ist_str, sl_mult=2.0, tp_mult=0.5)

    if "WIN_18_20_SL3X_TP40" not in open_vars and 1800 <= hhmm <= 2000:
        cands = df[(df["price"] >= 5.0) & (df["price"] <= 20.0) & (~df["symbol"].isin(active_syms))]
        if not cands.empty:
            open_lab_trade(conn, "WIN_18_20_SL3X_TP40", cands.iloc[0], LOTS, now_ts, now_ist_str, sl_mult=3.0, tp_mult=0.4)

    if "WIN_21_00_SL4X_EXIT1500" not in open_vars and hhmm >= 2100:
        cands = df[(df["price"] >= 6.0) & (df["price"] <= 20.0) & (~df["symbol"].isin(active_syms))]
        if not cands.empty:
            open_lab_trade(conn, "WIN_21_00_SL4X_EXIT1500", cands.iloc[0], LOTS, now_ts, now_ist_str, sl_mult=4.0, tp_mult=0.4)

    conn.commit()
    return spot, ticker_map


def write_lab_report(conn: sqlite3.Connection, now_ist: datetime, spot: float, ticker_map: dict):
    closed_df = pd.read_sql_query("SELECT * FROM lab_paper_trades WHERE status = 'CLOSED' ORDER BY id DESC", conn)
    open_df = pd.read_sql_query("SELECT * FROM lab_paper_trades WHERE status = 'OPEN' ORDER BY id DESC", conn)

    lines = [
        "=" * 128,
        f"PARALLEL STRATEGY LAB LEADERBOARD (10 LOTS) | {now_ist.strftime('%Y-%m-%d %H:%M:%S IST')} | BTC Spot: ${spot:,.2f}",
        "=" * 128,
    ]

    variants = sorted(set(closed_df["variant"].tolist() + open_df["variant"].tolist())) if (len(closed_df) or len(open_df)) else []
    board = []
    for v in variants:
        vc = closed_df[closed_df["variant"] == v]
        vo = open_df[open_df["variant"] == v]
        cnt = len(vc)
        wins = int(vc["win"].sum()) if cnt else 0
        losses = cnt - wins
        wr = (wins / cnt * 100.0) if cnt else 0.0
        net = float(vc["total_pnl_usd"].sum()) if cnt else 0.0
        gp = float(vc.loc[vc["total_pnl_usd"] > 0, "total_pnl_usd"].sum()) if cnt else 0.0
        gl = float(vc.loc[vc["total_pnl_usd"] < 0, "total_pnl_usd"].sum()) if cnt else 0.0
        pf = f"{gp / abs(gl):.2f}" if gl < 0 else ("INF" if gp > 0 else "0.00")
        board.append(
            {
                "Variant": v,
                "Open": len(vo),
                "Closed": cnt,
                "W/L": f"{wins}/{losses}",
                "Win%": f"{wr:.1f}%",
                "PF": pf,
                "Net_PnL_$": f"${net:+.2f}",
                "_sort": net,
            }
        )

    if board:
        board_sorted = sorted(board, key=lambda x: x["_sort"], reverse=True)
        lines.append("\n[VARIANT RANKING BY NET PNL]")
        lines.append(pd.DataFrame([{k: v for k, v in r.items() if k != "_sort"} for r in board_sorted]).to_string(index=False))

    if not open_df.empty:
        lines.append("\n[ACTIVE SHADOW OPEN LEGS]")
        o_rows = []
        for _, r in open_df.iterrows():
            sym = str(r["symbol"])
            live = ticker_map.get(sym, {})
            cur_px = live.get("price")
            cur_oi = live.get("oi")
            e_oi = float(r["entry_oi"] or 0.0)
            oi_chg = f"{((float(cur_oi) - e_oi) / e_oi * 100.0):+.1f}%" if (cur_oi is not None and e_oi > 0) else "N/A"
            o_rows.append(
                {
                    "ID": int(r["id"]),
                    "Variant": r["variant"],
                    "Leg": f"{'CALL' if 'CALL' in str(r['side']) else 'PUT'} @ {fmt_strike(sym)}",
                    "Entry_IST": r["entry_time_ist"],
                    "Entry_$": f"${float(r['entry_price']):.2f}",
                    "Live_$": f"${float(cur_px):.2f}" if cur_px is not None else "N/A",
                    "SL_$": f"${float(r['sl_price']):.2f}" if pd.notna(r["sl_price"]) else "-",
                    "TP_$": f"${float(r['tp_price']):.2f}" if pd.notna(r["tp_price"]) else "-",
                    "Entry_OI": f"{e_oi:,.0f}",
                    "Live_OI": f"{float(cur_oi):,.0f}" if cur_oi is not None else "N/A",
                    "OI_Chg": oi_chg,
                }
            )
        lines.append(pd.DataFrame(o_rows).to_string(index=False))

    if not closed_df.empty:
        lines.append("\n[RECENT CLOSED SHADOW TRADES (UP TO 40)]")
        c_rows = []
        for _, r in closed_df.head(40).iterrows():
            sym = str(r["symbol"])
            e_oi = float(r["entry_oi"] or 0.0)
            x_oi = float(r["exit_oi"]) if pd.notna(r["exit_oi"]) else None
            oi_chg = f"{((x_oi - e_oi) / e_oi * 100.0):+.1f}%" if (x_oi is not None and e_oi > 0) else "N/A"
            c_rows.append(
                {
                    "ID": int(r["id"]),
                    "Variant": r["variant"],
                    "Leg": f"{'CALL' if 'CALL' in str(r['side']) else 'PUT'} @ {fmt_strike(sym)}",
                    "Entry_IST": r["entry_time_ist"],
                    "Exit_IST": r["exit_time_ist"] or "-",
                    "Entry_$": f"${float(r['entry_price']):.2f}",
                    "Exit_$": f"${float(r['exit_price']):.2f}",
                    "SL/TP": f"{float(r['sl_price']):.2f}/{float(r['tp_price']):.2f}" if (pd.notna(r["sl_price"]) and pd.notna(r["tp_price"])) else "-",
                    "OI(E->X)": f"{e_oi:,.0f}->{f'{x_oi:,.0f}' if x_oi is not None else 'N/A'} ({oi_chg})",
                    "Exit_Reason": r["exit_reason"] or "-",
                    "Net_$": f"${float(r['total_pnl_usd']):+.2f}",
                }
            )
        lines.append(pd.DataFrame(c_rows).to_string(index=False))

    with open(LAB_REPORT_PATH, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def main():
    init_lab_db()
    start_ts = time.time()
    single_run = ("--once" in sys.argv) or (os.getenv("GITHUB_ACTIONS", "").lower() == "true")
    print(f"Strategy Lab started (single_run={single_run}, poll={POLL_SECONDS}s).")
    while True:
        now_ist = datetime.now(IST)
        try:
            df = fetch_option_tickers()
            conn = sqlite3.connect(DB_PATH)
            try:
                spot, ticker_map = evaluate_lab_cycle(conn, df, now_ist)
                write_lab_report(conn, now_ist, spot, ticker_map)
            finally:
                conn.close()
        except Exception as exc:
            print(f"[{now_ist.strftime('%Y-%m-%d %H:%M:%S IST')}] Lab warning: {exc}")

        if single_run:
            break
        if MAX_RUNTIME_SECONDS > 0 and (time.time() - start_ts) >= MAX_RUNTIME_SECONDS:
            break
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
