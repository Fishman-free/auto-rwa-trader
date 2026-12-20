# auto-rwa-trader

RWA 股票/ETF 永续资金费套利的研究策略自动运行器：每天一次扫各所公开行情的资金费，
发现「做多低费腿 + 做空高费腿」的跨所 carry，按仓位与单所上限纸面执行，记资金费、基差、
手续费，自动周度调参，并提供本机可视化看板。

默认 **paper（纸面）模式**：只读公开行情，不下真实订单，不需要任何 API key。
券商下单接口留空（`live` 未实现），要接实盘必须先补签名下单与撤单追单逻辑，不能只改开关。

## 打开看板（一步）

    双击 quickstart.bat

它会起本地服务并打开 http://127.0.0.1:8788/ 。页面用标准库服务，不依赖外网。
六个分区：总览（净值条、净值曲线、持仓、信号 Top10、今日覆盖的场所）、信号、持仓、
成交、参数与优化、日志。右上角「运行今日」= 立刻跑一次 run_daily，不用开终端。
页面默认跟随系统明暗主题，左下角可切换，选择存在浏览器本地。

## 快速开始

    python scripts/run_daily.py                       # 实时行情，写入 data/trader.db，退出码 0 成功
    python scripts/run_daily.py --fixture data/fixtures/snapshot_2026-12-20.json --day 2026-12-21
    python scripts/serve_dashboard.py --port 8788     # 看板 http://127.0.0.1:8788/
    python -m pytest tests -q                         # 11 项测试

需要 Python 3.10+，**无第三方依赖**（仅标准库）。

本机代理：`RWA_HTTP_PROXY=http://127.0.0.1:7897 python scripts/run_daily.py`（bybit、okx 需要代理时可加）。

## 策略：每人的策略一个模拟账户

`src/rwa_trader/strategies.py` 是策略表，每个策略一位负责人、一套参数、一个账户（`data/paper/<id>.db`）。
页面右上角下拉框切换要看的账户，「策略对比」一页列出每个策略的模拟盘数据（净值、累计收益、持仓、可开/候选数、数据日）。

| id | 负责人 | 口径（日频近似） |
|---|---|---|
| ma_netcarry | 马珠淇 | 净 carry 过 8% 开仓，跌破 2% 或满 14 天平仓 |
| yuan_v3b | 袁泽生、刘承修（第二组） | W4-G2 v3b：全池毛 carry 排序，固定 42 天，顶档费率，零滑点 |
| pan_h | 潘岩 | H：过去 14 天方向一致、7 天预期覆盖成本才开仓，不设固定到期 |
| chen_s5 | 陈子轩 | S5：按两周中较弱一周的费差排序，28 天，3 仓 |

每套都是按研究文档口径做的日频近似（没有分钟盘口和冲击曲线），不是原文回测的复刻，界面标「日频近似」。
共用的基础配置在 `config/config.json`，各策略只覆盖表中列出的参数；除 ma_netcarry 外其余策略锁定自优化，避免网格改掉原文口径。

    python scripts/run_daily.py --list              # 列出策略
    python scripts/run_daily.py                     # 全部策略各跑一次
    python scripts/run_daily.py --strategy pan_h    # 只跑一个
    python scripts/backfill_history.py --days 14    # 回填 14 天资金费历史（pan_h / chen_s5 要用）

## 每日流程

1. **取行情**（`venues.py`）：策略实际用到的 7 个场所——Binance、Bybit、Gate、OKX、Bitget、Hyperliquid（xyz 子所与主所）、Lighter——
   的公开资金费、标记价、24h 成交额，统一成
   `venue, underlying, symbol, rate, settlements_per_day, mark, volume_usd_24h`。
   资金费结算频率：Binance/Bybit/Gate/OKX/Bitget 按 8 小时（3 次/日，个别合约按 Binance `fundingInfo` 的 `fundingIntervalHours` 修正），
   Hyperliquid 与 Lighter 按每小时（24 次/日；Lighter 文档 funding period = 1h）。
   一个所失败只记警告（每次请求失败重试两次），其余照跑；全部无行情记 `failed`，不静默。
   OKX 逐合约、Lighter 逐市场取数，一轮约 40–60 秒。
2. **发现信号**（`signals.py`）：同一底层 ≥2 个所且有成交额，按
   `gross_apr = (rate_short×日结算次数 − rate_long×日结算次数) × 365`
   取毛费率差最大方向；`cost_apr = 4×(taker费+滑点)×365/最大持有天数`；`net_apr = gross − cost`。
