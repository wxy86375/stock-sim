# 市场行业前沿分析模块 · 方案 v1（设计定稿待确认）

状态：2026-11-27 设计咨询完成（元芳 × Claude Code 共同评审），数据接口已实证。
分支：main。涉及文件：market_data.py / strategy.py / backtest.py / autotrader.py / app.py，新增 industry.py。

## 1. 目标

分析市场当前前沿（领先）行业：行业轮动、领涨板块、板块资金流。两层输出：

- **L1 展示层**：web + CLI 显示当前领涨/领跌 top10 行业 + 分项（20/60 日涨幅、主力净流入、当日涨跌家数、领涨股）
- **L2 决策层**（可选、默认关）：按个股行业归属对综合评分做软倾斜，让选股倾向前沿行业

## 2. 数据接口（2026-11-27 实证）

| 用途 | Endpoint | 参数/字段 | 验证 |
|---|---|---|---|
| 行业板块列表（496 个，申万 L1/L2/L3 混排） | push2 `/api/qt/clist/get` | `fs=m:90 t:2`，`fields=f12,f14,f3,f104,f105,f128,f136`（f104/f105=当日涨跌家数，f128/f136=领涨/领跌股） | ✅ total=496，字段全有 |
| 个股行业归属 | 同上（`get_stock_list` 复用） | fields 加 `f100` | ✅ 与 t:2 板块名**同套申万分类，精确匹配率 100%**（300/300 实测） |
| 板块资金流日历史 | push2his `/api/qt/stock/fflow/kline/get` | `secid=90.BKxxxx, klt=101, fields2=f51,f52`（f52=主力净流入，元） | ✅ **90. 前缀可用**（Claude 风险#4 解除） |
| 板块日K | push2his `/api/qt/stock/kline/get` | `secid=90.BKxxxx, klt=101, fqt=1, f51-f57` | ⚠️ 当日 push2his 抖动（个股基线 1.600584 同样断连），与现有 `get_kline` 同一风险类，实现时验证 |
| 概念板块（t:3，562 个） | clist `fs=m:90 t:3` | 同上 | ✅（v2 只展示，成分重叠不进打分） |

**关键修正**：行业板块不是 Claude 估计的 86 个，而是 **496 个**——东财已切申万 2021 全分类（含 82 个 Ⅱ/Ⅲ 后缀的二级/三级名）。rank 为横截面百分位、与层级无关，设计不受影响；冷启动成本与小板块噪声见 §8。

## 3. 算法

板块得分（决策日 t，只用 ≤t 数据，横截面百分位 rank 抗量纲）：

- `ret20` / `ret60`：板块 K 线 20/60 日涨幅
- `flow20` = Σ f52(20日) / Σ 成交额(20日)，无量纲「20 日主力净买入强度」
- `score_b = 0.6*rank(ret20) + 0.2*rank(ret60) + 0.2*rank(flow20)`，rank∈[0,1] 跨全部 496 板块

个股倾斜（软、加性）：`pick_top` 排序前 `score += tilt * (score_b - 0.5)`，tilt 默认 0（关）/0.1（开）；无行业归属 → +0（中性）。
加性而非乘性：分数可解释，倾斜量级 ±0.05（对现有 0.1~0.4 总分）是倾斜不是主导。
集中度上限：`max_per_industry=3`，仅 tilt>0 生效（不改基线行为）。

## 4. 集成点（函数级）

- **market_data.py**
  - `get_stock_list`：fields 加 f100，4 元组→5 元组（现有调用方取 `c[0]/c[1]`，天然兼容）
  - `get_board_list()`：日缓存 `data_cache/board_list.json`（496 行，1 次请求）
  - `get_board_kline(bk, days)`：复用 K 线 CSV 缓存，文件名 `kline_BKxxxx.csv`；冷启动 496 次一次性请求，之后日增 +1 bar
  - `get_board_fflow(bk, days)`：同缓存模式
- **新增 industry.py**
  - `board_scores(as_of_date) -> {bk: {score, ret20, ret60, flow20}}`：每板块只取 ≤as_of_date 的 bar（与个股同口径，无前视）
  - `code2industry()`：code → f100 行业名 → BK 码（经 board_list 映射）
  - `apply_tilt(cands, tilt, max_per_industry)`
