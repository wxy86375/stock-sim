# -*- coding: utf-8 -*-
"""行业前沿验收补项（docs/industry-frontier-plan.md §5 第3、4条）：

1. 消融：板块打分的分项（资金流 / 长窗口动量）在 OOS 是否有贡献
   - full      (0.6, 0.2, 0.2)  与已归档 tilt0.50_150d 同口径
   - noflow    (0.75, 0.25, 0.0) 砍资金流，动量权重归一
   - nolong    (1.0, 0.0, 0.2)  砍60日动量
   均 tilt=0.5、150d OOS。判据：某分项变体 OOS 不劣于 full（收益/回撤各 ≥）→ 该分项可砍
2. 窗口稳定性：动量窗口 20→{15,25}、60→{40,120}，全部组合 vs 基线(20,60)
   在最新完成交易日的全板块横截面 Spearman rank 相关 + top10 重叠率
   判据：Spearman ≥ 0.7（计划文档口径）

用法: python3 scripts/validate_industry.py
"""
import json
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
import backtest as bt  # noqa: E402
import industry as ind  # noqa: E402

AB_DIR = os.path.join(BASE, "data", "backtest_ab")
os.makedirs(AB_DIR, exist_ok=True)

ABLATION = [
    ("ablation_full", (0.6, 0.2, 0.2)),
    ("ablation_noflow", (0.75, 0.25, 0.0)),
    ("ablation_nolong", (1.0, 0.0, 0.2)),
]
WINDOWS = [(s, l) for s in (15, 20, 25) for l in (40, 60, 120) if (s, l) != (20, 60)]


def spearman(a, b):
    """a/b: {key: score}，共同key上求Spearman(=rank后的Pearson)。"""
    keys = [k for k in a if k in b and a[k] is not None and b[k] is not None]
    if len(keys) < 30:
        return None, len(keys)
    ra = ind._rank_map([a[k] for k in keys])
    rb = ind._rank_map([b[k] for k in keys])
    xa = [ra[a[k]] for k in keys]
    xb = [rb[b[k]] for k in keys]
    ma, mb = sum(xa) / len(xa), sum(xb) / len(xb)
    cov = sum((x - ma) * (y - mb) for x, y in zip(xa, xb))
    va = sum((x - ma) ** 2 for x in xa) ** 0.5
    vb = sum((y - mb) ** 2 for y in xb) ** 0.5
    if va == 0 or vb == 0:
        return None, len(keys)
    return cov / (va * vb), len(keys)


def main():
    # ---------- 1. 消融（OOS 150d, tilt=0.5） ----------
    print("=" * 70)
    print("【消融】OOS 150d, tilt=0.5，分项砍除对比")
    ab_rows = {}
    for label, w in ABLATION:
        print("-" * 70, flush=True)
        r = bt.run(days=150, industry_tilt=0.5, industry_weights=w)
        dst = os.path.join(AB_DIR, "%s.json" % label)
        with open(dst, "w") as f:
            json.dump(r, f, ensure_ascii=False)
        ab_rows[label] = r
        print("  -> %s 已存档" % dst, flush=True)
    print("-" * 70)
    print("%-16s %5s %9s %9s %7s %7s" % ("变体", "权重", "总收益%", "回撤%", "买/卖", "PF"))
    for label, w in ABLATION:
        r = ab_rows[label]
        print("%-16s %-5s %9.2f %9.2f %7s %7.2f"
              % (label, str(list(w)), r["total_return_pct"], r["max_drawdown_pct"],
                 "%d/%d" % (r["n_trades"] - r["n_sells"], r["n_sells"]), r["profit_factor"]))
    full = ab_rows["ablation_full"]
    print("  判据: 变体收益与回撤均 ≥ full → 该分项可砍")
    for label, w in ABLATION[1:]:
        r = ab_rows[label]
        ok = (r["total_return_pct"] >= full["total_return_pct"]
              and r["max_drawdown_pct"] >= full["max_drawdown_pct"])
        print("  %-15s %s (Δ收益 %+.2fpp, Δ回撤 %+.2fpp)"
              % (label, "可砍(无贡献)" if ok else "有贡献,保留",
                 r["total_return_pct"] - full["total_return_pct"],
                 r["max_drawdown_pct"] - full["max_drawdown_pct"]))

    # ---------- 2. 窗口稳定性（最新完成交易日横截面） ----------
    print("=" * 70)
    print("【窗口稳定性】动量窗口组合 vs 基线(20,60)，最新完成交易日")
    base_uni = ind.BoardUniverse()
    dates = base_uni.kl_dates()
    as_of = min(d[-1] for d in dates)
    base_scores = base_uni.scores_at(as_of)
    base_rank = {bk: v["score"] for bk, v in base_scores.items()
                 if v and v["score"] is not None}
    base_top10 = sorted(base_rank, key=lambda k: -base_rank[k])[:10]
    print("  as_of=%s 计分板块=%d 基线top10: %s"
          % (as_of, len(base_rank),
             ",".join(base_uni.bk2name.get(b, b) for b in base_top10)))
    ws_rows = []
    for s, l in WINDOWS:
        u = ind.BoardUniverse(quiet=True, short_win=s, long_win=l)
        sc = u.scores_at(as_of)
        alt_rank = {bk: v["score"] for bk, v in sc.items()
                    if v and v["score"] is not None}
        rho, n = spearman(base_rank, alt_rank)
        alt_top10 = set(sorted(alt_rank, key=lambda k: -alt_rank[k])[:10])
        overlap = len(set(base_top10) & alt_top10) / 10.0
        ws_rows.append({"windows": [s, l], "spearman": rho, "n_common": n,
                        "top10_overlap": overlap})
        print("  窗口(%2d,%3d)  Spearman=%s  top10重叠=%.0f%%"
              % (s, l, ("%.3f" % rho) if rho is not None else "NA", overlap * 100))
    ok_all = all(r["spearman"] is not None and r["spearman"] >= 0.7 for r in ws_rows)
    print("  判据: 全部组合 Spearman ≥ 0.7 → %s" % ("通过" if ok_all else "未通过"))
    out = {"as_of": as_of, "gate": 0.7, "pass": ok_all,
           "base_top10": [base_uni.bk2name.get(b, b) for b in base_top10],
           "rows": ws_rows}
    with open(os.path.join(BASE, "data", "industry_window_stability.json"), "w") as f:
        json.dump(out, f, ensure_ascii=False)
    print("  已存档 data/industry_window_stability.json")


if __name__ == "__main__":
    main()
