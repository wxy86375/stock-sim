# -*- coding: utf-8 -*-
"""多因子选股策略（纯Python实现，无numpy依赖）。

信号逻辑（在第 i 个交易日收盘后评估）：
  0) 可执行性过滤(参考qlib A股回测约束, 2026-11-24引入):
     - 涨停不追: 信号日收盘涨幅已达涨跌停幅度(主板10%/创科20%) → T+1开盘大概率一字板买不进
     - 停牌过滤: 最近2日成交额为0 → 实际买不到/流动性中断
     - ST过滤(调用方传入股票名称时): 名称含 ST/*ST/退 → 波动与规则特殊
  1) 趋势过滤   : close > MA20 > MA60（多头排列）
  2) 动量       : 近20日收益率 > 0，且近5日收益 > 0
  3) 量能确认   : 当日量比(对MA5量) >= 1.1；近5日日均成交额 > 1亿元（流动性）
  4) 波动约束   : 20日日收益率标准差 < 4%（排除妖股）
综合得分 = 0.6*乖离率(上限30%) + 0.3*(20日动量*5) + 0.1*(量比-1, 上限1)

持仓管理：
  - T+1开盘买入（信号日收盘决策，无未来函数）
  - 移动止损: 当日开盘价 <= 有效止损价 → 该开盘价卖出
    有效止损价 = max(成本*0.91, [peak*0.88 或 ATR跟踪, 由atr_mult参数选择])
    ① atr_mult=None(默认): 沿用2026-11参数扫描选定的固定回撤口径 max(成本*0.91, 高点*0.88)
       （旧值0.97/0.94在120日回测亏-28%，新值-9%；样本外150日+22.5% vs +2.8%）
    ② atr_mult=N: 波动自适应跟踪止损(参考freqtrade atr_trailing/qlib): 高点 - N*ATR14
       （SMA(TR,14)），只收紧不放松（取max），让止损随个股波动率自适应
  - 时间止盈: 持有>=5个交易日后，若当日开盘价较持仓期高点回撤 > 7% → 卖出
"""

MA_TREND = 20      # 趋势均线
MA_LONG = 60       # 长期均线
MOM_WINDOW = 20    # 动量窗口
STOP_LOSS = 0.88   # 移动止损：距历史高点回撤12%（check_exit的peak_stop默认值；参数扫描最优）
COST_STOP = 0.91   # 成本止损：跌破成本9%离场（check_exit的cost_stop默认值，两者取max；参数扫描最优）
TRAIL_EXIT = 0.07  # 时间止盈：持有5日后自高点回撤7%离场
ATR_WINDOW = 14    # ATR窗口（波动自适应止损用）
ATR_MULT = None    # 波动自适应止损开关: None=固定回撤口径(默认), 数值N=高点-N*ATR14
                   # (回测 --atr-mult 可临时覆盖；经回测验证后在此固定为生产值)
                   # 2026-11-24消融验证: 固定口径 150日 +21.56%/PF1.63 全面优于 ATR 2.0~4.0(最优+10.85%),
                   # 故生产默认仍为 None(固定回撤)。ATR 保留可用但默认关闭。


def _sma(vals, n):
    if len(vals) < n:
        return None
    return sum(vals[-n:]) / n


def _stdev(pcts):
    m = sum(pcts) / len(pcts)
    var = sum((x - m) ** 2 for x in pcts) / len(pcts)
    return var ** 0.5


def _atr(rows, n=ATR_WINDOW):
    """ATR: 最近n日 TrueRange 的简单均值。数据不足返回 None。"""
    if len(rows) < n + 1:
        return None
    trs = []
    for k in range(len(rows) - n, len(rows)):
        r, pc = rows[k], rows[k - 1]["close"]
        trs.append(max(r["high"] - r["low"],
                       abs(r["high"] - pc), abs(r["low"] - pc)))
    return sum(trs) / n


def _is_st(name):
    """ST/*ST/退市风险股（名称含'退'且非'退市整理'首日等，从简：含ST或退即过滤）。"""
    if not name:
        return False
    return ("ST" in name.upper()) or ("退" in name)


def _limit_up(code, pct_chg):
    """信号日是否已涨停（按板块取阈值：30/68开头20%，其余主板/中小10%；阈值留0.15%余量）。"""
    if code and (code.startswith("30") or code.startswith("68")):
        thr = 0.1985
    else:
        thr = 0.0985
    return pct_chg >= thr


