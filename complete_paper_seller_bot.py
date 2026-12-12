import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import pandas as pd
import requests

BASE_URL = "https://api.india.delta.exchange"
HEADERS = {"Accept": "application/json", "User-Agent": "btc-paper-seller/1.0"}
IST = ZoneInfo("Asia/Kolkata")
DB_PATH = "btc_options_history.db"
CONFIG_PATH = "bot_tuning_config.json"
REPORT_PATH = "paper_trading_report.txt"

LOTS = 10
POLL_SECONDS = 120
SLIPPAGE_PER_LEG = 0.25
FEE_PER_LEG_USD = 0.15
MIN_OTM_PCT = 3.0
MAX_RUNTIME_SECONDS = int(os.environ.get("BOT_MAX_RUNTIME_SECONDS", "0"))


def load_tuning_config(path: str = CONFIG_PATH) -> dict:
    defaults = {
        "expiry_policy": {
            "allowed_expiries": ["TODAY", "TOMORROW"],
            "daily_expiry_hard_exit_hhmm": 1730,
            "rollover_to_tomorrow_hhmm": 1730,
        },
        "risk_guardrails": {
            "max_sl_mult": 2.5,
            "min_oi": 500,
            "min_trades_to_promote": 20,
        },
    }
    if not os.path.exists(path):
        return defaults
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        exp = {**defaults["expiry_policy"], **data.get("expiry_policy", {})}
        risk = {**defaults["risk_guardrails"], **data.get("risk_guardrails", {})}
        return {"expiry_policy": exp, "risk_guardrails": risk}
    except Exception:
        return defaults


def init_db(db_path: str = DB_PATH):
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS paper_trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                strategy TEXT NOT NULL,
                symbol TEXT NOT NULL,
                expiry_date TEXT,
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
        cols = {r[1] for r in conn.execute("PRAGMA table_info(paper_trades)").fetchall()}
        if "expiry_date" not in cols:
            conn.execute("ALTER TABLE paper_trades ADD COLUMN expiry_date TEXT")
        conn.commit()
    finally:
        conn.close()


def extract_strike_num(symbol: str) -> float | None:
    for part in str(symbol).split("-"):
        if part.isdigit() and len(part) >= 4:
            return float(part)
    return None


def parse_expiry_date(symbol: str) -> str | None:
    for part in str(symbol).split("-"):
        if len(part) == 6 and part.isdigit():
            dd = int(part[0:2])
            mm = int(part[2:4])
            yy = 2000 + int(part[4:6])
            try:
                return datetime(yy, mm, dd).strftime("%Y-%m-%d")
            except ValueError:
                return None
    return None


def allowed_expiry_dates(now_ist: datetime, cfg: dict) -> set[str]:
    allowed = set(cfg["expiry_policy"].get("allowed_expiries", ["TODAY", "TOMORROW"]))
    today_str = now_ist.strftime("%Y-%m-%d")
    tomorrow_str = (now_ist + timedelta(days=1)).strftime("%Y-%m-%d")
    dates = set()
    if "TODAY" in allowed:
        dates.add(today_str)
    if "TOMORROW" in allowed:
        dates.add(tomorrow_str)
    return dates


def fetch_tickers() -> pd.DataFrame:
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
    df["expiry_date"] = df["symbol"].apply(parse_expiry_date)
    return df.dropna(subset=["symbol", "price", "spot_price", "strike_price"])


