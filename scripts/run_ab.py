# -*- coding: utf-8 -*-
"""行业倾斜 A/B 回测（同口径同日跑，对照 docs/industry-frontier-plan.md 通过线）。

变体: IS 120日 [base, tilt 0.05, tilt 0.10] + OOS 150日 [base, tilt 0.05, tilt 0.10]
结果分别存档 data/backtest_ab/<label>.json，最后把基线120日结果还原为
data/backtest_result.json（Web界面展示口径）。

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
    ("tilt0.05_120d", 120, 0.05),
    ("tilt0.10_120d", 120, 0.10),
    ("base_150d", 150, 0.0),
    ("tilt0.05_150d", 150, 0.05),
    ("tilt0.10_150d", 150, 0.10),
]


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
    print("%-15s %4s %4s %9s %9s %7s %7s %6s %6s"
          % ("变体", "天数", "tilt", "总收益%", "回撤%", "胜率%", "PF", "买/卖", "持仓天"))
    for label, days, tilt, r in rows:
        print("%-15s %4d %4.2f %+9.2f %+9.2f %7.1f %7s %6d %6.1f"
              % (label, days, tilt, r["total_return_pct"], r["max_drawdown_pct"],
                 r["win_rate_pct"], r.get("profit_factor"),
                 r["n_trades"] - r["n_sells"], r["n_sells"], r["avg_hold_days"]))

    by = {label: r for label, _, _, r in rows}
    b150 = by["base_150d"]
    t10_150 = by["tilt0.10_150d"]
    b120 = by["base_120d"]
    pf_of = lambda r: 9.0 if r.get("profit_factor") is None else r["profit_factor"]
    ok = (t10_150["total_return_pct"] >= b150["total_return_pct"] - 3
          and t10_150["max_drawdown_pct"] >= b150["max_drawdown_pct"] - 3
          and pf_of(t10_150) >= pf_of(b150) - 0.15)
    print("\nOOS通过线判定 (tilt0.10 vs base, 150d): %s" % ("通过 → 建议生产默认0.10" if ok else "未通过 → 生产默认保持0"))
    print("(对照: IS 120d base=%.2f%% tilt0.05=%.2f%% tilt0.10=%.2f%%)"
          % (b120["total_return_pct"], by["tilt0.05_120d"]["total_return_pct"],
             by["tilt0.10_120d"]["total_return_pct"]))

    # 还原主结果文件为基线120日（Web展示口径）
    shutil.copyfile(os.path.join(AB_DIR, "base_120d.json"), MAIN)
    print("已还原 data/backtest_result.json = base_120d")


if __name__ == "__main__":
    main()