def compute_signal(rows, i, name=None, code=None):
    """在 rows[0..i]（含i）上评估第i个交易日收盘时的信号。返回 (score, reason) 或 None

    name/code 可选：传入时启用 ST/退市 与 涨停不追 过滤（A股可执行性约束）。
    """
    if i < MA_LONG + 5:
        return None
    if _is_st(name):
        return None
    closes = [r["close"] for r in rows[: i + 1]]
    vols = [r["volume"] for r in rows[: i + 1]]
    amts = [r["amount"] for r in rows[: i + 1]]

    # 0) 可执行性：涨停收盘→T+1大概率一字板买不进；近2日停牌(成交额=0)→放弃
    pct_chg = closes[-1] / closes[-2] - 1.0
    if code is not None and _limit_up(code, pct_chg):
        return None
    if amts[-1] <= 0 or amts[-2] <= 0:
        return None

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


def pick_top(rows_map, date_index_fn, names=None, ind_score=None, tilt=0.0):
    """date_index_fn(code)->当日bar下标(或None)。返回按得分降序的 [(code, score, reason)]

    names: {code: name} 可选，传入则启用ST/退市过滤。
    ind_score: {code: 板块得分[0,1]} 可选；tilt>0 且板块得分非 None 时
        score += tilt*(板块得分-0.5)（行业前沿软倾斜，加性、±tilt/2 量级）。
        ind_score=None 或 tilt=0 时行为与原版完全一致。
    """
    do_tilt = bool(tilt) and ind_score is not None
    cands = []
    for code, rows in rows_map.items():
        i = date_index_fn(code)
        if i is None:
            continue
        sig = compute_signal(rows, i, name=(names or {}).get(code), code=code)
        if sig:
            score, reason = sig
            if do_tilt:
                bs = ind_score.get(code)
                if bs is not None:
                    score += tilt * (bs - 0.5)
                    reason = reason + "; 行业%.2f" % bs
            cands.append((code, score, reason))
    cands.sort(key=lambda x: -x[1])
    return cands


def check_exit(pos_rows, pos_open_price, cost_stop=0.97, peak_stop=None, atr_mult=None):
    """判断持仓是否应在今日开盘卖出。

    pos_rows: 该股票从买入日(含)到今日的K线序列（今日bar已包含）
    cost_stop: 成本止损比例（跌破成本多少离场）
    peak_stop: 高点回撤止损比例（固定回撤口径，默认STOP_LOSS）
    atr_mult:  波动自适应口径——止损=高点-atr_mult*ATR14（SMA(TR,14)），
               只收紧不放松(与成本止损/固定回撤取max)。传入即启用，None=沿用固定回撤。
    返回 (should_sell, exit_reason)
    """
    bars = pos_rows[-1]
    if len(pos_rows) >= 2:
        peak = max(r["high"] for r in pos_rows[:-1])     # 持仓期历史最高价(不含今日)
    else:
        peak = bars["high"]

    if atr_mult:
        # 波动自适应：ATR在"买入日→昨日"数据上计算(不含今日bar)，避免用到未来数据
        atr = _atr(pos_rows[:-1], ATR_WINDOW) if len(pos_rows) >= 2 else None
        if atr is not None:
            trail_stop = max(pos_open_price * cost_stop, peak - atr_mult * atr)
            reason = "ATR跟踪止损(高点%.2f ATR%.2f)" % (peak, atr)
        else:                                  # 持仓不足ATR窗口：退回固定口径
            trail_stop = pos_open_price * cost_stop
            reason = "成本止损"
    else:
        if peak_stop is None:
            peak_stop = STOP_LOSS
        trail_stop = max(pos_open_price * cost_stop, peak * peak_stop)
        reason = "移动止损(高点%.2f回撤)" % peak

    if bars["open"] <= trail_stop:
        return True, reason

    hold_days = len(pos_rows) - 1                        # 已持有交易日数(今日未计)
    if hold_days >= 5 and peak > 0 and (peak / bars["open"] - 1.0) > TRAIL_EXIT:
        return True, "获利回吐止盈(高点%.2f)" % peak

    return False, ""
