# -*- coding: utf-8 -*-
"""历史回测引擎：验证选股策略的历史胜率与收益。

用法: python3 backtest.py [--days 120] [--stocks 250] [--max-pos 3] [--capital 1000000]
结果保存到 data/backtest_result.json（供 Web 界面展示）
"""
import argparse
import json
import os
import time

import market_data as md
import strategy as st

BASE = os.path.dirname(os.path.abspath(__file__))
FEE_BUY, FEE_SELL = 0.00025, 0.00075   # 佣金(买卖) + 印花税(卖出)


def run(days=120, n_stocks=250, max_pos=3, capital=1_000_000.0,
        cost_stop=None, peak_stop=None, atr_mult=None):
    if cost_stop is None:
        cost_stop = st.COST_STOP
    if peak_stop is None:
        peak_stop = st.STOP_LOSS
    t0 = time.time()
    print("== 选股策略回测 ==")
    print("[1/4] 获取股票池(按市值前%d只)..." % n_stocks)
    pool = md.get_stock_list(limit=n_stocks)
    codes = [c[0] for c in pool]
    names = {c[0]: c[1] for c in pool}
    print("     股票池: %d 只" % len(codes))

    need_days = days + st.MA_LONG + 40
    print("[2/4] 拉取历史K线(%d个交易日)..." % need_days)
    rows_map = md.fetch_klines(codes, days=need_days)
    # 盘中运行时剔除当日未完成bar，保证回测口径=完整交易日（收盘后重跑自动纳入今日）
    today_str = time.strftime("%Y-%m-%d")
    if not md.market_closed_today():
        rows_map = {c: (r[:-1] if r[-1]["date"] == today_str else r)
                    for c, r in rows_map.items()}
    print("     成功获取: %d 只 (耗时%.0fs)" % (len(rows_map), time.time() - t0))
    if len(rows_map) < max(10, n_stocks * 0.1):
        raise SystemExit("K线数据不足，请检查网络")

    # 统一交易日序列（取交集）
    all_dates = sorted(set(d for rows in rows_map.values() for d in (r["date"] for r in rows[-need_days:])))
    test_start_idx = max(0, len(all_dates) - days)
    test_dates = all_dates[test_start_idx:]
    date_pos = {d: i for i, d in enumerate(test_dates)}
    print("[3/4] 回测区间: %s ~ %s (%d个交易日)" % (test_dates[0], test_dates[-1], len(test_dates)))

    # 每只股票在测试期内的 bar 下标表（按测试日期对齐）
    idx_of = {c: {} for c in rows_map}
    date_lookup = {c: {r["date"]: j for j, r in enumerate(rows_map[c])} for c in rows_map}

    cash, positions, trades = capital, {}, []
    equity_curve = []          # [(date, equity)]
    wins, losses = 0, 0
    win_pcts, loss_pcts, hold_days_list = [], [], []

    def index_of(code, date):
        return date_lookup[code].get(date)

    for t, date in enumerate(test_dates):
        prev_date = test_dates[t - 1] if t > 0 else None

        # ---------- 1) 开盘卖出（移动止损 / 时间止盈） ----------
        for code in list(positions):
            pos = positions[code]
            j = index_of(code, date)
            if j is None:
                continue                     # 停牌，继续持有
            bar = rows_map[code][j]
            pos["history"].append(bar)
            should_sell, reason = st.check_exit(pos["history"], pos["buy_price"],
                                                cost_stop, peak_stop, atr_mult)
            if not should_sell and t == len(test_dates) - 1:
                should_sell, reason = True, "回测结束平仓"
            if should_sell:
                px = bar["open"]
                gross = px * pos["shares"]
                fee = gross * FEE_SELL
                cash += gross - fee
                pnl_pct = (px / pos["buy_price"]) - 1.0
                (win_pcts if pnl_pct >= 0 else loss_pcts).append(pnl_pct)
                wins += pnl_pct >= 0
                losses += pnl_pct < 0
                hold_days_list.append(len(pos["history"]) - 1)
                trades.append({"date": date, "code": code, "name": names.get(code, ""),
                               "side": "sell", "price": round(px, 2), "shares": pos["shares"],
                               "pnl_pct": round(pnl_pct * 100, 2), "reason": reason})
                del positions[code]

        # ---------- 2) 开盘买入（昨日收盘信号，今日开盘执行） ----------
        if prev_date:
            held = set(positions)
            cands = st.pick_top(rows_map, lambda c: date_lookup[c].get(prev_date), names=names)
            for code, score, reason in cands:
                if len(positions) >= max_pos or code in held:
                    continue
                j = index_of(code, date)
                if j is None:
                    continue                 # 今日停牌，放弃
                bar = rows_map[code][j]
                equity_now = cash + sum(p["shares"] * p["last_close"] for p in positions.values())
                alloc = min(equity_now / max_pos, cash)
                if alloc < 20000:            # 单笔最低2万
                    continue
                shares = int(alloc / bar["open"] / 100) * 100
                if shares < 100:
                    continue
                cost = shares * bar["open"]
                fee = cost * FEE_BUY
                cash -= cost + fee
                positions[code] = {"shares": shares, "buy_price": bar["open"],
                                   "last_close": bar["close"], "history": [bar],
                                   "signal_score": round(score, 3), "reason": reason}
                trades.append({"date": date, "code": code, "name": names.get(code, ""),
                               "side": "buy", "price": round(bar["open"], 2), "shares": shares})

        # ---------- 3) 收盘估值 ----------
        equity = cash
        last_closes = {}
        for code, pos in positions.items():
            j = index_of(code, date)
            px = rows_map[code][j]["close"] if j is not None else pos["last_close"]
            pos["last_close"] = px
            last_closes[code] = px
            equity += px * pos["shares"]
        equity_curve.append([date, round(equity, 2)])

    print("[4/4] 统计结果...")
    total_pnl_pct = equity_curve[-1][1] / capital - 1.0 if equity_curve else 0.0
    peak, mdd = 0, 0
    for _, eq in equity_curve:
        peak = max(peak, eq)
        mdd = min(mdd, eq / peak - 1)

    n_trades = len(win_pcts) + len(loss_pcts)
    result = {
        "period": [test_dates[0], test_dates[-1]],
        "n_days": len(test_dates),
        "universe": len(rows_map),
        "capital": capital,
        "final_equity": round(equity_curve[-1][1], 2) if equity_curve else capital,
        "total_return_pct": round(total_pnl_pct * 100, 2),
        "max_drawdown_pct": round(mdd * 100, 2),
        "n_trades": n_trades,
        "win_rate_pct": round(wins / n_trades * 100, 1) if n_trades else None,
        "wins": wins, "losses": losses,
        "avg_win_pct": round(sum(win_pcts) / len(win_pcts) * 100, 2) if win_pcts else 0.0,
        "avg_loss_pct": round(sum(loss_pcts) / len(loss_pcts) * 100, 2) if loss_pcts else 0.0,
        "profit_factor": round(sum(win_pcts) / abs(sum(loss_pcts)), 2) if loss_pcts and sum(loss_pcts) != 0 else None,
        "avg_hold_days": round(sum(hold_days_list) / len(hold_days_list), 1) if hold_days_list else None,
        "trades": trades[-40:],
        "equity_curve": equity_curve,
    }

    os.makedirs(os.path.join(BASE, "data"), exist_ok=True)
    with open(os.path.join(BASE, "data", "backtest_result.json"), "w") as f:
        json.dump(result, f, ensure_ascii=False, indent=1)

    print()
    print("=" * 52)
    print("回测区间      : %s ~ %s (%d个交易日)" % (test_dates[0], test_dates[-1], len(test_dates)))
    print("股票池        : %d 只(市值前%d)" % (len(rows_map), n_stocks))
    print("-" * 52)
    print("期初资金      : {:>14,.0f}".format(capital))
    print("期末资产      : {:>14,.0f}".format(result["final_equity"]))
    print("总收益率      : %+.2f%%" % result["total_return_pct"])
    print("最大回撤      : %.2f%%" % result["max_drawdown_pct"])
    print("-" * 52)
    print("交易次数      : %d (胜%d / 负%d)" % (n_trades, wins, losses))
    print("胜率          : %s%%" % ("%.1f" % result["win_rate_pct"] if n_trades else "N/A"))
    print("平均盈利      : +%.2f%%   平均亏损: %.2f%%" % (result["avg_win_pct"], result["avg_loss_pct"]))
    print("盈亏比(PF)    : %s" % ("%.2f" % result["profit_factor"] if result["profit_factor"] else "N/A"))
    print("平均持仓天数  : %s" % result["avg_hold_days"])
    print("=" * 52)
    print("(含费用: 佣金万2.5 + 卖出印花税万7.5; 结果已存 data/backtest_result.json)")
    return result


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=120, help="回测最近N个交易日")
    ap.add_argument("--stocks", type=int, default=250)
    ap.add_argument("--max-pos", type=int, default=3)
    ap.add_argument("--capital", type=float, default=1_000_000)
    ap.add_argument("--cost-stop", dest="cost_stop", type=float, default=None,
                    help="成本止损比例，如0.97=跌破成本3%%离场（默认取strategy.COST_STOP）")
    ap.add_argument("--peak-stop", dest="peak_stop", type=float, default=None,
                    help="高点回撤止损比例，如0.94=距高点6%%离场（默认取strategy.STOP_LOSS）")
    ap.add_argument("--atr-mult", dest="atr_mult", type=float, default=None,
                    help="波动自适应止损: 止损=高点-N*ATR14(只收紧不放松)。如3.0；不传=固定回撤口径")
    a = ap.parse_args()
    run(a.days, a.stocks, a.max_pos, a.capital, a.cost_stop, a.peak_stop, a.atr_mult)
