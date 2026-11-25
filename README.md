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
- **CLI** (no browser needed): `picks` / `status` / `buy <code>` / `sell <code>` / `stopcheck`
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

## Data sources

| Use | Endpoint | Notes |
| --- | --- | --- |
| Real-time quotes | qt.gtimg.cn (Tencent) | ~3–5 s delay, free, no auth |
| Historical K-line / stock list | push2.eastmoney.com (Eastmoney) | forward-adjusted daily bars; local cache in `data_cache/` (day-valid) |

## Architecture

```
stock-sim/
├── market_data.py   # data layer: real-time + historical, caching, concurrent fetch
├── strategy.py      # multi-factor screening + exit rules (pure Python, no numpy)
├── backtest.py      # backtest engine → data/backtest_result.json
├── portfolio.py     # paper account: trades/valuation/stops, persisted to data/portfolio.json
└── app.py           # Flask web UI + CLI entry
```

## Known limitations

- Universe ≈ top ~300 stocks by market cap (ST stocks are naturally excluded by the list API); small caps out of scope
- Paper fills use the live price at click time vs backtest fills at next-day open — a small basis difference
- Suspend / limit-up handling: suspended days skipped in backtests; limit-up assumed filled at open (idealized)
- Intraday K-line: signals use the last completed trading day until 15:05, then include today's bar; intraday cache TTL 1 h; stale-cache fallback keeps universe coverage when the network fails

---

中文摘要：A股多因子选股 + 历史回测 + 百万虚拟资金模拟盘。仅依赖 flask + requests。选股四条件（多头排列/动量/量能/低波），卖出用网格扫描+样本外验证选定的移动止损（0.91/0.88）。近120日回测 −9.1%（胜率45.5%），样本外150日 +22.5%。