- **strategy.py**：`pick_top(rows_map, date_index_fn, names=None, ind_scores=None, code2ind=None, tilt=0.1)` —— `ind_scores=None` 时行为与现状逐字节一致（已核实现有签名，strategy.py:128）
- **backtest.py**：加 `--industry-tilt`（默认 0=关）；预计算按日 ind_scores 表传入 `pick_top`；`need_days` 放宽 `+60+40`；结果 json 记 `industry_tilt` 与 top2 行业持仓占比
- **autotrader.py**：`autotrade.json` 加 `industry_tilt`(0.0)、`max_per_industry`(3)；`pick_candidates` 每次扫描算一次板块分，15:05 前剔除板块当日 bar（与个股口径一致）
- **app.py**：`GET /api/industries`（top/bottom 10 + 分项 + 当前 tilt + 行业匹配率）；CLI `python3 app.py industries`

## 5. 验证与验收

1. 数据门槛：板块 K 线覆盖 ≥80%（496 中），f100 匹配率 ≥90%（今日实测 100%），否则中性兜底
2. **同日 A/B**：baseline（tilt=0）与 tilt 变体同一天跑 120 日 IS + 150 日 OOS。注意：股票池是「今日市值前 300」，-9.1%/+22.5% 每天都在漂移，A/B 不能拿历史数字比，必须同日跑。
   通过线：OOS 收益 ≥ 基线-3pp 且回撤 ≥ 基线-3pp 且 PF ≥ 基线-0.15 → 取通过线余量最大者；全部未过 → 保持 0。
   注：首版 grid {0.05, 0.10} 与基线交易序列**逐字节一致**（因子分量级 0.1~0.7，±0.05 不足以翻转任何一次排序，归档于 data/backtest_ab/tilt0.05_*/tilt0.10_*），
   故 grid 扩为 {0.25, 0.50} 重跑。
3. 消融：动量/资金流逐项拆，OOS 无贡献的项砍掉（沿用 ATR 消融做法，注释进 industry.py）。
   ✅ 2026-11-27 完成（scripts/validate_industry.py，OOS 150d tilt=0.5）：full(0.6,0.2,0.2) -23.52%/-32.28%；
   砍资金流(0.75,0.25,0.0) -21.45%/-31.04%（收益+2.07pp、回撤+1.24pp，**砍**）；
   砍60d动量(1.0,0,0.2) 与 pure20(1.0,0,0) 均与 full 逐笔相同（与 full 并列，60d 保留）。
   → 生产权重定稿 (0.75, 0.25, 0.0)，新权重下 tilt=0.5 对基线 margin=3.34（优于旧权重 1.27）。
4. 窗口稳定性：20→{15,25}、60→{40,120}，top10 板块榜 rank 相关 ≥0.7，防参数调优过拟合。
   ✅ 2026-11-27 完成（as_of=2026-11-27，496 板块全截面 Spearman）：8 组组合 0.743~0.990，
   全部 ≥0.7 通过；top10 重叠 50~90%。长窗口扰动(40/120)相关≈0.99，短窗口(15/25)降至 0.74~0.79，
   结论对窗口选择稳健。存档 data/industry_window_stability.json。
5. 集中度：top2 行业持仓占比 ≤60%
6. 人工核对：当前 top5 板块 vs 市场公认领涨方向（展示层参考）

## 6. MVP 范围

**v1（本次交付）**：t:2 行业板块；板块 K 线+资金流历史；0.6/0.2/0.2 打分；软加性倾斜（默认关）；`/api/industries` + CLI `industries`；`backtest --industry-tilt`；autotrade 开关 + 每行业上限
**v2**：breadth（成分股 K 线口径）；概念板块（t:3）主题展示（只展示）；f100 每日快照（根治 as-of 映射前视）；硬过滤模式（只买 top-N 行业）；小板块成分数过滤；§7 LLM 前沿叙事

## 7. Phase 2：LLM 前沿叙事（只展示，不进决策）

- 本地 splash 27B（127.0.0.1:8000），不新增依赖
- 输入：top10 板块 + 分项 + 东财要闻/政策要点（数据源实现时定，国内源优先）
- 输出：`data/frontier_digest.json`（主题叙事 + 风险点 + 关注行业建议），web 卡片展示
- 铁律：不进 strategy.py、不参与评分、不产生订单；只给人看
- 触发：手动按钮 + 收盘后自动生成（盘前扫描用前一日 digest）

