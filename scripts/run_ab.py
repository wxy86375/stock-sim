# -*- coding: utf-8 -*-
"""行业倾斜 A/B 回测（同口径同日跑，对照 docs/industry-frontier-plan.md 通过线）。

变体: IS 120日 + OOS 150日 × [base, tilt 0.25, tilt 0.50]
（tilt 0.05/0.10 已验证与基线交易序列逐字节一致——因子分量级0.1~0.7,
  ±0.05 的倾斜不足以翻转任何一次排序，归档于 tilt0.05_*/tilt0.10_*。）
结果分别存档 data/backtest_ab/<label>.json，最后把基线120日结果还原为
data/backtest_result.json（Web界面展示口径）。

通过线（逐变体判定, OOS 150d vs 基线）:
  总收益 ≥ 基线-3pp 且 最大回撤 ≥ 基线-3pp 且 PF ≥ 基线-0.15
全部未过 → 生产默认保持 0；多个通过 → 取通过线余量最大者。

用法: python3 scripts/run_ab.py
"""
import json
import os
import shutil
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
import backtest as bt  # noqa: E402

AB_DIR = os.path.join(BASE, "data", "backtest_ab")
MAIN = os.path.join(BASE, "data", "backtest_result.json")
os.makedirs(AB_DIR, exist_ok=True)

VARIANTS = [
    ("base_120d", 120, 0.0),
    ("tilt0.25_120d", 120, 0.25),
    ("tilt0.50_120d", 120, 0.50),
    ("base_150d", 150, 0.0),
    ("tilt0.25_150d", 150, 0.25),
    ("tilt0.50_150d", 150, 0.50),
]


def pf_of(r):
    return 9.0 if r.get("profit_factor") is None else r["profit_factor"]


def main():
    rows = []
    for label, days, tilt in VARIANTS:
        print("=" * 60, flush=True)
        print(">>> %s (days=%d, tilt=%.2f)" % (label, days, tilt), flush=True)
        r = bt.run(days=days, industry_tilt=tilt)
        dst = os.path.join(AB_DIR, "%s.json" % label)
        with open(dst, "w") as f:
            json.dump(r, f, ensure_ascii=False)
        rows.append((label, days, tilt, r))
        print("已存档: %s" % dst, flush=True)

    print("=" * 60)
    print("%-15s %4s %5s %9s %9s %7s %7s %7s %6s"
          % ("变体", "天数", "tilt", "总收益%", "回撤%", "胜率%", "PF", "买/卖", "持仓天"))
    for label, days, tilt, r in rows:
        pf = pf_of(r)
        pf_s = "inf" if pf >= 9.0 else "%.2f" % pf
        buys_sells = "%d/%d" % (r["n_trades"] - r["n_sells"], r["n_sells"])
        print("%-15s %4d %5.2f %+9.2f %+9.2f %7.1f %7s %7s %6.1f"
              % (label, days, tilt, r["total_return_pct"], r["max_drawdown_pct"],
                 r["win_rate_pct"], pf_s, buys_sells, r["avg_hold_days"]))

    by = {label: (tilt, r) for label, _, tilt, r in rows}
    b150 = by["base_150d"][1]
    print("\nOOS通过线判定 (150d, 各变体 vs base=%+.2f%% / dd %.2f%% / PF %s):"
          % (b150["total_return_pct"], b150["max_drawdown_pct"],
             "inf" if pf_of(b150) >= 9 else "%.2f" % pf_of(b150)))
    passed = []
    for label in ("tilt0.25_150d", "tilt0.50_150d"):
        tilt, r = by[label]
        ok = (r["total_return_pct"] >= b150["total_return_pct"] - 3
              and r["max_drawdown_pct"] >= b150["max_drawdown_pct"] - 3
              and pf_of(r) >= pf_of(b150) - 0.15)
        margin = min(r["total_return_pct"] - (b150["total_return_pct"] - 3),
                     r["max_drawdown_pct"] - (b150["max_drawdown_pct"] - 3))
        print("  %-15s %s (收益%+.2f%% 回撤%+.2f%%) 余量=%.2f"
              % (label, "通过" if ok else "未通过",
                 r["total_return_pct"], r["max_drawdown_pct"], margin))
        if ok:
            passed.append((margin, tilt, label))

    if passed:
        passed.sort(reverse=True)
        print("\n结论: 生产默认 tilt = %.2f (通过线余量最大)" % passed[0][1])
    else:
        print("\n结论: 各 tilt 均未过 OOS 通过线 → 生产默认保持 0")
    print("(对照: IS 120d base=%+.2f%% tilt0.25=%+.2f%% tilt0.50=%+.2f%%)"
          % (by["base_120d"][1]["total_return_pct"],
             by["tilt0.25_120d"][1]["total_return_pct"],
             by["tilt0.50_120d"][1]["total_return_pct"]))

    # 还原主结果文件为基线120日（Web展示口径）
    shutil.copyfile(os.path.join(AB_DIR, "base_120d.json"), MAIN)
    print("已还原 data/backtest_result.json = base_120d")


if __name__ == "__main__":
    main()
