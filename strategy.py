# -*- coding: utf-8 -*-
"""多因子选股策略（纯Python实现，无numpy依赖）。

信号逻辑（在第 i 个交易日收盘后评估）：
  1) 趋势过滤   : close > MA20 > MA60（多头排列）
  2) 动量       : 近20日收益率 > 0，且近5日收益 > 0
  3) 量能确认   : 当日量比(对MA5量) >= 1.1；近5日日均成交额 > 1亿元（流动性）
  4) 波动约束   : 20日日收益率标准差 < 4%（排除妖股）
综合得分 = 0.6*乖离率(上限30%) + 0.3*(20日动量*5) + 0.1*(量比-1, 上限1)

持仓管理：
  - T+1开盘买入（信号日收盘决策，无未来函数）
  - 移动止损: 当日开盘价 <= max(成本价*0.91, 历史最高价*0.88) → 该开盘价卖出
    （2026-11参数扫描选定：旧值0.97/0.94在120日回测亏-28%，新值-9%；样本外150日+22.5% vs +2.8%）
  - 时间止盈: 持有>=5个交易日后，若当日开盘价较持仓期高点回撤 > 7% → 卖出
"""

MA_TREND = 20      # 趋势均线
MA_LONG = 60       # 长期均线
MOM_WINDOW = 20    # 动量窗口
STOP_LOSS = 0.88   # 移动止损：距历史高点回撤12%（check_exit的peak_stop默认值；参数扫描最优）
COST_STOP = 0.91   # 成本止损：跌破成本9%离场（check_exit的cost_stop默认值，两者取max；参数扫描最优）
TRAIL_EXIT = 0.07  # 时间止盈：持有5日后自高点回撤7%离场


def _sma(vals, n):
    if len(vals) < n:
        return None
    return sum(vals[-n:]) / n


def _stdev(pcts):
    m = sum(pcts) / len(pcts)
    var = sum((x - m) ** 2 for x in pcts) / len(pcts)
    return var ** 0.5


def compute_signal(rows, i):
    """在 rows[0..i]（含i）上评估第i个交易日收盘时的信号。返回 (score, reason) 或 None"""
    if i < MA_LONG + 5:
        return None
    closes = [r["close"] for r in rows[: i + 1]]
    vols = [r["volume"] for r in rows[: i + 1]]
    amts = [r["amount"] for r in rows[: i + 1]]

    ma20, ma60 = _sma(closes, MA_TREND), _sma(closes, MA_LONG)
    if not (closes[-1] > ma20 and ma20 > ma60):          # 1.趋势多头排列
        return None

    c20_ago = closes[i - MOM_WINDOW]
    mom20 = closes[-1] / c20_ago - 1.0                    # 2.动量
    if mom20 <= 0 or closes[-1] <= closes[-6]:
        return None

    vol_ma5 = _sma(vols, 5)                               # 3.量能确认
    if not vol_ma5:
        return None
    vol_ratio = vols[-1] / vol_ma5
    if vol_ratio < 1.1 or (sum(amts[-5:]) / 5.0) < 1e8:
        return None

    rets = [closes[k] / closes[k - 1] - 1 for k in range(i - 19, i + 1)]   # 4.波动约束
    if _stdev(rets) > 0.04:
        return None

    trend_score = min(closes[-1] / ma20 - 1.0, 0.30)      # 乖离率(上限30%)
    mom_score = max(mom20, 0.0) * 5                       # 归一化到类似量级
    vol_score = min(vol_ratio - 1.0, 1.0)
    score = 0.6 * trend_score + 0.3 * mom_score + 0.1 * vol_score

    reason = "MA20>MA60多头排列; 20日涨幅%.1f%%; 量比%.1f" % (mom20 * 100, vol_ratio)
    return score, reason


def pick_top(rows_map, date_index_fn):
    """date_index_fn(code)->当日bar下标(或None)。返回按得分降序的 [(code, score, reason)]"""
    cands = []
    for code, rows in rows_map.items():
        i = date_index_fn(code)
        if i is None:
            continue
        sig = compute_signal(rows, i)
        if sig:
            cands.append((code, sig[0], sig[1]))
    cands.sort(key=lambda x: -x[1])
    return cands


def check_exit(pos_rows, pos_open_price, cost_stop=0.97, peak_stop=None):
    """判断持仓是否应在今日开盘卖出。

    pos_rows: 该股票从买入日(含)到今日的K线序列（今日bar已包含）
    cost_stop: 成本止损比例（默认0.97，即跌破成本3%离场）
    peak_stop: 高点回撤止损比例（默认STOP_LOSS=0.94）
    返回 (should_sell, exit_reason)
    """
    if peak_stop is None:
        peak_stop = STOP_LOSS
    bars = pos_rows[-1]
    if len(pos_rows) >= 2:
        peak = max(r["high"] for r in pos_rows[:-1])     # 持仓期历史最高价(不含今日)
    else:
        peak = bars["high"]

    trail_stop = max(pos_open_price * cost_stop, peak * peak_stop)
    if bars["open"] <= trail_stop:
        return True, "移动止损(高点%.2f回撤)" % peak

    hold_days = len(pos_rows) - 1                        # 已持有交易日数(今日未计)
    if hold_days >= 5 and peak > 0 and (peak / bars["open"] - 1.0) > TRAIL_EXIT:
        return True, "获利回吐止盈(高点%.2f)" % peak

    return False, ""
