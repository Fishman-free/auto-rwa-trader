"""可视化看板：标准库 http.server + 单页 HTML（无外部依赖、无 CDN）。

启动：python scripts/serve_dashboard.py --db data/trader.db --port 8788
打开：http://127.0.0.1:8788/
"""
from __future__ import annotations

import json
import threading
import time
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import strategies, realtime, prospective, resident
from .risk import reduction_plan
from .engine import active_params, entry_ok, load_config, run_day, review_due
from .store import Store

_RUN_LOCK = threading.Lock()
_RUN_STATE = {"running": False, "started": None, "result": None}


def build_state(db_path: str | Path, cfg: dict) -> dict:
    st = Store(db_path)
    try:
        cfg = active_params(cfg, st)
        st.db.execute('BEGIN')
        nav = st.nav_series(-1)
        last = nav[-1] if nav else None
        prev = nav[-2] if len(nav) > 1 else None
        interval = (date.fromisoformat(last['day']) - date.fromisoformat(prev['day'])).days if last and prev else None
        peak, dd = cfg['capital_usd'], 0.
        for n in nav:
            peak = max(peak, n['nav'])
            dd = max(dd, 1 - n['nav'] / peak)
        pos = [dict(r) for r in st.q(
            "SELECT * FROM positions WHERE status='open' ORDER BY id DESC")]
        closed = [dict(r) for r in st.q(
            "SELECT * FROM positions WHERE status='closed' ORDER BY exit_day DESC, id DESC LIMIT 30")]
        day = last["day"] if last else None
        cands = [dict(r) for r in st.q(
            "SELECT * FROM candidates WHERE day=? ORDER BY net_apr DESC LIMIT 60", (day,))] if day else []
        reducing = bool(reduction_plan(cfg, pos))
        for c in cands:
            c["pass_entry"] = bool(not reducing and review_due(cfg, st, day) and entry_ok(c, cfg))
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
                "daily_pnl": last['nav'] - prev['nav'] if last and prev and interval == 1 else None,
                "settlement_interval_days": interval,
                "max_drawdown_pct": dd * 100.0,
                "days_recorded": len(nav),
                "candidate_days": st.q('SELECT COUNT(DISTINCT day) FROM candidates')[0][0],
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
            "fills": [dict(x) for x in st.q('SELECT f.*,p.underlying FROM fills f JOIN positions p ON p.id=f.position_id ORDER BY f.rowid DESC LIMIT 80')],
            "closed_positions": closed,
            "candidates": cands,
            "optimize_log": opt,
            "optimizer": prospective.status(st) if not cfg.get("optimize_locked") else None,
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
               positions=sm["configured_positions"], days=sm["days_recorded"], max_drawdown_pct=sm['max_drawdown_pct'],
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
    for item in [state['strategy'], *state['strategy_options']]:
        item.pop('owner', None)
    state["strategy_params"] = {k: cfg[k] for k in (
        "entry_filter", "rank_by", "open_threshold_apr", "close_threshold_apr",
        "max_positions", "max_hold_days", "position_pct", "max_venue_pct",
        "fee_bp", "slippage_bp", "review_days", "fixed_term", "incremental") if k in cfg}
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
  width:510px;max-width:calc(100vw - 85px);text-overflow:ellipsis;
  border:1px solid var(--line-2);border-radius:3px;padding:6px 26px 6px 9px;font:500 12px/1.2 var(--body);
  cursor:pointer;background-image:linear-gradient(45deg,transparent 50%,var(--ink-3) 50%),linear-gradient(135deg,var(--ink-3) 50%,transparent 50%);
  background-position:calc(100% - 13px) 50%,calc(100% - 9px) 50%;background-size:4px 4px;background-repeat:no-repeat}
