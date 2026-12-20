"""可视化看板：标准库 http.server + 单页 HTML（无外部依赖、无 CDN）。

启动：python scripts/serve_dashboard.py --db data/trader.db --port 8788
打开：http://127.0.0.1:8788/
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import strategies
from .engine import active_params, entry_ok, load_config, run_day
from .store import Store

_RUN_LOCK = threading.Lock()
_RUN_STATE = {"running": False, "started": None, "result": None}


def build_state(db_path: str | Path, cfg: dict) -> dict:
    st = Store(db_path)
    try:
        cfg = active_params(cfg, st)
        nav = st.nav_series(400)
        last = nav[-1] if nav else None
        prev = nav[-2] if len(nav) > 1 else None
        peak = max((n["nav"] for n in nav), default=0.0)
        dd = (last["nav"] / peak - 1.0) if last and peak else 0.0
        pos = [dict(r) for r in st.q(
            "SELECT * FROM positions WHERE status='open' ORDER BY id DESC")]
        closed = [dict(r) for r in st.q(
            "SELECT * FROM positions WHERE status='closed' ORDER BY exit_day DESC, id DESC LIMIT 30")]
        day = last["day"] if last else None
        cands = [dict(r) for r in st.q(
            "SELECT * FROM candidates WHERE day=? ORDER BY net_apr DESC LIMIT 60", (day,))] if day else []
        for c in cands:
            c["pass_entry"] = bool(entry_ok(c, cfg))
        opt = [dict(r) for r in st.q(
            "SELECT * FROM optimize_log ORDER BY day DESC LIMIT 10")]
        runs = [dict(r) for r in st.q("SELECT * FROM runs ORDER BY day DESC LIMIT 10")]
        logs = [dict(r) for r in st.q("SELECT * FROM logs ORDER BY rowid DESC LIMIT 60")]
        day_venues = []
        if day:
            day_venues = [dict(r) for r in st.q(
                "SELECT venue, COUNT(*) AS n FROM market WHERE day=? GROUP BY venue ORDER BY n DESC",
                (day,))]
        return {
            "summary": {
                "day": day,
                "capital": cfg["capital_usd"],
                "nav": last["nav"] if last else None,
                "cash": last["cash"] if last else None,
                "unrealized": last["unrealized"] if last else None,
                "gross_exposure": last["gross_exposure"] if last else None,
                "return_pct": ((last["nav"] / cfg["capital_usd"] - 1.0) * 100.0) if last else 0.0,
                "daily_pnl": ((last["nav"] - prev["nav"]) if last and prev else None),
                "max_drawdown_pct": dd * 100.0,
                "days_recorded": len(nav),
                "configured_positions": len(pos),
                "candidates_today": len(cands),
                "signals_pass": sum(1 for c in cands if c.get("pass_entry")),
            },
            "params": {k: cfg[k] for k in (
                "open_threshold_apr", "close_threshold_apr", "max_positions",
                "max_hold_days", "position_pct", "max_venue_pct", "fee_bp",
                "slippage_bp", "capital_usd")},
            "venues_today": day_venues,
            "nav": nav,
            "positions": pos,
            "closed_positions": closed,
            "candidates": cands,
            "optimize_log": opt,
            "runs": runs,
            "logs": logs,
            "job": dict(_RUN_STATE),
        }
    finally:
        st.close()


def strategy_summary(sid: str, base_cfg: dict, data_dir) -> dict:
    """单个策略账户的摘要，用于策略对比表。"""
    cfg = strategies.strategy_cfg(base_cfg, sid)
    path = strategies.db_path(sid, data_dir)
    out = {**strategies.meta(sid), "id": sid, "day": None, "nav": None, "return_pct": None,
           "positions": 0, "days": 0, "candidates": 0, "signals_pass": 0, "status": "未运行"}
    if not Path(path).exists():
        return out
    st = build_state(path, cfg)
    sm = st["summary"]
    out.update(day=sm["day"], nav=sm["nav"], return_pct=sm["return_pct"],
               positions=sm["configured_positions"], days=sm["days_recorded"],
               candidates=sm["candidates_today"], signals_pass=sm.get("signals_pass", 0),
               status="运行中" if (sm["day"] and sm["configured_positions"]) else ("已记账" if sm["day"] else "未运行"))
    return out


def build_multi_state(data_dir, base_cfg: dict, sid: str) -> dict:
    if sid not in strategies.STRATEGIES:
        sid = strategies.ORDER[0]
    cfg = strategies.strategy_cfg(base_cfg, sid)
    state = build_state(strategies.db_path(sid, data_dir), cfg)
    state["strategy"] = strategies.meta(sid)
    state["strategy_id"] = sid
    state["strategy_options"] = [strategy_summary(s, base_cfg, data_dir) for s in strategies.ORDER]
    state["strategy_params"] = {k: cfg[k] for k in (
        "entry_filter", "rank_by", "open_threshold_apr", "close_threshold_apr",
        "max_positions", "max_hold_days", "position_pct", "max_venue_pct",
        "fee_bp", "slippage_bp") if k in cfg}
    return state


PAGE = r"""<!doctype html>
<html lang="zh-CN" data-theme="light">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>RWA 资金费套利 · 运行看板</title>
<style>
:root{
  --paper:#f2f0ea; --surface:#fbfaf6; --ink:#17181b; --ink-2:#4c4f55; --ink-3:#83868d;
  --line:#dcd8cf; --line-2:#c4bfb2; --accent:#8a3b12; --pos:#1c7a4a; --neg:#b0351f;
  --display:"Bahnschrift","Oswald","DIN Alternate","Segoe UI",sans-serif;
  --body:"Mona Sans","Segoe UI Variable Text","Segoe UI","Microsoft YaHei",sans-serif;
  --mono:"JetBrains Mono","Cascadia Mono","Consolas",monospace;
}
[data-theme="dark"]{
  --paper:#111315; --surface:#17191c; --ink:#eceae4; --ink-2:#a8abb1; --ink-3:#8f949b;
  --line:#292c30; --line-2:#3a3e44; --accent:#e0954f; --pos:#58c18d; --neg:#f07d66;
}
*{forced-color-adjust:none;box-sizing:border-box}
html,body{margin:0;height:100%}
body{background:var(--paper);color:var(--ink);font:14px/1.55 var(--body);
     -webkit-font-smoothing:antialiased}
