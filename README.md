# A-Share Multi-Factor Stock Screener & Paper-Trading Simulator

Real-time quotes + multi-factor stock selection + simulated portfolio trading (¥1,000,000 virtual capital), with a full historical backtester. Built for the A-share market (Shanghai/Shenzhen). Only two runtime dependencies: `flask` and `requests`.

## Quick start

```bash
pip3 install flask requests
python3 backtest.py    # ① run historical backtest first (win rate, P/L ratio, ~2 min)
python3 app.py         # ② start web UI at http://127.0.0.1:8765
```

## Features

- **Web dashboard**: live portfolio valuation, backtest statistics with equity curve, factor-based picks with per-stock buy rationale, one-click paper buy/sell, trailing-stop check
- **Industry frontier overlay**: cross-sectional ranking of all 496 Shenwan industry boards (momentum + main-fund-flow), optional buy-side tilt (`--industry-tilt`) and per-industry position cap (`max_per_industry`) — passed the IS/OOS A/B gate on 2026-11-27, production default `tilt=0.5`
- **CLI** (no browser needed): `picks` / `status` / `buy <code>` / `sell <code>` / `stopcheck` / `industries`
- **Backtester**: long-window backtests with commission + stamp-duty modeling, out-of-sample validation, parameter comparison
- **Transparent, auditable strategy** — every rule is plain code, no black box

## Strategy rules (transparent & auditable)

**Entry signals** (evaluated after each daily close, executed at next open — no lookahead bias):
1. Trend: `close > MA20 > MA60`
2. Momentum: 20-day return > 0 and 5-day return > 0
3. Volume: same-day volume ratio ≥ 1.1, 5-day average daily turnover > ¥100M
4. Volatility: 20-day std of daily returns < 4%

**Exits**:
- Entry: T+1 open price (backtest) / live price (paper trading)
- Trailing stop: price ≤ max(cost × 0.91, peak × 0.88) → exit
- Time stop: after ≥ 5 trading days, drawdown > 7% from in-position high → exit

**Stop parameters**: grid-searched and out-of-sample validated (2026-11). Old defaults (0.97/0.94) were over-tight and got whipsawed by daily noise — 120d backtest −28%, 28% win rate. New defaults **COST_STOP=0.91 / STOP_LOSS=0.88**: 120d −9.1% (45.5% win rate), 60d out-of-sample +2.9%, 150d out-of-sample **+22.5%** (old params: +2.8% over the same window; max drawdown −39% → −22%). Reproduce the comparison: `python3 backtest.py --cost-stop 0.97 --peak-stop 0.94`.

**Costs**: commission 0.025% (both sides) + stamp duty 0.075% (sell side).

## Industry frontier (行业前沿)

Optional overlay that ranks **all 496 Shenwan (申万) industry boards** cross-sectionally, then tilts stock picks toward the leading industries. Design & data validation: `docs/industry-frontier-plan.md`.

