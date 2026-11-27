# -*- coding: utf-8 -*-
"""历史回测引擎：验证选股策略的历史胜率与收益。

用法: python3 backtest.py [--days 120] [--stocks 250] [--max-pos 3] [--capital 1000000]
                           [--cost-stop 0.09] [--peak-stop 0.10] [--atr-mult 2.5]
                           [--industry-tilt 0.0] [--max-per-ind 3]
结果保存到 data/backtest_result.json（供Web界面展示）

行业前沿倾斜（可选，默认关闭=原策略）：个股得分 += tilt*(板块得分-0.5)，
板块得分 = 0.6*rank(20日动量) + 0.2*rank(60日动量) + 0.2*rank(20日主力净买入强度)
（板块横截面百分位，评分与数据口径见 industry.py 与 docs/industry-frontier-plan.md）。
口径注记：个股→行业映射用当日申万分类(f100)作用于全历史回测；
板块指数历史由东财按当前成分维护（文档明示的前视，v2 以 f100 快照根治）。
"""
import argparse
import json
import os
import time
from collections import Counter

import market_data as md
import strategy as st
import industry as ind_mod

BASE = os.path.dirname(os.path.abspath(__file__))
FEE_BUY, FEE_SELL = 0.00025, 0.00075   # 佣金(买/卖) + 印花税(卖)


