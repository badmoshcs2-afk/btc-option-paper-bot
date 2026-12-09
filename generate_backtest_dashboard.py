import html
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo
import pandas as pd

IST = ZoneInfo("Asia/Kolkata")
DB_PATH = "btc_options_history.db"
HTML_PATH = "backtest_report.html"


def extract_strike(symbol: str) -> str:
    for part in str(symbol).split("-"):
        if part.isdigit() and len(part) >= 4:
            return f"{int(part):,}"
    return "-"


def build_svg_curve(values: list[float], labels: list[str], stroke_color: str, fill_id: str, width: int = 980, height: int = 190) -> str:
    if len(values) < 2:
        return f'<div class="empty-chart">Collecting more closed trades to plot curve ({len(values)} point so far).</div>'
    min_v = min(values)
    max_v = max(values)
    span = (max_v - min_v) if (max_v - min_v) != 0 else 1.0
    pad_x, pad_y = 42, 20
    plot_w = width - pad_x * 2
    plot_h = height - pad_y * 2

    pts = []
    for i, v in enumerate(values):
        x = pad_x + (i / (len(values) - 1)) * plot_w
        y = pad_y + (1.0 - ((v - min_v) / span)) * plot_h
        pts.append((round(x, 1), round(y, 1)))

    poly_line = " ".join(f"{x},{y}" for x, y in pts)
    area_pts = f"{pts[0][0]},{height - pad_y} " + poly_line + f" {pts[-1][0]},{height - pad_y}"

    return f"""
    <svg viewBox="0 0 {width} {height}" class="curve-svg" role="img">
      <defs>
        <linearGradient id="{fill_id}" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="{stroke_color}" stop-opacity="0.28"/>
          <stop offset="100%" stop-color="{stroke_color}" stop-opacity="0.01"/>
        </linearGradient>
      </defs>
      <line x1="{pad_x}" y1="{height - pad_y}" x2="{width - pad_x}" y2="{height - pad_y}" stroke="#262c36" stroke-width="1"/>
      <line x1="{pad_x}" y1="{pad_y}" x2="{width - pad_x}" y2="{pad_y}" stroke="#262c36" stroke-dasharray="4 4" stroke-width="1"/>
      <polygon points="{area_pts}" fill="url(#{fill_id})"/>
      <polyline fill="none" stroke="{stroke_color}" stroke-width="2.4" points="{poly_line}"/>
      <text x="{pad_x}" y="13" fill="#8b949e" font-size="11">Max: ${max_v:+.2f}</text>
      <text x="{pad_x}" y="{height - 4}" fill="#8b949e" font-size="11">Min: ${min_v:+.2f}</text>
      <text x="{width - pad_x}" y="13" text-anchor="end" fill="#8b949e" font-size="11">{html.escape(labels[-1] if labels else '')}</text>
    </svg>
    """