- **Score** (per board, daily): `0.75 × rank(20d momentum) + 0.25 × rank(60d momentum)` — cross-sectional percentile over all boards, no lookahead (as-of cutoff; verified by unit test). Originally also `0.2 × rank(main-fund net inflow)`; the flow term was cut on 2026-11-27 after OOS ablation (no-flow variant: -21.45% vs -23.52% return, DD -31.04% vs -32.28% on 150d OOS at tilt 0.5). The fflow pipeline is kept — the flow term is still shown in the display layer.
- **Buy-side tilt** (additive, non-multiplicative): `adjusted_score = stock_factor_score + tilt × (board_percentile − 0.5)`, applied inside `pick_top` before ranking; `tilt=0` is byte-identical to the original strategy
- **Risk guards**: `max_per_industry` (default 3 — max N slots per industry) and the A/B gate: a tilt value only ships as default if it passes `OOS return ≥ baseline − 3pp AND OOS max-DD ≥ baseline − 3pp AND PF ≥ baseline − 0.15` on 150d out-of-sample, with IS(120d)/OOS(150d) both reported (`scripts/run_ab.py`). **2026-11-27 verdict**: grid {0.05, 0.10} was byte-identical to baseline (factor scale 0.1–0.7), so the grid widened to {0.25, 0.50}: tilt 0.50 passed (OOS −23.52% vs baseline −21.79%, DD −32.28% vs −32.96%), tilt 0.25 failed (DD −40.96%) → **production default `industry_tilt=0.5`** (data/autotrade.json, re-read on every scan). **2026-11-27 ablation follow-up**: score weights finalized at (0.75, 0.25, 0.0) — the fund-flow term showed no OOS contribution and was cut; under the new weights tilt 0.5's gate margin is 3.34 vs baseline (better than 1.27 under old weights), and the window-stability check passed (Spearman 0.743–0.990 ≥ 0.7 across all 20→{15,25}×60→{40,120} perturbations). See `scripts/validate_industry.py`. Caveat: n=8–9 sells, 0% win rate on all variants — re-validate once multi-year history is available
- **Data**: Eastmoney board K-lines (`90.BKxxxx`, ~100 bars, one-time cold start ≈ 5–15 min) + board fund-flow (`fflow/kline/get`), cached in `data_cache/` and refreshed daily by `scripts/fetch_boards.py` (multi-round retry; writes a `.fetching` sentinel so other processes read cache-only while a backfill runs)
- **Usage**:
  ```bash
  python3 backtest.py --industry-tilt 0.05   # A/B variant
  python3 app.py industries                  # live frontier + portfolio exposure (also GET /api/industries, Web 行业前沿 card)
  python3 scripts/run_ab.py                  # IS+OOS grid, auto pass/fail verdict, archived to data/backtest_ab/
  ```
- **Known limits**: industry membership is a current snapshot (f100) applied to history — acceptable for a soft tilt, not for point-in-time research; small boards (single-digit constituents) are noisier, mitigated by the rank cross-section; the LLM dashboard card is display-only and never enters signals

## Data sources

| Use | Endpoint | Notes |
| --- | --- | --- |
| Real-time quotes | qt.gtimg.cn (Tencent) | ~3–5 s delay, free, no auth |
| Historical K-line / stock list | push2.eastmoney.com (Eastmoney) | forward-adjusted daily bars; local cache in `data_cache/` (day-valid) |
| Industry board K-line / fund-flow / f100 membership | push2his/push2.eastmoney.com (Eastmoney) | `90.BKxxxx` secids; ~100 bars + ~100 fund-flow days; daily refresh by `scripts/fetch_boards.py` |

## Architecture

```
stock-sim/
├── market_data.py   # data layer: real-time + historical, caching, concurrent fetch
├── industry.py      # industry frontier: board scores (momentum+fund-flow), f100 mapping, tilt
├── strategy.py      # multi-factor screening + exit rules (pure Python, no numpy)
├── backtest.py      # backtest engine → data/backtest_result.json
├── portfolio.py     # paper account: trades/valuation/stops, persisted to data/portfolio.json
├── app.py           # Flask web UI + CLI entry
└── scripts/
    ├── fetch_boards.py  # one-time / daily board data backfill (retry + .fetching sentinel)
    └── run_ab.py        # IS/OOS A/B grid: baseline vs industry tilt, auto verdict
```

## Known limitations

- Universe ≈ top ~300 stocks by market cap (ST stocks are naturally excluded by the list API); small caps out of scope
- Paper fills use the live price at click time vs backtest fills at next-day open — a small basis difference
- Suspend / limit-up handling: suspended days skipped in backtests; limit-up assumed filled at open (idealized)
- Intraday K-line: signals use the last completed trading day until 15:05, then include today's bar; intraday cache TTL 1 h; stale-cache fallback keeps universe coverage when the network fails

---

中文摘要：A股多因子选股 + 历史回测 + 百万虚拟资金模拟盘。仅依赖 flask + requests。选股四条件（多头排列/动量/量能/低波），卖出用网格扫描+样本外验证选定的移动止损（0.91/0.88）。近120日回测 −9.1%（胜率45.5%），样本外150日 +22.5%。可选「行业前沿」叠加：496申万行业横截面打分（动量0.8/资金流0.2），买入端软倾斜+每行业限仓，2026-11-27 通过 IS/OOS A/B 闸门后生产默认 tilt=0.5（详见「Industry frontier」节与 docs/industry-frontier-plan.md）。