button{font:inherit;color:inherit;background:none;border:none;cursor:pointer}
.shell{display:grid;grid-template-columns:212px minmax(0,1fr);min-height:100vh}
/* ---------- rail ---------- */
.rail{border-right:1px solid var(--line);padding:22px 14px 18px;display:flex;flex-direction:column;gap:22px;
      position:sticky;top:0;height:100vh}
.brand{display:flex;flex-direction:column;gap:2px;padding:0 10px}
.brand b{font:600 26px/1 var(--display);letter-spacing:.02em}
.brand span{font:10px/1.4 var(--mono);letter-spacing:.14em;text-transform:uppercase;color:var(--ink-3)}
nav{display:flex;flex-direction:column;gap:1px}
nav button{text-align:left;padding:8px 10px;border-radius:3px;font:500 11px/1 var(--mono);
  letter-spacing:.12em;text-transform:uppercase;color:var(--ink-2);display:flex;justify-content:space-between}
nav button:hover{color:var(--ink);background:var(--surface)}
nav button.on{background:var(--ink);color:var(--paper)}
nav button em{font-style:normal;opacity:.55;margin-left:10px}
.rail-foot{margin-top:auto;display:flex;flex-direction:column;gap:10px;padding:0 10px}
.status{font:10px/1.6 var(--mono);letter-spacing:.08em;text-transform:uppercase;color:var(--ink-3)}
.status i{display:inline-block;width:6px;height:6px;border-radius:50%;background:var(--ink-3);margin-right:6px;vertical-align:1px}
.status i.live{background:var(--pos)}
.status i.busy{background:var(--accent)}
.toggle{align-self:flex-start;border:1px solid var(--line-2);border-radius:3px;padding:5px 9px;
  font:500 10px/1 var(--mono);letter-spacing:.1em;text-transform:uppercase;color:var(--ink-2)}
.toggle:hover{border-color:var(--ink);color:var(--ink)}
/* ---------- main ---------- */
main{min-width:0}
.top{position:sticky;top:0;z-index:5;background:var(--surface);border-bottom:1px solid var(--line);
     padding:14px 30px;display:flex;align-items:center;justify-content:space-between;gap:12px 16px;flex-wrap:wrap}
.top>*{flex-shrink:0}
.top .date{white-space:nowrap}
.top .date{display:flex;align-items:baseline;gap:12px}
.top .date b{font:600 22px/1 var(--display);letter-spacing:.01em;font-variant-numeric:tabular-nums}
.top .date span{font:10px/1 var(--mono);letter-spacing:.12em;text-transform:uppercase;color:var(--ink-3)}
.pick{display:flex;align-items:center;gap:10px}
.pick label{font:10px/1 var(--mono);letter-spacing:.14em;text-transform:uppercase;color:var(--ink-3)}
select{appearance:none;-webkit-appearance:none;background:var(--surface);color:var(--ink);
  max-width:min(340px,56vw);text-overflow:ellipsis;
  border:1px solid var(--line-2);border-radius:3px;padding:6px 26px 6px 9px;font:500 12px/1.2 var(--body);
  cursor:pointer;background-image:linear-gradient(45deg,transparent 50%,var(--ink-3) 50%),linear-gradient(135deg,var(--ink-3) 50%,transparent 50%);
  background-position:calc(100% - 13px) 50%,calc(100% - 9px) 50%;background-size:4px 4px;background-repeat:no-repeat}