def main():
    conn = sqlite3.connect(DB_PATH)
    try:
        closed_df = pd.read_sql_query("SELECT * FROM paper_trades WHERE status = 'CLOSED' ORDER BY id ASC", conn)
        open_df = pd.read_sql_query("SELECT * FROM paper_trades WHERE status = 'OPEN' ORDER BY id DESC", conn)
    finally:
        conn.close()

    now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
    total_trades = len(closed_df)
    wins = int(closed_df["win"].sum()) if total_trades else 0
    losses = total_trades - wins
    win_rate = (wins / total_trades * 100.0) if total_trades else 0.0
    net_pnl = float(closed_df["total_pnl_usd"].sum()) if total_trades else 0.0
    gross_profit = float(closed_df.loc[closed_df["total_pnl_usd"] > 0, "total_pnl_usd"].sum()) if total_trades else 0.0
    gross_loss = float(closed_df.loc[closed_df["total_pnl_usd"] < 0, "total_pnl_usd"].sum()) if total_trades else 0.0
    total_fees = float(closed_df["fees_usd"].fillna(0.0).sum()) if ("fees_usd" in closed_df.columns and total_trades) else 0.0
    pf_str = f"{gross_profit / abs(gross_loss):.2f}" if gross_loss < 0 else ("INF" if gross_profit > 0 else "0.00")

    eq_vals = [0.0]
    eq_labels = ["Start"]
    dd_vals = [0.0]
    peak = 0.0
    for _, r in closed_df.iterrows():
        cur_eq = eq_vals[-1] + float(r["total_pnl_usd"])
        peak = max(peak, cur_eq)
        cur_dd = cur_eq - peak
        eq_vals.append(round(cur_eq, 2))
        eq_labels.append(str(r["exit_time_ist"] or r["entry_time_ist"]))
        dd_vals.append(round(cur_dd, 2))

    max_dd = min(dd_vals) if dd_vals else 0.0
    eq_svg = build_svg_curve(eq_vals, eq_labels, "#22c55e", "eqGrad")
    dd_svg = build_svg_curve(dd_vals, eq_labels, "#ef4444", "ddGrad")

    months = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
    month_cells = ""
    if total_trades:
        dt_s = pd.to_datetime(closed_df["exit_time_ist"].fillna(closed_df["entry_time_ist"]), errors="coerce").dt.month
        for m_idx, m_name in enumerate(months, start=1):
            m_val = float(closed_df.loc[dt_s == m_idx, "total_pnl_usd"].sum())
            cls = "pos" if m_val > 0 else ("neg" if m_val < 0 else "")
            month_cells += f'<div><div class="m-lbl">{m_name}</div><div class="m-val {cls}">${m_val:+.2f}</div></div>'
    else:
        for m_name in months:
            month_cells += f'<div><div class="m-lbl">{m_name}</div><div class="m-val">$0.00</div></div>'

    all_strats = sorted(set(closed_df["strategy"].tolist() + open_df["strategy"].tolist())) if (total_trades or len(open_df)) else []
    strat_tabs = '<button class="tab active" onclick="filterStrat(\'ALL\', this)">ALL STRATEGIES</button>'
    for st in all_strats:
        strat_tabs += f'<button class="tab" onclick="filterStrat(\'{html.escape(st)}\', this)">{html.escape(st)}</button>'

    trade_rows_html = ""
    for _, r in closed_df.iloc[::-1].iterrows():
        sym = str(r["symbol"])
        leg_lbl = f"{'SELL CALL' if 'CALL' in str(r['side']) else 'SELL PUT'} @ {extract_strike(sym)}"
        pnl = float(r["total_pnl_usd"])
        pnl_cls = "pos" if pnl > 0 else ("neg" if pnl < 0 else "")
        sl_str = f"${float(r['sl_price']):.2f}" if pd.notna(r["sl_price"]) else "-"
        tp_str = f"${float(r['tp_price']):.2f}" if pd.notna(r["tp_price"]) else "-"
        e_oi = f"{float(r['entry_oi']):,.0f}" if pd.notna(r["entry_oi"]) else "-"
        x_oi = f"{float(r['exit_oi']):,.0f}" if pd.notna(r["exit_oi"]) else "N/A"
        oi_chg = (
            f"{((float(r['exit_oi']) - float(r['entry_oi'])) / float(r['entry_oi']) * 100.0):+.1f}%"
            if pd.notna(r["entry_oi"]) and pd.notna(r["exit_oi"]) and float(r["entry_oi"]) > 0
            else "N/A"
        )
        trade_rows_html += f"""
        <tr data-strat="{html.escape(str(r['strategy']))}">
          <td>#{int(r['id'])}</td>
          <td><span class="pill">{html.escape(str(r['strategy']))}</span></td>
          <td><b>{html.escape(leg_lbl)}</b><br><small>{html.escape(sym)}</small></td>
          <td>{html.escape(str(r['entry_time_ist']))}</td>
          <td>{html.escape(str(r['exit_time_ist'] or '-'))}</td>
          <td>${float(r['entry_price']):.2f}</td>
          <td>${float(r['exit_price']):.2f}</td>
          <td>{sl_str} / {tp_str}</td>
          <td>{e_oi} &rarr; {x_oi} <small>({oi_chg})</small></td>
          <td>{html.escape(str(r['exit_reason'] or '-'))}</td>
          <td class="{pnl_cls}"><b>${pnl:+.2f}</b></td>
        </tr>
        """

    html_doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<title>10-Lot BTC Option Seller Backtest Report</title>