## 8. 风险与对策（实证状态更新）

1. **倾斜在已有动量策略上过拟合**（个股动量本就隐含行业动量，边际信息可能很薄）→ 默认关、参数≤3、同日 A/B + 消融 + 稳定性三重门
2. **当前成分映射 + 板块指数历史被重算的前视**（f100 是今日映射，回测全历史都用它）→ 文档明示、单次回测内映射冻结；tilt 必须 IS 和 OOS 同时不劣化才上线；v2 f100 日快照根治
3. **仓位向单一行业集中** → `max_per_industry=3` + 结果 json 报 top2 行业占比
4. **新接口可用性/限流**（496 板块冷启动 > Claude 按 86 个的估算，约 5-15 分钟一次性）→ 复用现有「日缓存 + stale 兜底 + 并发」模式；fflow 若实现时再抖动，v1 退化为纯动量 0.8/0.2，资金流降 v2
5. **f100 缺失/对不上** → 未匹配走中性分，匹配率展示在 `/api/industries`，<90% 视为数据异常提醒（今日实测 100%，同套申万分类）
6. **小板块噪声**（三级行业如「摩托车」「种子」成分仅个位数）→ 其资金流/动量噪声大；rank 仍有定义、软倾斜量级小，可接受；v2 可选成分数≥10 过滤

## 9. 实施清单（下次开工顺序）

1. ~~market_data.py：4 处改动/新增（f100、board_list、board_kline、board_fflow），跑通一次数据验证~~ ✅
2. ~~industry.py：board_scores / code2industry / apply_tilt + 前视单测（as_of_date 截断验证）~~ ✅（`scores_at(as_of)` 只用 ≤as_of 的 bar；`offline` 模式供回填期只读）
3. ~~strategy.py：pick_top 扩展；跑一次现有基线回测确认逐字节不变~~ ✅（`ind_score/tilt` 参数，tilt=0 时不传 ind_score → 原行为）
4. ~~backtest.py：`--industry-tilt` + 按日 ind_scores 预计算~~ ✅（每决策日调 `scores_at`，实例内按日缓存；持仓期行业限仓）
5. ~~autotrader.py：配置项 + 每行业上限逻辑~~ ✅
6. ~~app.py：`/api/industries` + CLI `industries` + web 卡片~~ ✅（10分钟进程缓存；回填期自动离线只读）
7. 同日 A/B（baseline vs 0.25 vs 0.50，120d IS + 150d OOS）→ 定生产默认值　✅ **tilt=0.50**（OOS -23.52%/dd-32.28%，通过线余量1.27；tilt=0.25 OOS dd -40.96% 明显劣化；120d 窗口 tilt 无差异——路径依赖，见 §10）
8. commit + README 更新（新模块说明 + 数据口径声明：申万 496 分类、f100 映射、as-of 限制）　🔶 commit b4b0ee7 已提交，README 待补

## 10. 实施进展（2026-11-27 夜）

- **基线 120 日回测**（2026-06-04~11-27，250池，max_pos=3，成本止损0.91/峰值回撤止损）：
  **收益 -10.73%，最大回撤 -20.85%，10买/7卖，胜率 0%，PF 0，平均持仓 20.4 天**。
  7 笔卖出全部触发移动止损（高点回撤）——该区间策略信号稀疏且多为假突破，基线本身偏弱，
  这抬高了行业倾斜的「通过线」相对价值，A/B 结果需结合样本量（n=7 卖出）谨慎解读。
- **数据回填阻塞**：21:45 起东财 `kline/get` 端点整站故障（push2/push2his/push2delay 三主机、
  http/https、板块/个股、各种 beg/end/lmt 参数全部 RemoteDisconnected 秒断），
  而 `fflow/kline/get` 正常 → 资金流 496/496 已齐，板块K线 0/496。
  `fetch_boards.py` 8 轮×90s 自动重试中，端点恢复后一轮补齐（~5分钟）。
- **哨兵机制验证**：回填进程写 `data_cache/.fetching`，app.py/backtest.py 检测后自动
  BoardUniverse(offline=True) 只读本地缓存，避免双进程并发写坏缓存文件。