select:hover{border-color:var(--ink)}
.owner{font:11px/1 var(--mono);color:var(--ink-2);letter-spacing:.04em}
.actions{display:flex;gap:8px;align-items:center}
.btn{border:1px solid var(--line-2);border-radius:3px;padding:7px 12px;font:500 11px/1 var(--mono);
     letter-spacing:.1em;text-transform:uppercase;color:var(--ink-2);white-space:nowrap}
.btn:hover{border-color:var(--ink);color:var(--ink)}
.btn.primary{background:var(--ink);border-color:var(--ink);color:var(--paper)}
.btn.primary:hover{background:var(--accent);border-color:var(--accent);color:#fff}
.btn[disabled]{opacity:.45;cursor:progress}
.content{padding:24px 30px 70px;max-width:1240px}
.pane{display:none}
.pane.on{display:block}
.eyebrow{font:500 10px/1 var(--mono);letter-spacing:.16em;text-transform:uppercase;color:var(--ink-3);margin:26px 0 10px}
.eyebrow:first-child{margin-top:0}
h2{font:600 19px/1.2 var(--display);margin:0 0 12px;letter-spacing:.01em}
.ledger{display:grid;grid-template-columns:repeat(6,minmax(0,1fr));border-top:1px solid var(--line-2);
        border-bottom:1px solid var(--line-2)}
.ledger div{padding:14px 14px 12px;border-left:1px solid var(--line)}
.ledger div:first-child{border-left:none;padding-left:0}
.ledger span{display:block;font:10px/1 var(--mono);letter-spacing:.12em;text-transform:uppercase;color:var(--ink-3);margin-bottom:8px}
.ledger b{display:block;font:600 24px/1.05 var(--display);font-variant-numeric:tabular-nums}
.ledger small{display:block;font:10px/1.6 var(--mono);color:var(--ink-3);margin-top:4px}
.chart-wrap{position:relative;margin-top:6px}
canvas{display:block;width:100%;height:260px}
.tip{position:absolute;pointer-events:none;display:none;background:var(--ink);color:var(--paper);
  font:11px/1.5 var(--mono);padding:6px 8px;border-radius:3px;white-space:nowrap;transform:translate(-50%,-110%)}
.cols{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:34px;margin-top:6px}
.cols.wide{grid-template-columns:minmax(0,1.35fr) minmax(0,1fr)}
table{border-collapse:collapse;width:100%;font-size:13px}
th{font:500 10px/1 var(--mono);letter-spacing:.12em;text-transform:uppercase;color:var(--ink-3);
   text-align:right;padding:0 8px 7px;border-bottom:1px solid var(--line-2);white-space:nowrap}
td{padding:7px 8px;border-bottom:1px solid var(--line);text-align:right;white-space:nowrap;
   font-variant-numeric:tabular-nums}
th:first-child,td:first-child{text-align:left;padding-left:0}
td.name{font-weight:600;letter-spacing:.02em}
th:last-child,td:last-child{padding-right:0}
tbody tr:hover{background:var(--surface)}
.empty{padding:14px 0;color:var(--ink-3);font:12px var(--mono)}
.pos{color:var(--pos)} .neg{color:var(--neg)} .mut{color:var(--ink-3)}
.chip{display:inline-block;border:1px solid var(--line-2);border-radius:2px;padding:1px 5px;
  font:500 10px/1.4 var(--mono);letter-spacing:.06em;text-transform:uppercase;color:var(--ink-2)}
.bar{display:inline-block;vertical-align:middle;height:7px;background:var(--ink);opacity:.75;
     border-radius:1px;min-width:2px}
.bar.soft{opacity:.25}
.leg{font:11px var(--mono);color:var(--ink-2);letter-spacing:.02em}
pre{margin:0;background:var(--surface);border:1px solid var(--line);border-radius:4px;padding:12px 14px;
    font:12px/1.7 var(--mono);max-height:520px;overflow:auto;white-space:pre-wrap}
dl.params{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:0;margin:0;border-top:1px solid var(--line-2)}
dl.params div{padding:10px 14px;border-bottom:1px solid var(--line);border-left:1px solid var(--line)}
dl.params div:nth-child(3n+1){border-left:none;padding-left:0}
dl.params dt{font:10px/1 var(--mono);letter-spacing:.12em;text-transform:uppercase;color:var(--ink-3);margin-bottom:6px}
dl.params dd{margin:0;font:600 18px/1 var(--display);font-variant-numeric:tabular-nums}
.venues{display:flex;gap:18px;flex-wrap:wrap;font:11px var(--mono);color:var(--ink-2)}
.venues b{font-weight:600;color:var(--ink)}
.note{font:11px/1.6 var(--mono);color:var(--ink-3);margin-top:10px}
@media (max-width:760px){
  .pick{width:100%}
  #owner{display:none}
}
@media (max-width:1000px){
  .shell{grid-template-columns:1fr}
  .rail{position:static;height:auto;flex-direction:row;flex-wrap:wrap;align-items:center;border-right:none;border-bottom:1px solid var(--line);padding:12px 16px;gap:14px}
  .rail nav{flex-direction:row;flex-wrap:wrap}
  .rail-foot{flex-direction:row;margin:0}
  .ledger{grid-template-columns:repeat(3,minmax(0,1fr))}
  .ledger div:nth-child(4){border-left:none;padding-left:0}
  .cols,.cols.wide{grid-template-columns:1fr}
  .content{padding:18px 16px 50px}
  .top{padding:12px 16px}
  dl.params{grid-template-columns:repeat(2,minmax(0,1fr))}
  dl.params div:nth-child(3n+1){border-left:1px solid var(--line);padding-left:14px}
  dl.params div:nth-child(2n+1){border-left:none;padding-left:0}
}
</style>
</head>
<body>
<div class="shell">
  <aside class="rail">
    <div class="brand"><b>RWA</b><span>Funding Carry · Paper</span></div>
    <nav id="nav">
      <button data-p="overview" class="on">总览</button>
      <button data-p="compare">策略对比</button>
      <button data-p="signals">信号 <em id="n-sig"></em></button>
      <button data-p="positions">持仓 <em id="n-pos"></em></button>
      <button data-p="trades">成交</button>
      <button data-p="model">参数与优化</button>
      <button data-p="logs">日志</button>
    </nav>
    <div class="rail-foot">
      <div class="status"><i id="dot"></i><span id="status-text">载入…</span></div>
      <button class="toggle" id="theme">深色</button>
    </div>
  </aside>

  <main>
    <div class="top">
      <div class="pick">
        <label for="strat">策略</label>
        <select id="strat"></select>
        <span class="owner" id="owner"></span>
      </div>
      <div class="date"><b id="day">—</b><span id="day-meta"></span></div>
      <div class="actions">
        <button class="btn" id="refresh">刷新</button>
        <button class="btn primary" id="run">运行今日</button>
      </div>
    </div>

    <div class="content">
      <section class="pane on" id="p-overview">
        <div class="ledger" id="ledger"></div>
        <div class="eyebrow">净值曲线</div>
        <div class="chart-wrap"><canvas id="chart"></canvas><div class="tip" id="tip"></div></div>
        <div class="cols wide">
          <div>
            <div class="eyebrow">当前持仓</div>
            <table id="t-pos"></table>
          </div>
          <div>
            <div class="eyebrow">今日信号 Top 10</div>
            <table id="t-top"></table>
          </div>
        </div>
        <div class="eyebrow">今日覆盖</div>
        <div class="venues" id="venues"></div>
        <div class="note" id="note"></div>
      </section>

      <section class="pane" id="p-compare">
        <div class="eyebrow">每人的策略各跑一个模拟账户，日频公开行情，同一起点 100,000 美元</div>
        <h2>策略对比</h2>
        <table id="t-cmp"></table>
        <div class="note" id="cmp-note"></div>
      </section>

      <section class="pane" id="p-signals">
        <div class="eyebrow" id="sig-eyebrow">全部候选</div>
        <h2>跨所资金费差</h2>
        <table id="t-sig"></table>
        <div class="note">毛年化 = 空腿费率 × 日结算次数 减 多腿费率 × 日结算次数，再乘 365。成本 = 四条边的手续费加滑点，按最长持有天数摊薄。净年化小于开仓线不开仓。</div>
      </section>

      <section class="pane" id="p-positions">
        <div class="eyebrow">未平仓</div>
        <h2>持仓明细</h2>
        <table id="t-pos2"></table>
        <div class="eyebrow">已平仓（近 30 笔）</div>
        <table id="t-closed2"></table>
      </section>

      <section class="pane" id="p-trades">
        <div class="eyebrow">已平仓记录</div>
        <h2>成交与盈亏</h2>
        <table id="t-trades"></table>
      </section>

      <section class="pane" id="p-model">
        <div class="eyebrow">当前生效参数</div>
        <h2>参数</h2>
        <dl class="params" id="params"></dl>
        <div class="eyebrow">自优化一周一次，只有夏普提高 10% 以上才切换</div>
        <table id="t-opt"></table>
        <div class="eyebrow">运行记录</div>
        <table id="t-runs"></table>
      </section>

      <section class="pane" id="p-logs">
        <div class="eyebrow">最近 60 条</div>
        <h2>运行日志</h2>
        <pre id="logs"></pre>
      </section>
    </div>
  </main>
</div>

<script>
const $ = s => document.querySelector(s);
const fmt = (x, d=2) => x==null ? '—' : Number(x).toLocaleString('en-US',{minimumFractionDigits:d,maximumFractionDigits:d});
const pct = x => x==null ? '—' : (Number(x)*100).toFixed(2)+'%';
const signed = x => x==null ? '—' : (x>0?'+':'')+fmt(x);
const sgn = x => x>0 ? 'pos' : (x<0 ? 'neg' : '');
let STATE = null, PANE = 'overview';
let SID = localStorage.getItem('rwa-strategy') || '';

/* ---- theme ---- */
function setTheme(t){ document.documentElement.dataset.theme = t;
  $('#theme').textContent = t === 'dark' ? '浅色' : '深色'; localStorage.setItem('rwa-theme', t); }
setTheme(localStorage.getItem('rwa-theme') || (matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'));
$('#theme').onclick = () => setTheme(document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark');

/* ---- nav ---- */
document.querySelectorAll('#nav button').forEach(b => b.onclick = () => {
  PANE = b.dataset.p;
  document.querySelectorAll('#nav button').forEach(x => x.classList.toggle('on', x === b));
  document.querySelectorAll('.pane').forEach(p => p.classList.toggle('on', p.id === 'p-' + PANE));
});

function table(el, head, rows){
  const t = $(el);
  t.innerHTML = '<tr>' + head.map(h => '<th>' + h + '</th>').join('') + '</tr>' +
    (rows.length ? rows.map(r => '<tr>' + r.join('') + '</tr>').join('')
                 : '<tr><td colspan="' + head.length + '" class="empty">暂无数据</td></tr>');
}
const td = (v, c='') => '<td class="' + c + '">' + v + '</td>';

/* ---- chart ---- */
function drawNav(nav){
  const c = $('#chart'), g = c.getContext('2d'), dpr = devicePixelRatio || 1;
  const W = c.clientWidth, H = 260;
  if (c.width !== W * dpr) { c.width = W * dpr; c.height = H * dpr; }
  g.setTransform(dpr,0,0,dpr,0,0); g.clearRect(0,0,W,H);
  const css = getComputedStyle(document.documentElement);
  const col = n => css.getPropertyValue(n).trim();
  const padL = 58, padR = 16, padT = 14, padB = 26;
  if (nav.length < 2) {
    g.fillStyle = col('--ink-3'); g.font = '12px ' + col('--mono');
    g.fillText('至少跑两天才有曲线。点右上角“运行今日”记一天。', padL, H/2);
    return;
  }
  const ys = nav.map(n => n.nav), lo = Math.min(...ys), hi = Math.max(...ys);
  const span = (hi - lo) || Math.abs(hi) * 0.01 || 1;
  const y0 = lo - span * 0.08, y1 = hi + span * 0.08;
  const X = i => padL + (W - padL - padR) * i / (nav.length - 1);
  const Y = v => padT + (H - padT - padB) * (1 - (v - y0) / (y1 - y0));
  g.lineWidth = 1; g.strokeStyle = col('--line'); g.fillStyle = col('--ink-3');
  g.font = '10px ' + col('--mono');
  for (let k = 0; k <= 3; k++) {
    const v = y0 + (y1 - y0) * k / 3, y = Y(v);
    g.beginPath(); g.moveTo(padL, y); g.lineTo(W - padR, y); g.stroke();
    g.fillText(fmt(v, 0), 4, y + 3);
  }
  // capital baseline
  const cap = STATE.summary.capital;
  if (cap >= y0 && cap <= y1) {
    g.setLineDash([3,4]); g.strokeStyle = col('--line-2');
    g.beginPath(); g.moveTo(padL, Y(cap)); g.lineTo(W - padR, Y(cap)); g.stroke(); g.setLineDash([]);
    g.fillStyle = col('--ink-3'); g.fillText('本金', W - padR - 30, Y(cap) - 4);
  }
  // area fill (flat, low alpha) + line
  g.beginPath(); nav.forEach((n,i) => i ? g.lineTo(X(i), Y(n.nav)) : g.moveTo(X(i), Y(n.nav)));
  g.lineTo(X(nav.length-1), H - padB); g.lineTo(X(0), H - padB); g.closePath();
  g.fillStyle = col('--ink'); g.globalAlpha = 0.05; g.fill(); g.globalAlpha = 1;
  g.beginPath(); nav.forEach((n,i) => i ? g.lineTo(X(i), Y(n.nav)) : g.moveTo(X(i), Y(n.nav)));
  g.lineWidth = 1.6; g.strokeStyle = col('--ink'); g.stroke();
  // last point
  const lx = X(nav.length - 1), ly = Y(nav[nav.length - 1].nav);
  g.beginPath(); g.arc(lx, ly, 3.2, 0, Math.PI * 2); g.fillStyle = col('--ink'); g.fill();
  // x labels: first, mid, last
  g.fillStyle = col('--ink-3');
  [[0,'left'],[Math.floor((nav.length-1)/2),'center'],[nav.length-1,'right']].forEach(([i,a]) => {
    g.textAlign = a === 'right' ? 'right' : (a === 'center' ? 'center' : 'left');
    g.fillText(String(nav[i].day).slice(5), X(i), H - 8);
  });
  g.textAlign = 'left';
  c._map = {X, Y, nav, W, H, padL, padR};
}
$('#chart').addEventListener('mousemove', e => {
  const c = $('#chart'), m = c._map; if (!m) return;
  const r = c.getBoundingClientRect(), x = e.clientX - r.left;
  const i = Math.max(0, Math.min(m.nav.length - 1, Math.round((x - m.padL) / (m.W - m.padL - m.padR) * (m.nav.length - 1))));
  const n = m.nav[i], tip = $('#tip');
  tip.style.display = 'block'; tip.style.left = m.X(i) + 'px'; tip.style.top = m.Y(n.nav) + 'px';
  tip.textContent = n.day + '  ' + fmt(n.nav) + '  ' + signed(n.nav - STATE.summary.capital);
});
$('#chart').addEventListener('mouseleave', () => { $('#tip').style.display = 'none'; });

/* ---- render ---- */
function legHtml(l, s){ return '<span class="leg">' + l + '</span> <span class="leg mut">/</span> <span class="leg">' + s + '</span>'; }
function ageOf(entryDay, day){ return entryDay && day ? Math.round((new Date(day) - new Date(entryDay)) / 86400000) : null; }

function render(s){
  STATE = s; const m = s.summary;
  const st = s.strategy || {owner:'', title:''};
  $('#owner').textContent = st.title || '';
  const sel = $('#strat');
  const opts = s.strategy_options || [];
  if (sel.options.length !== opts.length) {
    sel.innerHTML = opts.map(o => '<option value="' + o.id + '">' + o.owner + '</option>').join('');
  }
  if (sel.value !== (s.strategy_id || '')) sel.value = s.strategy_id || '';
  table('#t-cmp', ['策略', '负责人', '口径', '数据日', '天数', '净值', '累计收益', '持仓', '可开 / 候选', '状态'],
    opts.map(o => [
      td('<span class="name">' + o.title + '</span><br><span class="leg mut">' + o.id + '</span>'),
      td('<span class="leg">' + o.owner + '</span>'),
      td('<span class="leg mut">' + (o.daily_approx ? '日频近似' : '原文') + '</span>'),
      td(o.day || '—'), td(o.days || 0), td(fmt(o.nav)),
      td(o.return_pct == null ? '—' : '<span class="' + sgn(o.return_pct) + '">' + (o.return_pct>=0?'+':'') + fmt(o.return_pct) + '%</span>'),
      td(o.positions || 0), td((o.signals_pass || 0) + ' / ' + (o.candidates || 0)),
      td('<span class="chip">' + o.status + '</span>')
    ]));
  $('#cmp-note').textContent = '点击任意一行或顶部下拉框切换要看的账户。各策略参数（开仓线、持有上限、费率、单仓比例）在“参数与优化”里。';
  document.querySelectorAll('#t-cmp tr').forEach((tr, i) => {
    if (i === 0 || !opts[i - 1]) return;
    tr.style.cursor = 'pointer';
    tr.onclick = () => { SID = opts[i - 1].id; localStorage.setItem('rwa-strategy', SID);
      $('#strat').value = SID; load(); };
  });
  $('#day').textContent = m.day || '—';
  $('#day-meta').textContent = (s.venues_today || []).length + ' 个场所 · 记录 ' + m.days_recorded + ' 天 · 纸面';
  $('#n-sig').textContent = m.candidates_today || '';
  $('#n-pos').textContent = m.configured_positions || '';

  const job = s.job || {};
  const run = (s.runs || [])[0] || {};
  const dot = $('#dot');
  dot.className = job.running ? 'busy' : (run.status === 'ok' ? 'live' : '');
  $('#status-text').textContent = job.running ? '正在运行…'
    : (run.status === 'ok' ? '上次运行 ' + (run.started_at || '').slice(5,16).replace('T',' ') + ' UTC' : '尚无运行记录');

  // ledger
  const exp = m.gross_exposure || 0, cap = m.capital || 1;
  $('#ledger').innerHTML = [
    ['净值 USD', fmt(m.nav), '今日 ' + signed(m.daily_pnl)],
    ['累计收益', (m.return_pct>=0?'+':'') + fmt(m.return_pct) + '%', '本金 ' + fmt(cap,0)],
    ['现金 USD', fmt(m.cash), '未用资金'],
    ['浮动盈亏', signed(m.unrealized), '两条腿盯市'],
    ['总敞口', fmt(exp,0), fmt(exp/cap*100,1) + '% 本金'],
    ['最大回撤', fmt(m.max_drawdown_pct) + '%', m.configured_positions + ' 个持仓']
  ].map(([k,v,sub]) => '<div><span>' + k + '</span><b>' + v + '</b><small>' + sub + '</small></div>').join('');

  drawNav(s.nav || []);

  const posRows = (s.positions || []).map(p => [
    td('<span class="name">' + p.underlying + '</span>'),
    td(legHtml(p.long_venue, p.short_venue)),
    td(fmt(p.notional, 0)),
    td(String(ageOf(p.entry_day, m.day)) + ' 天', 'mut'),
    td('<span class="' + sgn(p.funding_accrued) + '">' + signed(p.funding_accrued) + '</span>'),
    td('<span class="' + sgn(p.price_pnl) + '">' + signed(p.price_pnl) + '</span>')
  ]);
  const PHEAD = ['标的', '多腿 / 空腿', '名义 USD', '持有', '累计资金费', '浮动盈亏'];
  table('#t-pos', PHEAD, posRows); table('#t-pos2', PHEAD.concat([]), posRows);

  const maxNet = Math.max(0.0001, ...(s.candidates || []).map(c => c.net_apr));
  const candRow = c => [
    td('<span class="name">' + c.underlying + '</span>'),
    td(legHtml(c.long_venue, c.short_venue)),
    td(pct(c.gross_apr)),
    td(pct(c.cost_apr), 'mut'),
    td('<span class="bar" style="width:' + Math.max(2, 54 * c.net_apr / maxNet) + 'px"></span> ' + pct(c.net_apr)),
    td(fmt(c.basis_bp, 1) + ' bp', 'mut')
  ];
  const CHEAD = ['标的', '多腿 / 空腿', '毛利年化', '成本', '净年化', '基差'];
  const CH2 = CHEAD.concat(['可开']);
  const candRow2 = c => candRow(c).concat([td(c.pass_entry ? '<span class="chip">是</span>' : '<span class="mut">—</span>')]);
  table('#t-top', CH2, (s.candidates || []).slice(0, 10).map(candRow2));
  table('#t-sig', CH2, (s.candidates || []).map(candRow2));

  const closedRow = p => [
    td('<span class="name">' + p.underlying + '</span>'),
    td(legHtml(p.long_venue, p.short_venue)),
    td(fmt(p.notional, 0)),
    td(String(p.entry_day || '').slice(5)),
    td(String(p.exit_day || '').slice(5)),
    td('<span class="chip">' + (p.close_reason || '') + '</span>'),
    td('<span class="' + sgn(p.realized_pnl) + '">' + signed(p.realized_pnl) + '</span>')
  ];
  const KHEAD = ['标的', '多腿 / 空腿', '名义 USD', '建仓', '平仓', '原因', '已实现'];
  table('#t-trades', KHEAD, (s.closed_positions || []).map(closedRow));
  table('#t-closed2', KHEAD, (s.closed_positions || []).map(closedRow));

  // params
  const p = s.params || {};
  const sp = s.strategy_params || {};
  const P = [
    ['策略', (s.strategy && s.strategy.owner) ? s.strategy.owner + ' · ' + s.strategy.title : '—'],
    ['开仓口径', sp.entry_filter || '—'],
    ['排序依据', sp.rank_by || '—'],
    ['本金 USD', fmt(p.capital_usd, 0)],
    ['开仓线 净年化', pct(p.open_threshold_apr)],
    ['平仓线 净年化', pct(p.close_threshold_apr)],
    ['最大持仓', p.max_positions],
    ['最长持有', p.max_hold_days == null ? '不设到期' : (p.max_hold_days + ' 天')],
    ['单仓比例', pct(p.position_pct)],
    ['单所上限', pct(p.max_venue_pct)],
    ['手续费 单边', p.fee_bp + ' bp'],
    ['滑点 单边', p.slippage_bp + ' bp']
  ];
  $('#params').innerHTML = P.map(([k,v]) => '<div><dt>' + k + '</dt><dd>' + v + '</dd></div>').join('');

  table('#t-opt', ['日期', '采纳', '当前夏普', '最优夏普', '新参数'],
    (s.optimize_log || []).map(o => [td(o.day), td(o.adopted ? '<span class="chip">已采纳</span>' : '<span class="mut">保留</span>'),
      td(fmt(o.metric)), td(fmt(o.best_metric)), td('<span class="leg">' + (o.chosen || '') + '</span>')]));
  table('#t-runs', ['日期', '状态', '开始 UTC', '备注'],
    (s.runs || []).map(r => [td(r.day), td(r.status === 'ok' ? '<span class="chip">成功</span>' : '<span class="chip">' + r.status + '</span>'),
      td('<span class="leg">' + String(r.started_at || '').slice(5,19).replace('T',' ') + '</span>'), td('<span class="mut">' + (r.note || '') + '</span>')]));

  $('#venues').innerHTML = (s.venues_today || []).map(v => '<span>' + v.venue + ' <b>' + v.n + '</b> 行</span>').join('') || '<span class="mut">—</span>';
  $('#note').textContent = '净年化按最长持有 ' + p.max_hold_days + ' 天摊薄往返成本；资金费按当日费率线性折算。纸面账户，不下真实订单。';
  $('#sig-eyebrow').textContent = '数据日 ' + (m.day || '—') + ' · ' + (s.candidates || []).length + ' 个候选';
  $('#logs').textContent = (s.logs || []).map(l => l.day + ' [' + l.level + '] ' + l.msg).join('\n') || '暂无日志';
}

async function load(){
  try {
    const r = await fetch('/api/state' + (SID ? '?strategy=' + encodeURIComponent(SID) : ''), {cache: 'no-store'});
    const s = await r.json();
    if (s.strategy_id && s.strategy_id !== SID) { SID = s.strategy_id; localStorage.setItem('rwa-strategy', SID); }
    render(s);
  } catch (e) { $('#status-text').textContent = '读取失败：' + e; }
}

$('#strat').onchange = e => {
  SID = e.target.value; localStorage.setItem('rwa-strategy', SID); load();
};

$('#refresh').onclick = load;
$('#run').onclick = async () => {
  const b = $('#run'); b.disabled = true; b.textContent = '运行中…';
  try {
    const r = await fetch('/api/run' + (SID ? '?strategy=' + encodeURIComponent(SID) : ''), {method: 'POST'});
    const j = await r.json();
    if (!j.started) { alert(j.reason || '未启动'); }
  } catch (e) { alert('请求失败：' + e); }
  const t0 = Date.now();
  const timer = setInterval(async () => {
    await load();
    const busy = STATE && STATE.job && STATE.job.running;
    if (!busy || Date.now() - t0 > 180000) {
      clearInterval(timer); b.disabled = false; b.textContent = '运行今日'; await load();
    }
  }, 4000);
};

load(); setInterval(load, 30000);
</script>
</body>
</html>
"""


def _start_run(db_path: str | Path, config_path: str | Path | None, sid: str | None = None):
    """后台线程跑一次 run_day；同一时间只允许一个。"""
    if not _RUN_LOCK.acquire(blocking=False):
        return {"started": False, "reason": "已有一次运行在进行，稍等"}
    _RUN_STATE.update(running=True, started=None, result=None)

    def job():
        try:
            cfg = load_config(config_path)
            if sid:
                cfg = strategies.strategy_cfg(cfg, sid)
            st = Store(db_path)
            try:
                _RUN_STATE["result"] = run_day(cfg, st)
            finally:
                st.close()
        except Exception as e:  # 不让线程里的异常吞掉
            _RUN_STATE["result"] = {"status": "error", "error": f"{type(e).__name__}: {e}"}
        finally:
            _RUN_STATE["running"] = False
            _RUN_LOCK.release()

    threading.Thread(target=job, daemon=True).start()
    return {"started": True}


def make_handler(db_path: str | Path, cfg: dict, config_path: str | Path | None = None,
                 data_dir: str | Path | None = None):
    data_dir = data_dir or strategies.data_dir()
    default_sid = "ma_netcarry" if "ma_netcarry" in strategies.STRATEGIES else strategies.ORDER[0]

    class H(BaseHTTPRequestHandler):
        def _send(self, code: int, body: bytes, ctype: str):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802
            u = urlparse(self.path)
            path = u.path
            q = parse_qs(u.query)
            sid = (q.get("strategy") or [default_sid])[0]
            if path in ("/", "/index.html"):
                self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
            elif path == "/api/state":
                body = json.dumps(build_multi_state(data_dir, cfg, sid),
                                  ensure_ascii=False, default=str).encode("utf-8")
                self._send(200, body, "application/json; charset=utf-8")
            else:
                self.send_error(404)

        def do_POST(self):  # noqa: N802
            u = urlparse(self.path)
            q = parse_qs(u.query)
            sid = (q.get("strategy") or [default_sid])[0]
            if u.path == "/api/run":
                target = strategies.db_path(sid, data_dir) if sid in strategies.STRATEGIES else db_path
                body = json.dumps(_start_run(target, config_path, sid),
                                  ensure_ascii=False).encode("utf-8")
                self._send(200, body, "application/json; charset=utf-8")
            else:
                self.send_error(404)

        def log_message(self, *a):  # 静默访问日志
            return

    return H


def serve(db_path: str | Path, port: int = 8788, host: str = "127.0.0.1",
          config_path: str | Path | None = None, data_dir: str | Path | None = None):
    cfg = load_config(config_path)
    data_dir = data_dir or strategies.data_dir()
    httpd = ThreadingHTTPServer((host, port),
                                make_handler(db_path, cfg, config_path, data_dir))
    print(f"dashboard: http://{host}:{port}/  (db={db_path})")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