def run(days=120, n_stocks=250, max_pos=3, capital=1_000_000.0,
        cost_stop=None, peak_stop=None, atr_mult=None,
        industry_tilt=0.0, max_per_ind=3, industry_weights=None):
    if cost_stop is None:
        cost_stop = st.COST_STOP
    if peak_stop is None:
        peak_stop = st.STOP_LOSS
    t0 = time.time()
    print("== 选股策略回测 ==")
    print("[1/4] 获取股票池(市值前%d)..." % n_stocks)
    pool = md.get_stock_list(limit=n_stocks)
    codes = [c[0] for c in pool]
    names = {c[0]: c[1] for c in pool}
    print("     股票池: %d只" % len(codes))

    # 行业前沿（可选）：板块得分集 + 个股行业映射。tilt=0 时零开销，行为与原版一致
    uni = code2bk = None
    if industry_tilt > 0:
        print("[1.5] 加载行业板块数据(前沿评分，首次冷启动需拉496板块K线+资金流)...")
        # 板块回填进程运行期间(sentinel存在)走离线只读缓存，避免并发写冲突
        _sent = os.path.join(BASE, "data_cache", ".fetching")
        uni = ind_mod.BoardUniverse(offline=os.path.exists(_sent),
                                    weights=industry_weights)
        code2bk = uni.code_industry({c[0]: (c[4] if len(c) > 4 else "") for c in pool})
        n_map = sum(1 for v in code2bk.values() if v)
        print("     个股→行业映射: %d/%d (%.1f%%)" % (n_map, len(codes), 100.0 * n_map / max(1, len(codes))))

    need_days = days + st.MA_LONG + 40
    print("[2/4] 获取历史K线(%d个交易日)..." % need_days)
    rows_map = md.fetch_klines(codes, days=need_days)
    # 预热窗口: 用前 MA_LONG 根bar建立MA20/60与ATR
    warmup = st.MA_LONG
    print("     有效K线: %d只" % len(rows_map))

    # 构建统一交易日序列（取出现日期最多且连续的最后段）
    date_set = set()
    for rows in rows_map.values():
        for x in rows:
            date_set.add(x["date"])
    all_dates = sorted(date_set)
    test_dates = all_dates[-days:]
    print("[3/4] 回测区间: %s ~ %s (%d个交易日)" % (test_dates[0], test_dates[-1], len(test_dates)))

    # 每只股票 date->index
    date_lookup = {}
    for code, rows in rows_map.items():
        date_lookup[code] = {x["date"]: i for i, x in enumerate(rows)}

    positions = {}   # code -> {shares, cost, peak, entry_date}
    cash = capital
    trades = []
    equity_curve = []
    hold_days = []

    def index_of(code, date):
        return date_lookup.get(code, {}).get(date)

    def equity_of(date):
        v = cash
        for code, p in positions.items():
            i = index_of(code, date)
            px = rows_map[code][i]["close"] if i is not None else p["cost"]
            v += p["shares"] * px
        return v

    prev_date = None
    for t_idx, date in enumerate(test_dates):
        # ---------- 1) 开盘：先处理止损/止盈（用当日open，与生产 check_exit 同口径） ----------
        for code in list(positions.keys()):
            i = index_of(code, date)
            if i is None:
                continue
            bar = rows_map[code][i]
            p = positions[code]
            o = bar["open"]
            if o <= 0:
                continue
            pos_rows = p["history"] + [bar]
            should, reason = st.check_exit(pos_rows, p["cost"], cost_stop=cost_stop,
                                           peak_stop=peak_stop, atr_mult=atr_mult)
            if should:
                fee = o * p["shares"] * FEE_SELL
                cash += o * p["shares"] - fee
                pnl = o / p["cost"] - 1.0
                trades.append({"date": date, "code": code, "side": "sell", "price": round(o, 2),
                               "shares": p["shares"], "pnl_pct": round(pnl * 100, 2),
                               "reason": reason})
                hold_days.append(t_idx - p.get("entry_t", t_idx))
                del positions[code]

        # ---------- 2) 开盘买入（前收信号，今日开盘执行） ----------
        if prev_date:
            held = set(positions)
            ind_map = None
            if uni is not None:
                sc = uni.scores_at(prev_date)
                ind_map = {c: sc[bk]["score"] for c, bk in code2bk.items()
                           if bk and sc.get(bk) and sc[bk].get("score") is not None}
            cands = st.pick_top(rows_map, lambda c: date_lookup[c].get(prev_date), names=names,
                                ind_score=ind_map, tilt=industry_tilt if ind_map else 0.0)
            ind_held = {}
            if industry_tilt and code2bk:
                for c in positions:
                    bk = code2bk.get(c)
                    if bk:
                        ind_held[bk] = ind_held.get(bk, 0) + 1
            for code, score, reason in cands:
                if len(positions) >= max_pos or code in held:
                    continue
                if industry_tilt:
                    bk = code2bk.get(code)
                    if bk and ind_held.get(bk, 0) >= max_per_ind:
                        continue
                j = index_of(code, date)
                if j is None:
                    continue
                bar = rows_map[code][j]
                o = bar["open"]
                if o <= 0:
                    continue
                slot = cash / max(1, max_pos - len(positions))
                shares = int(slot * 0.995 / (o * (1 + FEE_BUY)) // 100) * 100
                if shares < 100:
                    continue
                cost = o * shares * (1 + FEE_BUY)
                cash -= cost
                positions[code] = {"shares": shares, "cost": o, "peak": bar["high"],
                                   "entry_date": date, "entry_t": t_idx, "history": [bar]}
                trades.append({"date": date, "code": code, "side": "buy", "price": round(o, 2),
                               "shares": shares, "pnl_pct": 0.0, "reason": "买入(前收信号)"})

        # ---------- 3) 收盘：更新peak，记录净值 ----------
        for code, p in positions.items():
            i = index_of(code, date)
            if i is not None:
                p["peak"] = max(p["peak"], rows_map[code][i]["high"])
        equity_curve.append({"date": date, "equity": round(equity_of(date), 2)})
        prev_date = date

    # 期末清仓估值（按最后收盘价）
    last_date = test_dates[-1]
    final_equity = equity_of(last_date)
    ret = final_equity / capital - 1.0

    # 最大回撤
    peak_eq, mdd = capital, 0.0
    for p in equity_curve:
        peak_eq = max(peak_eq, p["equity"])
        mdd = min(mdd, p["equity"] / peak_eq - 1.0)

    # 卖出统计
    sells = [t for t in trades if t["side"] == "sell"]
    wins = [t for t in sells if t["pnl_pct"] > 0]
    losses = [t for t in sells if t["pnl_pct"] <= 0]
    gross_win = sum(t["pnl_pct"] for t in wins)
    gross_loss = -sum(t["pnl_pct"] for t in losses)

    result = {
        "ts": time.time(),
        "params": {"days": days, "n_stocks": n_stocks, "max_pos": max_pos,
                   "cost_stop": cost_stop, "peak_stop": peak_stop,
                   "atr_mult": atr_mult,
                   "industry_tilt": industry_tilt, "max_per_industry": max_per_ind,
                   "industry_weights": (list(industry_weights)
                                        if industry_weights else None)},
        "period": [test_dates[0], test_dates[-1]],
        "n_days": len(test_dates),
        "capital": capital,
        "final_equity": round(final_equity, 2),
        "total_return_pct": round(ret * 100, 2),
        "return_pct": round(ret * 100, 2),
        "max_drawdown_pct": round(mdd * 100, 2),
        "n_trades": len(trades),
        "n_sells": len(sells),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": round(len(wins) / len(sells) * 100, 1) if sells else 0.0,
        "profit_factor": round(gross_win / gross_loss, 2) if gross_loss > 0 else None,
        "avg_win_pct": round(gross_win / len(wins), 2) if wins else 0.0,
        "avg_loss_pct": round(-gross_loss / len(losses), 2) if losses else 0.0,
        "avg_hold_days": round(sum(hold_days) / len(hold_days), 1) if hold_days else 0.0,
        "industry": None,
        "trades": trades[-40:],
        "equity_curve": [[x["date"], x["equity"]] for x in equity_curve],
    }
    if industry_tilt and code2bk:
        cc = Counter(code2bk.get(t["code"]) for t in trades if t["side"] == "buy")
        cc = {k: v for k, v in cc.items() if k}
        tot = sum(cc.values())
        top2 = sum(sorted(cc.values(), reverse=True)[:2]) if tot else 0
        result["industry"] = {
            "industry_tilt": industry_tilt,
            "max_per_industry": max_per_ind,
            "n_industries": len(cc),
            "top2_industry_pct": round(top2 / tot * 100, 1) if tot else None,
        }

    os.makedirs(os.path.join(BASE, "data"), exist_ok=True)
    with open(os.path.join(BASE, "data", "backtest_result.json"), "w") as f:
        json.dump(result, f, ensure_ascii=False)

    print("[4/4] 结果:")
    print("  回测区间      : %s ~ %s" % (test_dates[0], test_dates[-1]))
    print("  期末权益      : %.0f (初始 %.0f)" % (final_equity, capital))
    print("  累计收益      : %+.2f%%" % (ret * 100))
    print("  最大回撤      : %.2f%%" % (mdd * 100))
    print("  交易次数(买/卖): %d / %d" % (len(trades) - len(sells), len(sells)))
    print("  胜率          : %.1f%%" % result["win_rate_pct"])
    print("  盈亏比(PF)    : %s" % ("inf" if result["profit_factor"] is None else result["profit_factor"]))
    if result["industry"]:
        ind = result["industry"]
        print("  行业倾斜        : %.2f (每行业≤%d只, 买入涉及%d个行业, 前2行业占买入%.1f%%)"
              % (ind["industry_tilt"], ind["max_per_industry"], ind["n_industries"],
                 ind["top2_industry_pct"] or 0.0))
    print("  耗时          : %.0fs" % (time.time() - t0))
    return result


if __name__ == "__main__":
    import strategy as st  # noqa: F811
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=120, help="回测交易日数(默认120)")
    ap.add_argument("--stocks", type=int, default=250, help="股票池大小(默认250)")
    ap.add_argument("--max-pos", dest="max_pos", type=int, default=3)
    ap.add_argument("--capital", type=float, default=1_000_000)
    ap.add_argument("--cost-stop", dest="cost_stop", type=float, default=None,
                    help="成本止损乘数(默认0.91, 即跌破成本9%离场)")
    ap.add_argument("--peak-stop", dest="peak_stop", type=float, default=None,
                    help="高点回撤止损乘数(默认0.88, 即距高点回撤12%离场)")
    ap.add_argument("--atr-mult", dest="atr_mult", type=float, default=None,
                    help="ATR波动自适应止损倍数(默认None=固定回撤口径)")
    ap.add_argument("--industry-tilt", dest="industry_tilt", type=float, default=0.0,
                    help="行业前沿倾斜强度(0=关闭, 建议0.05~0.10): score += tilt*(板块得分-0.5)")
    ap.add_argument("--max-per-ind", dest="max_per_ind", type=int, default=3,
                    help="启用倾斜时每行业最多持仓数(默认3)")
    a = ap.parse_args()
    run(a.days, a.stocks, a.max_pos, a.capital, a.cost_stop, a.peak_stop,
        a.atr_mult, industry_tilt=a.industry_tilt, max_per_ind=a.max_per_ind)
