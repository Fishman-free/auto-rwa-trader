# auto-rwa-trader

[![License: MITNC-1.0](https://img.shields.io/badge/License-MITNC--1.0-red.svg)](LICENSE)

七所 RWA 永续合约模拟交易。通过 CCXT Pro 订阅公开盘口，每秒按中价估算八个独立账户的净值、浮动盈亏和跨所价差。每日结算时按各策略规则做多低费率腿、做空高费率腿。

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
| sim02 | SIM-02 | 前七日费差至少六日同向，扣除往返成本和价差缓冲后净年化至少 8%，最长持有七天 |

SIM-01 和 SIM-02 是独立本地策略，其余六套是原研究的纸面近似。F7-P0、L1、CR 要求最近连续 14 个 UTC 日双腿费率完整、当日同向、两腿日成交额均不低于 20 万美元且绝对基差不超过 5%，在全部合格组合中逐标的择优。周频从本账户首个结算日起算，持仓每天照常记账。没有满足条件的组合可保持空仓。

SIM-02 单独使用 `sim02.db`，不继承收益。只取决策日之前连续七个 UTC 日的双腿费率，至少三天有配对中价。仅有费率预热时需继续积累中价，也可在首次日结前用 `guarded.seed_marks` 从已结算的旧库只读冻结历史中价。费差预测取当前、七日平均和中位数中的最低值。绝对价差上限 30 bp，偏离历史中位数不得超过 10 bp 与三倍中位绝对偏差中的较大者。双腿按七天摊销往返费用，另留至少 5 bp 的价差缓冲，成交滑点每腿不超过 5 bp，并按盘口复核收益。

每腿最多本金 2%，单所最多 6%，最多五对，沿用 SIM-01 的组合快损预算和日末回撤停开线。每日按原腿检查，毛费差年化低于 2%、反转、价差相对入场成交价比率恶化至少 25 bp 或持有满七天时尝试双腿退出，当日不回补。实时初筛与日结日志 `SIM-02 screen` 的时点不同。策略锁参，尚无同版历史回测。
「研究账户库」按编号搜索原样本的本金、含息利润、累计收益、简单年化与回撤。研究中的资金档、费用情景和模型对照并非新增策略。运行账户独立记账，不继承研究收益，也不计闲钱利息。

研究目录合计 518 个账户。搜索 Income、Protected（a292facc）或 G2_cap25_3bp（cda9d11d）查看四档基准。G2_cap25_实际费率、G2_cap8_3bp 单列对照。风险判定按小时最大回撤和 50% 同向跳变快损分别不超过 1%，分钟估计、日末回撤和最坏单所另列。第二组以日末持仓估算压力，可能低估盘中风险。目录分列仅永续与含现货的占资缺口；小两档不可实现，不参与比较，大两档虽无总量缺口仍有逐腿杠杆超限。目录更新不改变模拟盘下单规则。
SIM-01 的新开仓和调参回放执行组合限额。按 `margin_leverage` 估算保证金，分别汇总全体标的上涨、下跌 50% 时不利腿的保证金，缺维持率按全部触发，不抵销盈利腿。取较大值，最多占初始本金 1%。按剩余额度缩仓或拒开。续持按原交易腿扣费后的年化费差判断。`sim01_risk.reduce_excess` 开启时，超预算日按占用保证金从大到小尝试整对平仓，当日不开新仓。只有两腿均满足深度和滑点要求才释放额度，未成交的风险仍在。已知日结最大回撤超过 1% 时停开；没有小时净值就不判通过。最坏单所保证金仅披露，原单所名义上限另行执行。日志 `SIM-01 risk` 的比例为小数。

日结批次固定同一 UTC 日期、共用一个行情连接，各账户独立等候持仓腿和逐所覆盖率达标。若拉取历史资金费后原报价过期，整户仅重试一次，不放宽时间限制。已记账的日期跳过，不用今天的行情填补历史空档。

共用的基础配置在 `config/config.json`；除 ma_netcarry 外其余策略锁定自优化，避免网格改掉原文口径。

    python scripts/run_daily.py --list              # 列出策略
    python scripts/run_daily.py                     # 全部策略各跑一次
    python scripts/run_daily.py --strategy pan_h    # 只跑一个
    python scripts/backfill_history.py --days 14    # 新库预热资金费，不能覆盖已结算行情

## 每日流程

1. **取行情**（`stream.py`、`realtime.py`）：七所盘口走 WebSocket。OKX、Lighter、Hyperliquid 的资金费走 WS，Binance、Bybit、Gate、Bitget 每轮成功后间隔 45 秒批量拉取。按实际合约周期归一化，Hyperliquid 和 Lighter 按小时。
   `mark` 在实时接口表示中价；Hyperliquid 还订阅 `activeAssetCtx.midPx`，中价可用于估值，不能替代深度撮合。中价、深度各自超过 15 秒失效，费率超过 150 秒失效。每所报价和深度覆盖率均达到 90% 才启动结算；缺持仓腿报价则该账户不结算。
2. **发现信号**（`signals.py`）：同一底层 ≥2 个所且有成交额，按
   `gross_apr = (rate_short×日结算次数 − rate_long×日结算次数) × 365`
   原四策略取毛费率差最大方向；`cost_apr = 2×(两腿taker费+2×滑点)×365/摊销天数`。两周策略按预测年化减摊销成本和适用的机会成本筛选，SIM-02 使用上文的保守预测，其余按当期毛费差减摊销成本。
   吃单费按场所取：`venue_fee_bp` 里列的场所用自己的费率（Hyperliquid / trade.xyz 为成长模式 0.9 bp），`venue_symbol_fee_bp` 按「场所:标的」再覆盖（Hyperliquid 的 MSTR 走标准模式 9 bp），其余回落 `fee_bp`。
3. **纸面执行**（`engine.py`）：
   - 持仓每日记资金费（空腿收、多腿付）与两腿盯市盈亏；
   - 平仓：到最大持有天数、净 carry 跌破平仓线、或信号消失；
   - 开仓：按策略过滤和排序，受最大持仓数、单仓比例、单所上限约束；
   - `execution.py` 开仓按金额、平仓按原数量扫单，双腿全成或全拒。逐腿按成交额乘该场所吃单费计费，滑点已含在成交均价里。只有无盘口的离线样例按固定滑点计费；
   - 净值 = 现金 + 浮动盈亏，逐日写 `nav` 表。
4. **三表导出**（`scripts/export_team_tables.py`）：导出 `trades.csv`、`positions.csv`、`cashflows.csv`、`daily_nav.csv`。资金费优先取 `funding_ledger` 的逐仓入账金额（含零），仅旧账缺明细时据 `market` 重建。开仓当日计盯市、不计资金费。`eod_mark` 为结账标记价，`fill_ref_mark` 为撮合盘口中价，缺失留空。保证金按 `margin_leverage`、备用金按 `reserve_pct` 计算。示例：

       python scripts/export_team_tables.py --db data/paper/ma_netcarry.db \
           --start 2026-12-20 --end 2026-12-22 --out build/w5_paper_3d --source paper_ma_netcarry
5. **自优化**：只有 SIM-01 可调参。下方列出证据、采纳和运行规则。Hermes 复盘独立，只读模拟账。
6. **看板**（`dashboard.py`）：`/api/state` 提供结算账与策略说明，`/api/live` 每秒更新估值、信号、盘口可成交性及八账户对比，`/api/research` 返回独立研究档案。累计净盈亏为已记资金费加已平仓价差、减已扣费用、加持仓浮盈亏。盘口滑点只统计有成交中价依据的部分，不重复扣减。剔除最大盈利按单笔平仓净收益计算。

## 目录

    config/config.json        本金、费用、阈值、单所上限、自优化网格
    src/rwa_trader/           venues/signals/engine/store/dashboard
    scripts/                  run_daily.py、serve_dashboard.py、export_team_tables.py
    data/fixtures/            2026-12-20 实取快照（离线测试用；all7 为 7 所全量 280 行）
    scheduler/                Windows 计划任务脚本（常驻模拟盘）
    tests/                    账本、优化、行情、撮合、回撤和策略元数据测试
    .github/workflows/daily.yml  云端每日纸面跑（08:00 UTC+8 = 00:00 UTC）

## 常驻模拟盘

    python scripts/serve_dashboard.py --port 8788 --always-on

Windows 运行 scheduler/register_windows_task.bat 注册当前用户的 RWA_Trader_Realtime。登录后启动，每五分钟检查一次进程，忽略重复实例。仅本机在线且保持登录时有效。去掉 --always-on 单独启动看板不会自动结算。旧版每日任务可作兜底；云端 Actions 仍按日运行，账本独立。

常驻线程每 60 秒检查八个账户，只对当天尚未成功的账户尝试日结。日期按 UTC，不补写离线日。复用实时行情，覆盖率、双腿时效、逐期资金费要求不变。日结和调参沿用同一 SQLite 写事务，重复启动不会重复结算。/api/state 查看 resident.heartbeat、pending 和 optimizer；停机或休眠期间无法更新。没有真实订单。

## SIM-01 参数采纳

- 最近 60 日连续日历内积累至少 21 个候选日才启动，遇缺日从下一段重新累计。每轮训练只比较允许的四项，默认 108 组。训练后固定一对新旧参数，接下来 28 天验证、再 28 天终检，两段齐备才一起开封一次。每段独立空仓启动，计入期末退出成本；中途不换候选。没有训练改进时冻结原参数，照样计入样本外。到期才可开启下一轮，替代原来每周重看留出集的方式。证据过期、缺行情或中途改规则时废弃该轮，不回填。
- opt_trials 累计本账试验 N，包含重复网格、失败、未获选和规则版本。旧版按记录中的网格量加规则保守折算。外部手工或 AI 试验需要事先登记：rwa_trader.prospective.add_external(store, UTC日期, 唯一批号, 次数)，重复批号幂等。跨账试验不会自动同步。改评估算法须升级 VERSION，配置变动由 policy 识别。opt_rounds 保存冻结状态，opt_oos 按日唯一，optimize_log 记录决策，params 仅接受通过的参数。
- DSR 使用日夏普、样本长度、总体偏度及非超额峰度，按累计 N 估计最优夏普门槛。试验日夏普离散度下限为 1/√(T−1)，不调低相关试验次数。零波动或无效统计不采纳。夏普年化按 √365，零无风险利率。95% 区间用 7 日循环区块配对重采样 2000 次。短样本和强自相关时仍有估计误差。
- 两段均须自然平仓至少两次、净收益为正且胜过原参数、夏普超过原方案和 0.5、日净收益差区间下限大于零、DSR ≥ 0.95。日末回撤、50% 跳变损失和最坏单所占用不增加，前两项各不超过 1%。同规则所有完整样本外段（含被否决段）合并后也要通过 DSR 和差额区间。通过后下次日结生效。
- rule_stats 是冻结候选与原参数之间的配对回放检验，deployed 单列同日期实际执行更新规则的模拟净值及夏普区间；缺相邻净值不估算。两者口径有别。DSR 为该次检验当时的数值，下一轮试验会继续增加 N。小时风险、真实冲击和实盘收益仍待验证。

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
- 实时纸面日结对 Bybit / Bitget 双向组合逐腿核对公开历史费率，按每腿固定美元名义计算。窗口为（上次成功日结开始时间，本次开始时间]，周期按 UTC 零点对齐。缺期、重复、周期变化或请求失败则整户暂缓，不入部分账。其他组合及离线快照沿用快照费率乘每日次数估算。`funding_source` 区分两种方法；`funding_status` 只指纸面账状态，均无交易所账户回执。`python scripts/settlement_bridge.py --help` 可离线核对原始 JSON。历史账不追改。
  正值费率→空头收，负值→多头收，已在 `signals.py` 固定。
- 自优化回放按各日行情估计资金费、盯市和费用，不重放逐笔盘口或历史结算事件。
- 跨所基差见候选表 `basis_bp`。SIM-02 和两周策略分别设有基差筛选，其他策略未统一限制。
- Lighter 从 WS `market_stats` 读取小时费率百分数并除以 100，成交额取 `daily_quote_token_volume`。
- Hyperliquid 股票/ETF 永续在 `xyz` 子所（符号 `xyz:SOXL` 等），主所另有 PAXG 等少数标的。
- 不下真实订单、不接账户密钥。接实盘前必须补：交易所签名、持仓同步、拒单/部分成交处理、撤单追单、风控熔断。

## 许可证

本仓库的原创内容采用 [MIT + NO CLAUDE License（MITNC-1.0）](LICENSE)，标识为 `LicenseRef-MITNC-1.0`。除第 2 条列明的 Anthropic, PBC 及其他排除对象外，使用者可按许可条款使用、修改、分发和商用。再分发及衍生作品须遵守第 2 条的限制。

这是[源代码可用许可](https://github.com/the-shop/mitnc)，不属于 OSI 定义的开源许可。第三方依赖、引用的研究材料和交易所数据仍适用各自的许可或使用条款。
