"""可视化看板：标准库 http.server + 单页 HTML（无外部依赖、无 CDN）。

启动：python scripts/serve_dashboard.py --db data/trader.db --port 8788
打开：http://127.0.0.1:8788/
"""
from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from .engine import active_params, load_config
from .store import Store


def build_state(db_path: str | Path, cfg: dict) -> dict:
    st = Store(db_path)
    try:
        cfg = active_params(cfg, st)
        nav = st.nav_series(400)
        last = nav[-1] if nav else None
        peak = max((n["nav"] for n in nav), default=0.0)
        dd = (last["nav"] / peak - 1.0) if last and peak else 0.0
        pos = [dict(r) for r in st.q(
            "SELECT * FROM positions WHERE status='open' ORDER BY id DESC")]
        closed = [dict(r) for r in st.q(
            "SELECT * FROM positions WHERE status='closed' ORDER BY exit_day DESC, id DESC LIMIT 20")]
        day = last["day"] if last else None
        cands = [dict(r) for r in st.q(
            "SELECT * FROM candidates WHERE day=? ORDER BY net_apr DESC LIMIT 15", (day,))] if day else []
        opt = [dict(r) for r in st.q(
            "SELECT * FROM optimize_log ORDER BY day DESC LIMIT 10")]
        runs = [dict(r) for r in st.q("SELECT * FROM runs ORDER BY day DESC LIMIT 10")]
        logs = [dict(r) for r in st.q("SELECT * FROM logs ORDER BY rowid DESC LIMIT 40")]
        return {
            "summary": {
                "day": day,
                "capital": cfg["capital_usd"],
                "nav": last["nav"] if last else None,
                "cash": last["cash"] if last else None,
                "unrealized": last["unrealized"] if last else None,
                "gross_exposure": last["gross_exposure"] if last else None,
                "return_pct": ((last["nav"] / cfg["capital_usd"] - 1.0) * 100.0) if last else 0.0,
                "max_drawdown_pct": dd * 100.0,
                "days_recorded": len(nav),
                "configured_positions": len(pos),
            },
            "params": {k: cfg[k] for k in (
                "open_threshold_apr", "close_threshold_apr", "max_positions",
                "max_hold_days", "position_pct", "max_venue_pct", "fee_bp",
                "slippage_bp", "capital_usd")},
            "nav": nav,
            "positions": pos,
            "closed_positions": closed,
            "candidates": cands,
            "optimize_log": opt,
            "runs": runs,
            "logs": logs,
        }
    finally:
        st.close()


PAGE = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>RWA 永续自动交易看板</title>
<style>
  :root{--fg:#111;--muted:#555;--line:#d8d8d8;--bg:#fff;--up:#0a6b2c;--down:#a11}
  *{forced-color-adjust:none;box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--fg);
       font:14px/1.5 "Microsoft YaHei","Segoe UI",sans-serif}
  header{padding:18px 24px;border-bottom:2px solid var(--fg)}
  h1{margin:0 0 2px;font-size:20px;letter-spacing:.5px}
  .sub{color:var(--muted);font-size:12px}
  main{padding:16px 24px 40px;max-width:1280px}
  .grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin:14px 0 22px}
  .cell{border:1px solid var(--line);padding:10px 12px}
  .cell b{display:block;font-size:20px;font-variant-numeric:tabular-nums}
  .cell span{color:var(--muted);font-size:12px}
  h2{font-size:15px;margin:24px 0 8px;padding-bottom:4px;border-bottom:1px solid var(--line)}
  table{border-collapse:collapse;width:100%;font-size:13px}
  th,td{border-bottom:1px solid var(--line);padding:5px 8px;text-align:right;white-space:nowrap}
  th:first-child,td:first-child{text-align:left}
  th{font-weight:600;color:var(--muted);text-align:right}
  .pos{color:var(--up)} .neg{color:var(--down)} .muted{color:var(--muted)}
  canvas{width:100%;height:220px;border:1px solid var(--line);display:block}
  .row{display:flex;gap:24px;flex-wrap:wrap}
  .row>div{flex:1 1 420px;min-width:320px}
  pre{background:#f5f5f5;border:1px solid var(--line);padding:8px;max-height:220px;overflow:auto;
      font-size:12px;margin:0}
  footer{color:var(--muted);font-size:12px;padding:0 24px 24px}
</style></head>
<body>
<header><h1>RWA 永续资金费套利 · 自动交易看板</h1>
<div class="sub" id="stamp">加载中…</div></header>
<main>
  <div class="grid" id="cards"></div>
  <h2>净值（paper）</h2>
  <canvas id="chart" width="1200" height="220"></canvas>
  <div class="row">
    <div><h2>当前持仓</h2><table id="t-pos"></table></div>
    <div><h2>今日信号 Top 15</h2><table id="t-cand"></table></div>
  </div>
  <div class="row">
    <div><h2>已平仓（近 20）</h2><table id="t-closed"></table></div>
    <div><h2>自优化记录</h2><table id="t-opt"></table></div>
  </div>
  <h2>当前参数</h2><table id="t-params"></table>
  <h2>运行日志</h2><pre id="logs"></pre>