select:hover{border-color:var(--ink)}
#search-ref{background:var(--surface);color:var(--ink);border:1px solid var(--line-2);font:14px var(--body);padding:8px;width:min(100%,350px)}
#ref-count{color:var(--ink-2);margin-left:10px;font:12px var(--mono)}
#library .research{border-bottom:1px solid var(--line);padding:7px 0;line-height:1.7}
#live{color:var(--ink-2);font:12px/1.7 var(--mono);margin-bottom:12px}
#rules{padding:14px 0 18px;border-bottom:1px solid var(--line-2);margin-bottom:20px;line-height:1.8}
#rules p{margin:5px 0;font-size:14px}
#strategy-name span,.research summary span{display:inline-block;margin-right:14px;white-space:nowrap}
@media (min-width:1220px){.research summary span:first-child{min-width:278px}.research summary span:nth-child(2){min-width:100px}}
summary{cursor:pointer;color:var(--accent);padding:4px 0}
.research{font-size:13px;overflow-wrap:anywhere;margin:5px 0}
.research small{color:var(--ink-2);display:block}
.scroll{max-width:100%;overflow-x:auto;padding-top:5px}
#t-cmp tr.selected{background:var(--surface);color:var(--accent)}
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
  .ledger b{font-size:17px}
  .top .date{flex-wrap:wrap}
  .top{position:static}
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
      <button data-p="research">研究账户库</button>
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

      </div>
      <div class="date"><b id="day">—</b><span id="day-meta"></span></div>
      <div class="actions">
        <button class="btn" id="refresh">刷新</button>
        <button class="btn primary" id="run">运行今日</button>
      </div>
    </div>

    <div class="content">
      <div id="live">正在连接公开行情…</div>
      <div id="rules"><strong id="strategy-name"></strong><p id="strategy-rule"></p>
        <div id="strategy-source" class="leg"></div><div id="references"></div>
      </div>
      <section class="pane on" id="p-overview">
        <div class="ledger" id="ledger"></div>
        <div class="eyebrow">累计盈亏拆分 · 美元</div>
        <div class="scroll"><table id="attribution"></table></div>
        <div class="note" id="slippage"></div>
        <div class="note" id="concentration"></div>
        <div class="note" id="screen"></div>
        <div class="eyebrow">实时持仓 · 盘口中价估值（美元）</div>
        <div class="scroll"><table id="t-pos"></table></div>
        <div class="eyebrow">实时信号 · 前 10 项</div>
        <div class="scroll"><table id="t-top"></table></div>
        <div class="eyebrow">每日结算净值 · 不含盘中浮动</div>
        <div class="chart-wrap"><canvas id="chart"></canvas><div class="tip" id="tip"></div></div>
        <div class="eyebrow">实时覆盖 · 有效费率与盘口 / 订阅合约</div>
        <div class="venues" id="venues"></div>
        <div class="note" id="note"></div>
      </section>

      <section class="pane" id="p-compare">
        <h2>独立模拟账户 · 同一时刻估值</h2>
        <div class="scroll"><table id="t-cmp"></table></div>
        <div class="note" id="cmp-note"></div>
        <div class="eyebrow">周报原账户 · 不计入模拟仓</div>
        <div id="all-research"></div>
      </section>

      <section class="pane" id="p-research">
        <h2>研究账户库</h2>
        <p class="note">2026-07-02 至 09-29 · 90 天 UTC。历史净利润含闲钱利息，按原始本金计算。不同资金档、模型和成本情景分别列示；这些记录不代表已运行的模拟策略数。点击查看方法和来源。</p>
        <input id="search-ref" type="search" placeholder="输入账户编号或规则，如 CR_10M" aria-label="检索研究账户"><span id="ref-count"></span>
        <div id="library"></div>
      </section>

      <section class="pane" id="p-signals">
        <div class="eyebrow" id="sig-eyebrow">全部候选</div>
        <h2>跨所资金费差</h2>
        <div class="scroll"><table id="t-sig"></table></div>
        <div class="note">日费率按各自结算次数折算。估计净年化按策略预设成本摊销，不是实际收益率。入选只表示通过信号筛选，成交还需满足限仓和双腿深度；滑点为两腿各自相对盘口中价的基点数之和。</div>
        <div class="eyebrow">各所合约 · 公开费率</div>
        <div class="scroll"><table id="t-quotes"></table></div>
      </section>

      <section class="pane" id="p-positions">
        <div class="eyebrow">未平仓</div>
        <h2>持仓明细</h2>
        <div class="scroll"><table id="t-pos2"></table></div>
        <div class="eyebrow">已平仓（近 30 笔）</div>
        <div class="scroll"><table id="t-closed2"></table></div>
      </section>

      <section class="pane" id="p-trades">
        <h2>逐腿成交 · 近 80 条</h2>
        <div class="scroll"><table id="t-fills"></table></div>
        <div class="note">旧账按原入场价拆腿，单腿费用含原固定滑点；新盘口成交的滑点已计入成交均价，费用仅含手续费。</div>
        <div class="eyebrow">已平仓记录</div>
        <div class="scroll"><table id="t-trades"></table></div>
      </section>

      <section class="pane" id="p-model">
        <div class="eyebrow">当前生效参数</div>
        <h2>参数</h2>
        <dl class="params" id="params"></dl>
        <div class="eyebrow" id="opt-note"></div>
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
  if (PANE === 'overview' && STATE) drawNav(STATE.nav);
  if (PANE === 'research') loadResearch();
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
const percent = v => v == null ? '—' : fmt(v,4)+'%';
const label = s => s.code+' · '+s.title;
let FRAME = null;
function research(r){
  const capital=r.capital===1e8?'1 亿美元':fmt(r.capital/10000,0)+' 万美元';
  return `<details class="research"><summary><span>${label(r)}</span><span>${capital}</span><span>90 天收益 ${percent(r.return_pct)}</span><span>简单年化 ${percent(r.annual_pct)}</span><span>${r.dd_label} ${percent(r.dd_pct)}</span><span>净利润 $${fmt(r.profit)}</span><span>${r.status||''}</span></summary>${r.rule}<small>${r.period} · ${r.source}</small></details>`;
}