def open_trade(
    conn: sqlite3.Connection,
    strategy: str,
    row: pd.Series,
    lots: int,
    now_ts: float,
    now_ist_str: str,
    sl_mult: float,
    tp_mult: float,
    max_sl_mult: float,
):
    safe_sl_mult = min(float(sl_mult), float(max_sl_mult))
    entry_price = max(0.05, float(row["price"]) - SLIPPAGE_PER_LEG)
    sl_price = round(entry_price * safe_sl_mult, 4)
    tp_price = round(entry_price * float(tp_mult), 4)
    oi_val = float(row["oi"]) if "oi" in row and pd.notna(row["oi"]) else 0.0
    spot_val = float(row["spot_price"])
    sym_str = str(row["symbol"])
    exp_str = str(row.get("expiry_date") or parse_expiry_date(sym_str) or "")
    ctype = str(row.get("contract_type", "")).lower()
    side = "SELL_CALL" if ("-C-" in sym_str or "call" in ctype) else "SELL_PUT"

    conn.execute(
        """
        INSERT INTO paper_trades (
            strategy, symbol, expiry_date, side, lots, entry_time_ist, entry_ts,
            entry_price, entry_oi, entry_spot, sl_price, tp_price, status
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN')
        """,
        (
            strategy,
            sym_str,
            exp_str,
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
    gross_pnl_usd = (entry_price - exit_price) * lots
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


def evaluate_cycle(conn: sqlite3.Connection, df: pd.DataFrame, now_ist: datetime, cfg: dict):
    if df.empty:
        return 0.0, {}

    now_ts = now_ist.timestamp()
    now_ist_str = now_ist.strftime("%Y-%m-%d %H:%M:%S")
    today_str = now_ist.strftime("%Y-%m-%d")
    hhmm = now_ist.hour * 100 + now_ist.minute
    hard_exit_hhmm = int(cfg["expiry_policy"].get("daily_expiry_hard_exit_hhmm", 1730))
    rollover_hhmm = int(cfg["expiry_policy"].get("rollover_to_tomorrow_hhmm", 1730))
    max_sl_mult = float(cfg["risk_guardrails"].get("max_sl_mult", 2.5))
    min_oi = float(cfg["risk_guardrails"].get("min_oi", 500))

    spot = float(df["spot_price"].median())
    ticker_map = df.set_index("symbol").to_dict(orient="index")

    open_rows = conn.execute("SELECT * FROM paper_trades WHERE status = 'OPEN'").fetchall()
    col_names = [d[0] for d in conn.execute("SELECT * FROM paper_trades LIMIT 1").description] if open_rows else []

    for raw_t in open_rows:
        t = dict(zip(col_names, raw_t))
        sym = t["symbol"]
        entry_price = float(t["entry_price"])
        exp_date = str(t.get("expiry_date") or parse_expiry_date(sym) or "")

        if sym not in ticker_map:
            if (now_ts - float(t["entry_ts"])) >= 3600:
                close_trade(conn, t["id"], entry_price, entry_price, 0.0, spot, t["lots"], now_ts, now_ist_str, "STALE_TICKER_EXIT")
            continue

        cur_price = float(ticker_map[sym]["price"])
        cur_oi = float(ticker_map[sym].get("oi") or 0.0)

        if exp_date == today_str and hhmm >= hard_exit_hhmm:
            close_trade(conn, t["id"], entry_price, cur_price, cur_oi, spot, t["lots"], now_ts, now_ist_str, "EXPIRY_1730_IST_EXIT")
            continue
        if t["sl_price"] is not None and cur_price >= float(t["sl_price"]):
            close_trade(conn, t["id"], entry_price, cur_price, cur_oi, spot, t["lots"], now_ts, now_ist_str, "STOP_LOSS_HIT")
            continue
        if t["tp_price"] is not None and cur_price <= float(t["tp_price"]):
            close_trade(conn, t["id"], entry_price, cur_price, cur_oi, spot, t["lots"], now_ts, now_ist_str, "TAKE_PROFIT_HIT")
            continue
        if (now_ts - float(t["entry_ts"])) >= 8 * 3600:
            close_trade(conn, t["id"], entry_price, cur_price, cur_oi, spot, t["lots"], now_ts, now_ist_str, "MAX_HOLD_8H")

    valid_expiries = allowed_expiry_dates(now_ist, cfg)
    filtered = df[
        df["expiry_date"].isin(valid_expiries)
        & (df["oi"].fillna(0.0) >= min_oi)
        & (df["price"] >= 3.0)
    ].copy()
    filtered["otm_pct"] = ((filtered["strike_price"] - spot).abs() / spot) * 100.0
    filtered = filtered[filtered["otm_pct"] >= MIN_OTM_PCT]

    if hhmm >= rollover_hhmm:
        tomorrow_str = (now_ist + timedelta(days=1)).strftime("%Y-%m-%d")
        filtered = filtered[filtered["expiry_date"] == tomorrow_str]

    active_syms = {r[0] for r in conn.execute("SELECT symbol FROM paper_trades WHERE status = 'OPEN'").fetchall()}
    open_strats = {r[0] for r in conn.execute("SELECT strategy FROM paper_trades WHERE status = 'OPEN'").fetchall()}

    avail = filtered[~filtered["symbol"].isin(active_syms)]
    if not avail.empty:
        calls = avail[avail["symbol"].str.contains("-C-", na=False) & (avail["strike_price"] > spot)].sort_values("otm_pct")
        puts = avail[avail["symbol"].str.contains("-P-", na=False) & (avail["strike_price"] < spot)].sort_values("otm_pct")

        if "MAIN_RANGE_STRANGLE_LEG" not in open_strats:
            pick = calls.iloc[0] if not calls.empty else (puts.iloc[0] if not puts.empty else None)
            if pick is not None:
                open_trade(conn, "MAIN_RANGE_STRANGLE_LEG", pick, LOTS, now_ts, now_ist_str, sl_mult=2.0, tp_mult=0.5, max_sl_mult=max_sl_mult)

        if "MAIN_WIN_09_15_PREM_8_15" not in open_strats and 600 <= hhmm <= 1500:
            prem = avail[(avail["price"] >= 5.0) & (avail["price"] <= 25.0)]
            if not prem.empty:
                open_trade(conn, "MAIN_WIN_09_15_PREM_8_15", prem.iloc[0], LOTS, now_ts, now_ist_str, sl_mult=2.0, tp_mult=0.45, max_sl_mult=max_sl_mult)

    conn.commit()
    return spot, ticker_map


def write_report(conn: sqlite3.Connection, now_ist: datetime, spot: float, cfg: dict):
    closed_df = pd.read_sql_query("SELECT * FROM paper_trades WHERE status = 'CLOSED' ORDER BY id DESC", conn)
    open_df = pd.read_sql_query("SELECT * FROM paper_trades WHERE status = 'OPEN' ORDER BY id DESC", conn)
    net_pnl = float(closed_df["total_pnl_usd"].sum()) if not closed_df.empty else 0.0

    lines = [
        "=" * 100,
        f"BTC MAIN PAPER SELLER (10 LOTS) | {now_ist.strftime('%Y-%m-%d %H:%M:%S IST')} | Spot: ${spot:,.2f}",
        f"Allowed Expiries: {sorted(allowed_expiry_dates(now_ist, cfg))} | Cutoff: {cfg['expiry_policy']['daily_expiry_hard_exit_hhmm']} IST | Min OI: {cfg['risk_guardrails']['min_oi']} | Max SL Mult: {cfg['risk_guardrails']['max_sl_mult']}x",
        f"Open Trades: {len(open_df)} | Closed Trades: {len(closed_df)} | Closed Net PnL: ${net_pnl:+.2f}",
        "=" * 100,
    ]
    with open(REPORT_PATH, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def run_once():
    init_db()
    cfg = load_tuning_config()
    now_ist = datetime.now(IST)
    df = fetch_tickers()
    conn = sqlite3.connect(DB_PATH)
    try:
        spot, _ = evaluate_cycle(conn, df, now_ist, cfg)
        write_report(conn, now_ist, spot, cfg)
    finally:
        conn.close()


def main():
    single_run = ("--once" in sys.argv) or (os.getenv("GITHUB_ACTIONS", "").lower() == "true")
    if single_run:
        run_once()
        return

    start_ts = time.time()
    while True:
        try:
            run_once()
        except Exception as exc:
            print(f"Cycle error: {exc}")
        if MAX_RUNTIME_SECONDS > 0 and (time.time() - start_ts) >= MAX_RUNTIME_SECONDS:
            break
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