</main>
<footer>数据来自本机 sqlite；纸面账户，不下真实订单。页面每 30 秒刷新。</footer>
<script>
const f2 = x => x==null ? '—' : Number(x).toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2});
const pct = x => x==null ? '—' : (x*100).toFixed(2)+'%';
const cls = x => x>0 ? 'pos' : (x<0 ? 'neg' : '');
function table(el, head, rows){
  const t=document.getElementById(el);
  t.innerHTML='<tr>'+head.map(h=>'<th>'+h+'</th>').join('')+'</tr>'+
    (rows.length?rows.map(r=>'<tr>'+r.join('')+'</tr>').join(''):'<tr><td colspan="'+head.length+'" class="muted">暂无</td></tr>');
}
function drawNav(nav){
  const c=document.getElementById('chart'), g=c.getContext('2d');
  const W=c.width,H=c.height,pad=30; g.clearRect(0,0,W,H);
  if(nav.length<2){g.fillStyle='#555';g.font='13px sans-serif';g.fillText('尚无净值记录（至少运行两天后出现曲线）',pad,H/2);return;}
  const ys=nav.map(n=>n.nav), lo=Math.min(...ys), hi=Math.max(...ys), span=(hi-lo)||1;
  const X=i=>pad+(W-2*pad)*i/(nav.length-1), Y=v=>H-pad-(H-2*pad)*(v-lo)/span;
  g.strokeStyle='#d8d8d8';g.lineWidth=1;
  for(let k=0;k<=4;k++){const y=pad+(H-2*pad)*k/4;g.beginPath();g.moveTo(pad,y);g.lineTo(W-pad,y);g.stroke();
    g.fillStyle='#555';g.font='11px sans-serif';g.fillText((hi-(hi-lo)*k/4).toFixed(0),2,y+3);}
  g.strokeStyle='#111';g.lineWidth=2;g.beginPath();
  nav.forEach((n,i)=>{i?g.lineTo(X(i),Y(n.nav)):g.moveTo(X(i),Y(n.nav))});g.stroke();
  g.fillStyle='#555';g.font='11px sans-serif';
  g.fillText(nav[0].day,pad,H-10); g.fillText(nav[nav.length-1].day,W-pad-70,H-10);
}
async function tick(){
  try{
    const s=await (await fetch('/api/state',{cache:'no-store'})).json();
    const m=s.summary;
    document.getElementById('stamp').textContent =
      '数据日 '+(m.day||'—')+' · 记录 '+m.days_recorded+' 天 · 纸面账户';
    document.getElementById('cards').innerHTML = [
      ['净值 USD', f2(m.nav)], ['累计收益', (m.return_pct||0).toFixed(2)+'%'],
      ['现金 USD', f2(m.cash)], ['浮动盈亏', f2(m.unrealized)],
      ['总敞口 USD', f2(m.gross_exposure)], ['最大回撤', (m.max_drawdown_pct||0).toFixed(2)+'%'],
      ['持仓数', m.configured_positions], ['本金 USD', f2(m.capital)]
    ].map(([k,v])=>'<div class="cell"><b>'+v+'</b><span>'+k+'</span></div>').join('');
    drawNav(s.nav);
    table('t-pos',['底层','多腿','空腿','名义','建仓日','资金费','浮盈'],
      s.positions.map(p=>[p.underlying,p.long_venue,p.short_venue,f2(p.notional),p.entry_day,
        f2(p.funding_accrued),'<span class="'+cls(p.price_pnl)+'">'+f2(p.price_pnl)+'</span>']));
    table('t-cand',['底层','多→空','毛年化','成本年化','净年化','基差bp'],
      s.candidates.map(c=>[c.underlying,c.long_venue+' → '+c.short_venue,pct(c.gross_apr),
        pct(c.cost_apr),'<b>'+pct(c.net_apr)+'</b>',(c.basis_bp||0).toFixed(1)]));
    table('t-closed',['底层','建仓','平仓','原因','已实现'],
      s.closed_positions.map(p=>[p.underlying,p.entry_day,p.exit_day||'—',p.close_reason||'—',
        '<span class="'+cls(p.realized_pnl)+'">'+f2(p.realized_pnl)+'</span>']));
    table('t-opt',['日期','采纳','原夏普','最优夏普'],
      s.optimize_log.map(o=>[o.day,o.adopted?'是':'否',Number(o.metric).toFixed(2),Number(o.best_metric).toFixed(2)]));
    table('t-params',['参数','值'],Object.entries(s.params).map(([k,v])=>[k,String(v)]));
    document.getElementById('logs').textContent =
      s.logs.map(l=>l.day+' ['+l.level+'] '+l.msg).join('\n')||'暂无';
  }catch(e){ document.getElementById('stamp').textContent='看板读取失败: '+e; }
}
tick(); setInterval(tick,30000);
</script></body></html>
"""


def make_handler(db_path: str | Path, cfg: dict):
    class H(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                body, ctype = PAGE.encode("utf-8"), "text/html; charset=utf-8"
            elif path == "/api/state":
                body = json.dumps(build_state(db_path, cfg),
                                  ensure_ascii=False, default=str).encode("utf-8")
                ctype = "application/json; charset=utf-8"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):  # 静默访问日志
            return

    return H


def serve(db_path: str | Path, port: int = 8788, host: str = "127.0.0.1",
          config_path: str | Path | None = None):
    cfg = load_config(config_path)
    httpd = ThreadingHTTPServer((host, port), make_handler(db_path, cfg))
    print(f"dashboard: http://{host}:{port}/  (db={db_path})")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