let archive;
function filterResearch(){
  if(!archive) return;
  const term=$('#search-ref').value.trim().toLowerCase();
  const matches=archive.filter(r=>[r.code,r.title,r.rule,r.source].join(' ').toLowerCase().includes(term));
  $('#ref-count').textContent=`${matches.length} / ${archive.length} 个研究账户`;
  $('#library').innerHTML=matches.map(research).join('') || '没有匹配的账户';
}
$('#search-ref').oninput=filterResearch;
async function loadResearch(){
  if(archive) return;
  try {
    const r=await fetch('/api/research'); if(!r.ok) throw Error();
    archive=await r.json();filterResearch();
  } catch { $('#ref-count').textContent='研究库暂不可用，重新进入以重试'; }
}

function render(s){
  STATE = s; const m = s.summary;
  const st = s.strategy;
  $('#strategy-name').innerHTML = `<span>${label(st)}</span><span>模拟累计收益 ${percent(m.day ? m.return_pct : null)}</span><span>日末最大回撤 ${percent(m.day ? m.max_drawdown_pct : null)}</span>`;
  $('#strategy-rule').textContent = st.note;
  $('#strategy-source').textContent = st.source+(st.references.length?'　历史回测含闲钱利息，本机模拟不计闲钱利息。点击查看规则和来源。':'　本机模拟不计闲钱利息。');
  if ($('#references').dataset.sid !== s.strategy_id) {
    $('#references').innerHTML = st.references.map(research).join('');
    $('#references').dataset.sid = s.strategy_id;
  }
  const sel = $('#strat');
  const opts = s.strategy_options || [];
  if (!$('#all-research').children.length) $('#all-research').innerHTML = [...new Map(opts.flatMap(o=>o.references).map(r=>[r.code,r])).values()].map(research).join('');
  opts.forEach((o,i) => {
    const op = sel.options[i] || sel.appendChild(new Option('',o.id));
    const r=o.benchmark;
    const stats=r?`历史90天 ${percent(r.return_pct)} / ${r.dd_label} ${percent(r.dd_pct)}`:'无同版回测 · 模拟收益 '+percent(o.return_pct)+' / 回撤 '+percent(o.max_drawdown_pct);
    op.textContent = (innerWidth<510?o.code:label(o))+'　'+stats;
    op.title = o.note;
  });
  if (sel.value !== (s.strategy_id || '')) sel.value = s.strategy_id || '';
  table('#t-cmp', ['编号与策略','实时净值','累计净盈亏','累计收益率','结算净值','结算收益','日末最大回撤','持仓','结算日'],
    opts.map(o => [
      td(label(o)), td('—'),td('—'),td('—'),td(fmt(o.nav)),td(percent(o.return_pct)),
      td(percent(o.max_drawdown_pct)),td(o.positions),td(o.day || '—')
    ]));
  $('#cmp-note').textContent = '累计净盈亏从各账户起始本金计算，起始日可能不同。点击行查看规则。日末回撤按结算净值计算。中价估值不含未结资金费和退出成本。';
  document.querySelectorAll('#t-cmp tr').forEach((tr, i) => {
    if (i === 0 || !opts[i - 1]) return;
    tr.style.cursor = 'pointer';
    tr.classList.toggle('selected',opts[i-1].id === SID);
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

  drawNav(s.nav || []);
  table('#t-fills',['日期','标的','仓位','方向','腿','交易所','名义 USD','成交价','费用 USD'],s.fills.map(f=>[
    td(f.day),td(f.underlying),td(f.position_id),td(f.side==='open'?'开仓':'平仓'),td(({long:'多',short:'空'})[f.leg]||'旧账合计'),td(f.venue),td(fmt(f.notional)),td(fmt(f.mark,5)),td(fmt(f.fee,4))]));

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
    ['策略', label(st)],
    ['开仓口径', ({net:'净费差',gross:'毛费差',persistent:'持续同向',weak_week:'弱周费差',two_weeks:'两周同向且覆盖成本',guarded:'持续费差、价差与成本复核'})[sp.entry_filter]],
    ['排序依据', ({net_apr:'净年化',gross_apr:'毛年化',weak_week:'弱周年化'})[sp.rank_by]],
    ['本金 USD', fmt(p.capital_usd, 0)],
    ['开仓线 年化', pct(p.open_threshold_apr)],
    [sp.entry_filter==='guarded'?'原腿毛费差年化下限':'平仓线 净年化', sp.fixed_term?'到期退出':sp.incremental?'弱周年化 ≤ 3.85%':pct(p.close_threshold_apr)],
    ['决策周期', (sp.review_days||1)+' 天'],
    ['最大持仓', p.max_positions],
    ['最长持有', p.max_hold_days == null ? '不设到期' : (p.max_hold_days + ' 天')],
    ['单仓比例', pct(p.position_pct)],
    ['单所上限', pct(p.max_venue_pct)],
    ['手续费 单边', p.fee_bp + ' bp'],
    ['筛选用单边滑点', p.slippage_bp + ' bp']
  ];
  $('#params').innerHTML = P.map(([k,v]) => '<div><dt>' + k + '</dt><dd>' + v + '</dd></div>').join('');

  table('#t-opt', ['日期', '采纳', '当前夏普', '最优夏普', '新参数'],
    (s.optimize_log || []).map(o => [td(o.day), td(o.adopted ? '<span class="chip">已采纳</span>' : '<span class="mut">保留</span>'),
      td(fmt(o.metric)), td(fmt(o.best_metric)), td('<span class="leg">' + (o.chosen || '') + '</span>')]));
  table('#t-runs', ['日期', '状态', '开始 UTC', '备注'],
    (s.runs || []).map(r => [td(r.day), td(r.status === 'ok' ? '<span class="chip">成功</span>' : '<span class="chip">' + r.status + '</span>'),
      td('<span class="leg">' + String(r.started_at || '').slice(5,19).replace('T',' ') + '</span>'), td('<span class="mut">' + (r.note || '') + '</span>')]));

  const op=s.optimizer, ev=op?.rule_stats;
  const daemon=s.resident?.enabled?`常驻 · ${s.resident.status} · ${s.resident.heartbeat||''}`:'手动模式';
  $('#opt-note').textContent = daemon + ' ｜ ' + (op ?
    `候选日 ${m.candidate_days}（含缺口前） · 累计 N=${op.n} · ${op.phase==='sealed'?'冻结至 '+op.end:'等待连续窗口内 21 个候选日'} · 样本外 ${op.oos_days} 天` +
    (ev?` · 候选回放 DSR ${ev.dsr?.toFixed(4)??'—'} · 夏普 ${fmt(ev.sharpe)} · 95% CI ${ev.sharpe_ci?.map(x=>fmt(x)).join(' ~ ')??'—'} · 日差 95% CI ${ev.delta_ci.map(x=>pct(x)).join(' ~ ')}`:'') + (op.deployed?` · 已执行模拟盘夏普 ${fmt(op.deployed.sharpe)} · 95% CI ${op.deployed.sharpe_ci?.map(x=>fmt(x)).join(' ~ ')??'—'}`:'') : '固定参数对照');
  $('#note').textContent = '仅模拟交易。每秒估值，按日结算；盘中估值不含下次资金费和退出成本。盘口超 15 秒或费率超 150 秒剔除。';
  showFrame(FRAME?.strategy_id === SID && Date.now()/1000-FRAME.asof<4 ? FRAME : null);
  $('#logs').textContent = (s.logs || []).map(l => l.day + ' [' + l.level + '] ' + l.msg).join('\n') || '暂无日志';
}

function showFrame(frame){
  const a=frame?.account, m=STATE.summary, status=Object.entries(frame?.status || {});
  const q=frame?.quotes || [], sig=a?.signals || [];
  $('#live').textContent=frame ? new Date(frame.asof*1000).toLocaleTimeString('zh-CN',{hour12:false})+
    `　WebSocket ${status.filter(([,v])=>v.ws).length}/${status.length} 所　有效合约 ${q.length}　`+
    `估值 ${Object.values(frame.comparison).filter(x=>x.nav!=null).length}/${STATE.strategy_options.length} 户　`+
    (a.nav==null?'持仓报价不完整或未结算，暂停估值':frame.ready?'每秒估值 · 日频模拟':'行情预热或部分缺失，暂缓结算') : '行情未就绪或连接中断，暂停估值';
  $('#venues').textContent=status.map(([v,x])=>`${v} 报价 ${x.rows}/${x.targets} · 深度 ${x.books} ${x.error||''}`).join('　');
  const attr=a?.attribution, pnl=x=>td(signed(x),sgn(x));
  table('#attribution',['已记资金费','已平仓价差','已扣费用','持仓价差浮盈亏','累计净盈亏'],
    [[pnl(attr?.funding),pnl(attr?.closed_basis),pnl(attr?(-attr.fees || 0):null),pnl(a?.unrealized),pnl(attr?.net)]]);
  $('#slippage').textContent=!attr?'':!attr.total_fills?'暂无成交。':
    `可核算滑点 ${fmt(attr.slippage_usd)} 美元（有盘口记录 ${attr.priced_fills}/${attr.total_fills} 笔）。已计入成交价，不再扣减。`;
  $('#concentration').textContent=!attr?'':(attr.best_symbol?`剔除最大已平仓盈利 ${attr.best_symbol}（${signed(attr.best_profit)}）后：${signed(attr.without_best)}。`:'暂无已平仓盈利样本。')+
    '资金费含快照估算；净盈亏未计未结资金费及未来平仓成本。';
  const counts=a?.screen||{}, reasons={volume:'成交额不足',history:'费率缺日',direction:'同向不足',marks:'历史中价不足',basis:'价差异常',cost:'成本后不足',passed:'初筛通过'};
  $('#screen').textContent=STATE.strategy_params.entry_filter==='guarded'&&a?'实时初筛（非日结记录） · '+Object.entries(reasons).map(([k,v])=>v+' '+(counts[k]||0)).join('　'):'';
  $('#ledger').innerHTML=[['实时净值 USD',fmt(a?.nav),'按中价估算'],['累计收益率',percent(a?.return_pct),'本金 '+fmt(m.capital,0)],
    ['累计净盈亏',signed(attr?.net),'实时净值减本金'],['结算净值',fmt(m.nav),m.day||'未结算'],['现金 USD',fmt(a?.cash),'含已记资金费'],
    ['双腿名义敞口',fmt(m.gross_exposure,0),m.configured_positions+' 个持仓']].map(([k,v,d])=>`<div><span>${k}</span><b>${v}</b><small>${d}</small></div>`).join('');
  STATE.strategy_options.forEach((o,i)=>{
    const cells=$('#t-cmp').rows[i+1].cells, b=frame?.comparison[o.id];
    cells[1].textContent=fmt(b?.nav);cells[2].textContent=signed(b?.net);cells[3].textContent=percent(b?.return_pct);
  });
  const pos=(a?.positions||[]).map(p=>[td(p.underlying),td(legHtml(p.long_venue,p.short_venue)),td(fmt(p.notional,0)),
    pnl(p.net_pnl),pnl(p.funding_accrued),pnl(-p.entry_fee),pnl(p.price_pnl),td(fmt(p.long_mid,4)),td(fmt(p.short_mid,4)),td(fmt(p.basis_bp,2)),td(fmt(p.age_s,1))]);
  for (const t of ['#t-pos','#t-pos2']) table(t,['标的','多腿 / 空腿','每腿名义','持仓净盈亏','已记资金费','开仓费用','价差浮盈亏','多腿中价','空腿中价','价差 bp','延迟 秒'],pos);
  $('#n-sig').textContent=sig.length;
  $('#sig-eyebrow').textContent=a?.reduce_only ? '持仓快损估算超限 · 下次日结只减仓' : '实时筛选 · '+sig.length+' 个候选 · 每 '+(STATE.strategy_params.review_days||1)+' 天决策一次';
  const head=['标的','多腿 / 空腿','多腿日费率','空腿日费率','估计净年化','价差 bp','开仓滑点 bp','手续费 USD','信号'];
  const rows=sig.map(c=>[td(c.underlying),td(legHtml(c.long_venue,c.short_venue)),td(percent(c.long_daily*100)),td(percent(c.short_daily*100)),td(pct(c.net_apr)),td(fmt(c.basis_bp)),td(c.slip_bp==null?'不可成交':fmt(c.slip_bp)),td(fmt(c.fee)),td(c.pass_entry?'入选':'—')]);
  table('#t-top',head,rows.slice(0,10));table('#t-sig',head,rows);
  if (PANE==='signals') table('#t-quotes',['合约','交易所','中价','每次费率','每日次数','费率来源','费率年龄 秒','中价年龄 秒','深度年龄 秒'],q.map(r=>[td(r.symbol),td(r.venue),td(fmt(r.mark,5)),td(fmt(r.rate*100,6)+'%'),td(r.settlements_per_day),td(r.rate_source.toUpperCase()),td(fmt(r.rate_age_s,1)),td(fmt(r.age_s,1)),td(fmt(r.book_age_s,1))]));
}
let pending=false;
async function live(){
  if(pending || STATE?.strategy_id!==SID) return;
  pending=true;const id=SID;
  try{
    const r=await fetch('/api/live?strategy='+encodeURIComponent(id),{cache:'no-store',signal:AbortSignal.timeout(2500)});
    if(!r.ok) throw Error();
    const f=await r.json();
    if(id===SID && f.strategy_id===STATE.strategy_id){FRAME=f;showFrame(f)}
  }catch(e){if(id===SID){FRAME=null;showFrame(null)}}finally{pending=false}
}
async function load(){
  const id=SID;
  try {
    const r = await fetch('/api/state' + (SID ? '?strategy=' + encodeURIComponent(SID) : ''), {cache: 'no-store'});
    const s = await r.json();
    if(id!==SID) return;
    if (s.strategy_id && s.strategy_id !== SID) { SID = s.strategy_id; localStorage.setItem('rwa-strategy', SID); }
    render(s);
    live();
  } catch (e) { $('#status-text').textContent = '读取失败：' + e; }
}

$('#strat').onchange = e => {
  SID = e.target.value; localStorage.setItem('rwa-strategy', SID); load();
};

$('#refresh').onclick = load;
$('#run').onclick = async () => {
  const b = $('#run'); b.disabled = true; b.textContent = '运行中…';
  try {
    const r = await fetch('/api/run' + (SID ? '?strategy=' + encodeURIComponent(SID) : ''), {method: 'POST',headers:{'X-Paper-Run':'1'}});
    const j = await r.json();
    if (!j.started) { alert(j.reason || '未启动'); }
  } catch (e) { alert('请求失败：' + e); }
  const t0 = Date.now();
  const timer = setInterval(async () => {
    await load();
    const busy = STATE && STATE.job && STATE.job.running;
    if (!busy || Date.now() - t0 > 180000) {
      const result=STATE?.job?.result;
      if(result?.status!=='ok') alert(result?.note||result?.error||result?.errors?.join('; ')||'结算未完成');
      clearInterval(timer); b.disabled = false; b.textContent = '运行今日'; await load();
    }
  }, 4000);
};

matchMedia('(max-width:509px)').addEventListener('change',()=>{if(STATE) render(STATE)});
load(); setInterval(load, 30000); setInterval(live,1000);
</script>
</body>
</html>
"""


def _start_run(db_path: str | Path, config_path: str | Path | None, sid: str | None = None, monitor=None):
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
                snap = monitor.feed.snapshot() if monitor else None
                _RUN_STATE['result'] = run_day(cfg, st, snapshot=snap)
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
                 data_dir: str | Path | None = None, monitor=None, worker=None):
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
            elif path == '/api/research':
                catalog = Path(__file__).with_name('catalog.json')
                if catalog.is_file():
                    self._send(200, catalog.read_bytes(), 'application/json; charset=utf-8')
                else:
                    self.send_error(503)
            elif path == '/api/live':
                frame = monitor.current if monitor else {}
                if not frame.get('accounts') or time.time() - frame.get('asof', 0) > 4:
                    self._send(503, json.dumps({'error': frame.get('error', 'waiting')}).encode(), 'application/json')
                    return
                if sid not in strategies.ORDER:
                    sid = default_sid
                comparison = {k: dict(nav=a['nav'], return_pct=a['return_pct'], unrealized=a['unrealized'],
                                      net=a['attribution']['net'])
                              for k,a in frame['accounts'].items()}
                value = dict(strategy_id=sid, account=frame['accounts'][sid], comparison=comparison,
                             **{k:v for k,v in frame.items() if k != 'accounts'})
                self._send(200, json.dumps(value, allow_nan=False).encode(), 'application/json')
            elif path == "/api/state":
                state = build_multi_state(data_dir, cfg, sid)
                state["resident"] = worker.state if worker else {"enabled": False}
                body = json.dumps(state,
                                  ensure_ascii=False, default=str).encode("utf-8")
                self._send(200, body, "application/json; charset=utf-8")
            else:
                self.send_error(404)

        def do_POST(self):  # noqa: N802
            u = urlparse(self.path)
            q = parse_qs(u.query)
            sid = (q.get("strategy") or [default_sid])[0]
            if u.path == "/api/run":
                if sid not in strategies.STRATEGIES or self.headers.get('X-Paper-Run') != '1':
                    self.send_error(400)
                    return
                target = strategies.db_path(sid, data_dir)
                body = json.dumps(_start_run(target, config_path, sid, monitor),
                                  ensure_ascii=False).encode("utf-8")
                self._send(200, body, "application/json; charset=utf-8")
            else:
                self.send_error(404)

        def log_message(self, format, *args):  # 静默访问日志
            return

    return H


def serve(db_path: str | Path, port: int = 8788, host: str = "127.0.0.1",
          config_path: str | Path | None = None, data_dir: str | Path | None = None, *, always_on=False):
    cfg = load_config(config_path)
    data_dir = data_dir or strategies.data_dir()
    monitor = realtime.Monitor(cfg, data_dir)
    worker = resident.Resident(cfg, data_dir, monitor.feed) if always_on else None
    httpd = ThreadingHTTPServer((host, port),
                                make_handler(db_path, cfg, config_path, data_dir, monitor, worker))
    print(f"dashboard: http://{host}:{port}/  (db={db_path})")
    try:
        monitor.start()
        if worker:
            worker.thread.start()
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        if worker and worker.thread.is_alive():
            worker.close()
        monitor.close()