<style>
  body {{ background:#0b0f14; color:#e6edf3; font-family:Inter,system-ui,-apple-system,sans-serif; margin:0; padding:24px; }}
  .wrap {{ max-width:1180px; margin:0 auto; }}
  .top {{ display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:12px; margin-bottom:20px; }}
  .grid-3 {{ display:grid; grid-template-columns:repeat(3,1fr); gap:14px; margin-bottom:14px; }}
  .card {{ background:#12171f; border:1px solid #222934; border-radius:10px; padding:16px; }}
  .lbl {{ font-size:12px; color:#8b949e; margin-bottom:6px; }}
  .val {{ font-size:24px; font-weight:700; }}
  .pos {{ color:#22c55e; }} .neg {{ color:#ef4444; }}
  .curve-svg {{ width:100%; height:auto; display:block; }}
  .empty-chart {{ padding:24px; text-align:center; color:#8b949e; font-size:13px; }}
  .months {{ display:grid; grid-template-columns:repeat(12,1fr); gap:8px; text-align:center; margin-top:10px; }}
  .m-lbl {{ font-size:11px; color:#8b949e; }} .m-val {{ font-size:13px; font-weight:600; margin-top:4px; }}
  .tabs {{ display:flex; flex-wrap:wrap; gap:8px; margin-bottom:14px; }}
  .tab {{ background:#161c26; color:#9da7b3; border:1px solid #262f3d; border-radius:6px; padding:7px 12px; cursor:pointer; font-size:12px; }}
  .tab.active {{ background:#1f6feb; color:#fff; border-color:#1f6feb; }}
  table {{ width:100%; border-collapse:collapse; font-size:12px; }}
  th, td {{ padding:9px 8px; border-bottom:1px solid #1e2530; text-align:left; }}
  th {{ color:#8b949e; font-weight:600; }}
  .pill {{ background:#1b2230; padding:3px 7px; border-radius:4px; font-size:11px; }}
  small {{ color:#8b949e; }}
  @media (max-width:820px) {{ .grid-3 {{ grid-template-columns:1fr; }} .months {{ grid-template-columns:repeat(4,1fr); }} }}
</style>
</head>
<body>
<div class="wrap">
  <div class="top">
    <div>
      <h2 style="margin:0;">10-Lot BTC Option Seller Backtest &amp; Forward Report</h2>
      <small>Updated: {html.escape(now_str)} &bull; Open Positions: {len(open_df)}</small>
    </div>
  </div>
  <div class="grid-3">
    <div class="card"><div class="lbl">Net PnL (USD)</div><div class="val {'pos' if net_pnl >= 0 else 'neg'}">${net_pnl:+.2f}</div></div>
    <div class="card"><div class="lbl">Win Rate</div><div class="val">{win_rate:.1f}% <small>({wins}W / {losses}L)</small></div></div>
    <div class="card"><div class="lbl">Closed Trades</div><div class="val">{total_trades}</div></div>
  </div>
  <div class="grid-3">
    <div class="card"><div class="lbl">Profit Factor</div><div class="val">{pf_str}</div></div>
    <div class="card"><div class="lbl">Max Drawdown (USD)</div><div class="val neg">${max_dd:+.2f}</div></div>
    <div class="card"><div class="lbl">Total Fees (USD)</div><div class="val">${total_fees:.2f}</div></div>
  </div>
  <div class="card" style="margin-bottom:14px;">
    <div class="lbl">EQUITY CURVE (USD)</div>
    {eq_svg}
  </div>
  <div class="card" style="margin-bottom:14px;">
    <div class="lbl">DRAWDOWN (USD)</div>
    {dd_svg}
  </div>
  <div class="card" style="margin-bottom:14px;">
    <div class="lbl">MONTHLY NET PNL (USD)</div>
    <div class="months">{month_cells}</div>
  </div>
  <div class="card">
    <div class="lbl">STRATEGY &amp; LEG TRADE LOG</div>
    <div class="tabs">{strat_tabs}</div>
    <div style="overflow-x:auto;">
      <table id="logTable">
        <thead>
          <tr>
            <th>#</th><th>Strategy</th><th>Leg &amp; Strike</th><th>Entry IST</th><th>Exit IST</th>
            <th>Entry $</th><th>Exit $</th><th>SL / TP</th><th>OI (Entry &rarr; Exit)</th><th>Exit Reason</th><th>Net PnL</th>
          </tr>
        </thead>
        <tbody>
          {trade_rows_html if trade_rows_html else '<tr><td colspan="11" style="text-align:center;color:#8b949e;padding:20px;">No closed trades yet. Open positions will appear here as they close.</td></tr>'}
        </tbody>
      </table>
    </div>
  </div>
</div>
<script>
function filterStrat(strat, btn) {{
  document.querySelectorAll('.tab').forEach(t => t.classList.remove('active'));
  btn.classList.add('active');
  document.querySelectorAll('#logTable tbody tr[data-strat]').forEach(tr => {{
    tr.style.display = (strat === 'ALL' || tr.dataset.strat === strat) ? '' : 'none';
  }});
}}
</script>
</body>
</html>
"""
    with open(HTML_PATH, "w", encoding="utf-8") as f:
        f.write(html_doc)


if __name__ == "__main__":
    main()
