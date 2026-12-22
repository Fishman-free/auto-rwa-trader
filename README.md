# auto-rwa-trader

[![License: MITNC-1.0](https://img.shields.io/badge/License-MITNC--1.0-red.svg)](LICENSE)

七所 RWA 永续合约模拟交易。通过 CCXT Pro 订阅公开盘口，每秒按中价估算七个独立账户的净值、浮动盈亏和跨所价差。每日结算时按各策略规则做多低费率腿、做空高费率腿。

默认 **paper（纸面）模式**：只读公开行情，不下真实订单，不需要任何 API key。
券商下单接口留空（`live` 未实现），要接实盘必须先补签名下单与撤单追单逻辑，不能只改开关。

## 打开看板

    python -m pip install -r requirements.txt
    python scripts/serve_dashboard.py --port 8788

访问 http://127.0.0.1:8788/ 。Windows 装好依赖后也可双击 quickstart.bat。网页由本机提供，行情需要联网。
「运行今日」只结算选中账户，同一 UTC 日重复运行跳过。盘中刷新不记账，不触发调仓。
页面默认跟随系统明暗主题，左下角可切换，选择存在浏览器本地。

## 快速开始

    python scripts/run_daily.py --strategy all        # 使用公开行情，写入 data/paper/<id>.db
    python scripts/run_daily.py --fixture data/fixtures/snapshot_2026-12-20_all7.json --day 2026-12-20 --data-dir data/offline
    python scripts/serve_dashboard.py --port 8788     # 看板 http://127.0.0.1:8788/
    python -m pytest tests -q

需要 Python 3.10+ 和 requirements.txt 中的 CCXT；测试另装 pytest。

本机代理：`RWA_HTTP_PROXY=http://127.0.0.1:7897 python scripts/run_daily.py`（bybit、okx 需要代理时可加）。

## 策略与账户

`src/rwa_trader/strategies.py` 定义策略。右上角按编号切换账户，展开周报参考可查原始本金、时间窗、收益及回撤采样口径。「策略对比」的模拟收益及日末最大回撤只使用本地账本。

| 内部 id | 编号 | 本地规则摘要 |
|---|---|---|
| ma_netcarry | SIM-01 | 默认净年化达到 8% 开仓，跌破 2% 或满 14 天平仓 |
| yuan_v3b | W4-G2 v3b | 按正毛费差排序，最长 42 天，最多 10 仓 |
| pan_h | H | 最近 14 个共同样本日至少 5 天、至少 80% 同向，7 天预期覆盖成本，不设固定到期 |
| chen_s5 | S5 | 按两周中较弱一周的费差排序，最长 28 天，最多 3 仓 |
| f7_p0 | F7-P0 | 近两周同向，14 天均值覆盖 7 天成本与占资门槛；到期退出，当天不续开 |
| l1 | L1 | 每 7 天按弱周年化扣 42 天摊销成本重选，原组合落选即退出 |
| cr | CR | 每 7 天比较弱周年化与 3.85% 机会成本，只有新增仓另扣 42 天摊销的往返成本 |

SIM-01 是独立本地策略，其余六套是原研究的纸面近似。F7-P0、L1、CR 要求最近连续 14 个 UTC 日双腿费率完整、当日同向、两腿日成交额均不低于 20 万美元且绝对基差不超过 5%，在全部合格组合中逐标的择优。周频从本账户首个结算日起算，持仓每天照常记账。没有满足条件的组合可保持空仓。
「研究账户库」按编号搜索原样本的本金、含息利润、累计收益、简单年化与回撤。研究中的资金档、费用情景和模型对照并非新增策略。运行账户独立记账，不继承研究收益，也不计闲钱利息。

第五周周三联测新增 20 个研究账户，合计 518 个。搜索 Income、Protected（a292facc）或 G2_cap25_3bp（cda9d11d）查看四档基准。G2_cap25_实际费率、G2_cap8_3bp 单列对照。1 亿美元档固定成交改费为 4.12%，重新选仓后为 3.93%，目录采用后者。第二组小两档的保证金不足天数是对原持仓的事后重估，收益未按强制减仓重跑。这些研究记录不改变模拟盘下单规则。
共用的基础配置在 `config/config.json`，各策略只覆盖表中列出的参数；除 ma_netcarry 外其余策略锁定自优化，避免网格改掉原文口径。

    python scripts/run_daily.py --list              # 列出策略
    python scripts/run_daily.py                     # 全部策略各跑一次
    python scripts/run_daily.py --strategy pan_h    # 只跑一个
    python scripts/backfill_history.py --days 14    # 新库预热资金费，不能覆盖已结算行情

## 每日流程

1. **取行情**（`stream.py`、`realtime.py`）：七所盘口走 WebSocket。OKX、Lighter、Hyperliquid 的资金费走 WS，Binance、Bybit、Gate、Bitget 每轮成功后间隔 45 秒批量拉取。按实际合约周期归一化，Hyperliquid 和 Lighter 按小时。
   `mark` 在实时接口表示中价；Hyperliquid 还订阅 `activeAssetCtx.midPx`，中价可用于估值，不能替代深度撮合。中价、深度各自超过 15 秒失效，费率超过 150 秒失效。每所报价和深度覆盖率均达到 90% 才启动结算；缺持仓腿报价则该账户不结算。
2. **发现信号**（`signals.py`）：同一底层 ≥2 个所且有成交额，按
   `gross_apr = (rate_short×日结算次数 − rate_long×日结算次数) × 365`
   原四策略取毛费率差最大方向；`cost_apr = 2×(两腿taker费+2×滑点)×365/摊销天数`。两周策略按预测年化减摊销成本和适用的机会成本筛选，其余按当期毛费差减摊销成本。
   吃单费按场所取：`venue_fee_bp` 里列的场所用自己的费率（Hyperliquid / trade.xyz 为成长模式 0.9 bp），`venue_symbol_fee_bp` 按「场所:标的」再覆盖（Hyperliquid 的 MSTR 走标准模式 9 bp），其余回落 `fee_bp`。
3. **纸面执行**（`engine.py`）：
   - 持仓每日记资金费（空腿收、多腿付）与两腿盯市盈亏；
   - 平仓：到最大持有天数、净 carry 跌破平仓线、或信号消失；
   - 开仓：按策略过滤和排序，受最大持仓数、单仓比例、单所上限约束；
   - `execution.py` 开仓按金额、平仓按原数量扫单，双腿全成或全拒。逐腿按成交额乘该场所吃单费计费，滑点已含在成交均价里。只有无盘口的离线样例按固定滑点计费；
   - 净值 = 现金 + 浮动盈亏，逐日写 `nav` 表。
4. **三表导出**（`scripts/export_team_tables.py`）：把任意区间的纸面账导成团队格式的 `trades.csv`、`positions.csv`、`cashflows.csv`、`daily_nav.csv`。资金费按 engine 同一公式从 `market` 表逐日重算（开仓当日不计），基差取日末盯市差分，保证金按 `margin_leverage`（杠杆 ETF 5 倍、其余 10 倍）、备用金按 `reserve_pct`、已部署 = 保证金 + 备用金。用它重跑 `ma_netcarry` 的 12-20 至 12-22，与 `rwa-perp-research` 仓库 `modules/02_funding_mechanism/artifacts/tables/w5_paper_3d` 的四张表逐字节一致：

       python scripts/export_team_tables.py --db data/paper/ma_netcarry.db \
           --start 2026-12-20 --end 2026-12-22 --out build/w5_paper_3d --source paper_ma_netcarry
5. **自优化**（`maybe_optimize`）：SIM-01 累计至少 21 个候选日后，每 7 天在最近 60 个候选日上网格回放
   `open_threshold_apr / close_threshold_apr / max_positions / max_hold_days`，
   按时间切分选参与留出验证，无法复算双腿行情时不采纳。记录写入 `optimize_log`，历史参数见 `params`。Hermes 的定期技能复盘独立于交易引擎，需另行配置；复盘只读取模拟账，不直接改参数。
6. **看板**（`dashboard.py`）：`/api/state` 提供结算账与策略说明，`/api/live` 每秒更新估值、信号、盘口可成交性及七账户对比，`/api/research` 返回独立研究档案。

## 目录

    config/config.json        本金、费用、阈值、单所上限、自优化网格
    src/rwa_trader/           venues/signals/engine/store/dashboard
    scripts/                  run_daily.py、serve_dashboard.py、export_team_tables.py
    data/fixtures/            2026-12-20 实取快照（离线测试用；all7 为 7 所全量 280 行）
    scheduler/                Windows 计划任务脚本（每日 08:00，起 2027-01-01）
    tests/                    账本、优化、行情、撮合、回撤和策略元数据测试
    .github/workflows/daily.yml  云端每日纸面跑（08:00 UTC+8 = 00:00 UTC）

## 定时任务（挂在本地，2027-01-01 起每天 08:00）

    scheduler/register_windows_task.bat

等价命令：

    schtasks /Create /F /TN "RWA_Trader_Daily" /TR "\"<python>\" \"<repo>\scripts\run_daily.py\"" /SC DAILY /ST 08:00 /SD 2027/01/01

先手动跑一遍 `run_daily.py` 确认返回 `status: ok`，再看任务计划程序。
每个策略写自己的 `data/paper/<id>.db`，不回写旧版 `data/trader.db`。

## 设计去向（对照 nautilus_trader 的简化）

本仓库的组件职责如下：

| nautilus 概念 | 本仓库 | 边界 |
|---|---|---|
| DataEngine / 行情总线 | `stream.py` + `realtime.py` | 实时行情驻内存，日结快照写 `market` |
| Strategy / Signal | `signals.py` 候选表 | 毛/净 carry 排名，不含预测模型 |
| ExecutionEngine | `execution.py` 双腿逐档撮合 | 不模拟挂单排队、撤单或部分成交 |
| RiskEngine | 单仓比例、单所上限、最大持仓数 | 无逐腿保证金压力与熔断 |
| Portfolio / 账本 | `positions` / `fills` / `nav` 表 | 不含保证金占资与利息 |
| 自优化调度 | `maybe_optimize` | 只调阈值/持仓数/持有期 |

## 口径与边界

- 使用当前可见深度，不外推冲击曲线，不做 TWAP。
- 日结资金费按快照费率×当日结算次数线性折算，属于近似；
  正值费率→空头收，负值→多头收，已在 `signals.py` 固定。
- 自优化回放只算资金费与费用，不含价格波动（与 paper 记账分开看），采用建仓日费率持续到平仓的假设。
- 换所之间标记价有基差（候选表 basis_bp），开仓未自动剔除异常基差，实盘前应加过滤。
- Lighter 从 WS `market_stats` 读取小时费率百分数并除以 100，成交额取 `daily_quote_token_volume`。
- Hyperliquid 股票/ETF 永续在 `xyz` 子所（符号 `xyz:SOXL` 等），主所另有 PAXG 等少数标的。
- 不下真实订单、不接账户密钥。接实盘前必须补：交易所签名、持仓同步、拒单/部分成交处理、撤单追单、风控熔断。

## 许可证

本仓库的原创内容采用 [MIT + NO CLAUDE License（MITNC-1.0）](LICENSE)，标识为 `LicenseRef-MITNC-1.0`。除第 2 条列明的 Anthropic, PBC 及其他排除对象外，使用者可按许可条款使用、修改、分发和商用。再分发及衍生作品须遵守第 2 条的限制。

这是[源代码可用许可](https://github.com/the-shop/mitnc)，不属于 OSI 定义的开源许可。第三方依赖、引用的研究材料和交易所数据仍适用各自的许可或使用条款。