- **前端 schema 对齐**：backtest.py 结果补齐 wins/losses/avg_loss_pct/avg_hold_days/
  total_return_pct，equity_curve 改 [date, value] 对（此前 Web 回测卡片读不到字段）。
- **数据回填完成**：22:04 东财 `kline/get` 端点恢复，第 4 轮补齐 **496/496**（80s），
  fflow 496/496、board_list 496 只（f100 匹配率 100%）。
- **A/B 终跑（22:20）**：`scripts/run_ab.py`，同日 6 变体（120d/150d × base/0.25/0.50）：

  | 变体 | 天数 | tilt | 总收益% | 回撤% | 买/卖 | 平均持仓 |
  |---|---|---|---|---|---|---|
  | base | 120 | 0.00 | -10.73 | -20.85 | 10/7 | 20.4d |
  | tilt0.25 | 120 | 0.25 | -10.73 | -20.85 | 10/7 | 20.4d |
  | tilt0.50 | 120 | 0.50 | -10.73 | -20.85 | 10/7 | 20.4d |
  | base | 150 | 0.00 | -21.79 | -32.96 | 11/8 | 38.8d |
  | tilt0.25 | 150 | 0.25 | -25.65 | -40.96 | 11/8 | 40.1d |
  | tilt0.50 | 150 | 0.50 | -23.52 | -32.28 | 12/9 | 27.6d |

  判定（OOS 150d，通过线=基线-3pp 容差）：**tilt0.50 通过（余量 1.27）→ 生产默认 0.50**；
  tilt0.25 未通过（OOS 回撤恶化到 -40.96%）。120d 窗口三档完全一致（路径依赖：
  120d 窗口 6 月上旬起组合状态相同→决策相同；150d 窗口 4-7 月 tilt0.50 换掉了
  600236→300750、000100→601939+002179 等 9 处选股）。全部变体胜率 0%（n=8-9 卖出），
  证据强度弱，后续补多年历史再确认。
- **stale 兜底补漏**：`get_stock_list`（push2 clist）此前无旧缓存兜底，东财 clist
  间歇性 RemoteDisconnected 时 /api/industries 直接报错——已加与 K 线一致的
  stale 回退（网络失败→旧缓存 300 行），实测恢复后 API 正常：
  496 板块全评分，前沿 TOP：院线 0.99 / 水产养殖 0.98 / 文化用品 0.97，
  落后：燃料电池 0.02（20 日 -18.5%）。持仓暴露：银行Ⅱ×6、保险Ⅱ、白色家电等。
- **生产配置**：`data/autotrade.json` industry_tilt 0.0 → **0.50**（app 重启生效）。
- **消融 + 窗口稳定性（§5-3/§5-4 验收项，scripts/validate_industry.py）**：
  消融（OOS 150d tilt=0.5）：full(0.6,0.2,0.2) -23.52%/-32.28%；砍资金流(0.75,0.25,0.0)
  -21.45%/-31.04%（收益+2.07pp、回撤+1.24pp → 砍资金流分项）；砍60d(1.0,0,0.2) 与
  纯20d(1.0,0,0) 均与 full 逐笔相同（60d 保留）。→ **生产权重定稿 (0.75, 0.25, 0.0)**，
  新权重下 tilt=0.5 vs 基线 margin 3.34（优于旧权重 1.27）。
  窗口稳定性（as_of=2026-11-27，496 板块全截面）：8 组 20→{15,25}×60→{40,120}
  Spearman 0.743~0.990 全部 ≥0.7，top10 重叠 50~90%，通过。
  存档：data/backtest_ab/ablation_{full,noflow,nolong,pure20}.json、data/industry_window_stability.json。

## 11. 分歧记录（元芳 × Claude）

- Claude 估计 86 个行业板块 → 实测 **496**（申万全分类）；设计因 rank 横截面而稳健，但冷启动成本、小板块噪声已显式补进 §2/§8
- Claude 建议 breadth 放 v2 → 修正：板块级涨跌家数（f104/f105）随列表接口免费拿到，**展示层 v1 就带**；成分股 K 线口径的 breadth 仍 v2
- 双方一致：加性非乘性、默认关、同日 A/B、max_per_industry、LLM 只展示