3. **纸面执行**（`engine.py`）：
   - 持仓每日记资金费（空腿收、多腿付）与两腿盯市盈亏；
   - 平仓：到最大持有天数、净 carry 跌破平仓线、或信号消失；
   - 开仓：`net_apr ≥ 开仓线` 的按月降序，受最大持仓数、单仓比例、单所上限约束；
   - 手续费/滑点按每边 `fee_bp + slippage_bp` 扣；
   - 净值 = 现金 + 浮动盈亏，逐日写 `nav` 表。
4. **自优化**（`maybe_optimize`）：每 7 天在最近 60 天候选上网格回放
   `open_threshold_apr / close_threshold_apr / max_positions / max_hold_days`，
   以日收益夏普选优；只有最优夏普比当前高 10% 以上才切换参数，记录写入 `optimize_log` 并可回滚（按 `params` 表）。
5. **看板**（`dashboard.py`）：`/api/state` + 单页 HTML，净值曲线、持仓、信号 Top15、平仓记录、优化记录、日志。

## 目录

    config/config.json        本金、费用、阈值、单所上限、自优化网格
    src/rwa_trader/           venues/signals/engine/store/dashboard
    scripts/                  run_daily.py、serve_dashboard.py
    data/fixtures/            2026-12-20 实取快照（离线测试用；all7 为 7 所全量 280 行）
    scheduler/                Windows 计划任务脚本（每日 08:00，起 2027-01-01）
    tests/test_trader.py      12 项
    .github/workflows/daily.yml  云端每日纸面跑（08:00 UTC+8 = 00:00 UTC）

## 定时任务（挂在本地，2027-01-01 起每天 08:00）

    scheduler/register_windows_task.bat

等价命令：

    schtasks /Create /F /TN "RWA_Trader_Daily" /TR "\"<python>\" \"<repo>\scripts\run_daily.py\"" /SC DAILY /ST 08:00 /SD 2027/01/01

先手动跑一遍 `run_daily.py` 确认返回 `status: ok`，再看任务计划程序。
每次运行结果同时写入 `data/trader.db` 的 runs / nav / logs 表，并在日志里体现当天是否抛错。

## 设计去向（对照 nautilus_trader 的简化）

nautilus_trader 把系统拆成数据引擎、执行引擎、风控引擎、组合与消息总线。本仓库在标准库范围内做最小同构：

| nautilus 概念 | 本仓库 | 边界 |
|---|---|---|
| DataEngine / 行情总线 | `venues.py` 统一行情表 + `market` 表 | 只有日级资金费与标记价 |
| Strategy / Signal | `signals.py` 候选表 | 毛/净 carry 排名，不含预测模型 |
| ExecutionEngine | `engine.py` 纸面撮合（taker+滑点） | 无盘口、无拆单、无撤单 |
| RiskEngine | 单仓比例、单所上限、最大持仓数 | 无逐腿保证金压力与熔断 |
| Portfolio / 账本 | `positions` / `fills` / `nav` 表 | 不含保证金占资与利息 |
| 自优化调度 | `maybe_optimize` | 只调阈值/持仓数/持有期 |

## 口径与边界

- 策略来自 `rwa-perp-research` 系列研究（跨所资金费选仓、冲击与容量约束）；本仓库只做自动化的
  最小可用版本：**不做盘口深度/冲击曲线、不做拆单与双腿同步、不做 TWAP**。
- 每日一次收盘前取数，资金费按利率×当日结算次数线性折算，属于近似；
  正值费率→空头收，负值→多头收，已在 `signals.py` 固定。
- 自优化回放只算资金费与费用，不含价格波动（与 paper 记账分开看），采用建仓日费率持续到平仓的假设。
- 换所之间标记价有基差（候选表 basis_bp），开仓未自动剔除异常基差，实盘前应加过滤。
- Lighter 没有公开 24h 成交额，成交额记 0 不过滤；其资金费为每小时一次，费率取自 Lighter 公开的 funding-rates（仅 `exchange == "lighter"` 的行）。
- Hyperliquid 股票/ETF 永续在 `xyz` 子所（符号 `xyz:SOXL` 等），主所另有 PAXG 等少数标的。
- 不下真实订单、不接账户密钥。接实盘前必须补：交易所签名、持仓同步、拒单/部分成交处理、撤单追单、风控熔断。
