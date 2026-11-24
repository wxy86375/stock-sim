# -*- coding: utf-8 -*-
"""模拟资金账户：买入 / 卖出(含移动止损) / 估值 / 状态持久化 + 权益历史。

费用模型与回测一致：佣金万2.5(双边) + 印花税万7.5(卖出)。
止损规则与策略一致：现价跌破 max(成本*COST_STOP, 历史高点*STOP_LOSS) → 全部卖出。

并发安全：所有写操作在 LOCK(RLock) 内 重新读盘→改→原子落盘，手动(Web/CLI)与
自动交易线程可安全交错；save()用 tmp+rename 保证任何时刻读到的都是完整文件。
"""
import json
import os
import threading
import time
from datetime import date as _date

from strategy import ATR_MULT, ATR_WINDOW, COST_STOP, STOP_LOSS, TRAIL_EXIT

BASE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE, "data")
STATE_PATH = os.path.join(DATA_DIR, "portfolio.json")
EQUITY_HIST_PATH = os.path.join(DATA_DIR, "equity_history.json")   # 旧:密集分钟级(兼容保留)
EQUITY_DAILY_PATH = os.path.join(DATA_DIR, "equity_daily.json")    # {日期: [ts_ms, value]} 每日收盘口径
FEE_BUY, FEE_SELL = 0.00025, 0.00075

LOCK = threading.RLock()


def _bj_today():
    """当前北京日期 YYYY-MM-DD（用于持仓天数/时间止盈判断）。"""
    from market_data import bj_strftime
    return bj_strftime("%Y-%m-%d")


def load():
    if os.path.exists(STATE_PATH):
        with open(STATE_PATH) as f:
            return json.load(f)
    return {"cash": 1_000_000.0, "initial_capital": 1_000_000.0,
            "positions": {}, "trades": []}


def save(state):
    """原子写：先写临时文件再 rename，读端永远不会看到半截 JSON。"""
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_PATH)


def _log(state, side, code, name, price, shares, fee, note=""):
    from market_data import bj_strftime
    state["trades"].append({"time": bj_strftime("%Y-%m-%d %H:%M"),
                            "side": side, "code": code, "name": name,
                            "price": round(price, 2), "shares": shares,
                            "fee": round(fee, 2), "note": note})
    state["trades"] = state["trades"][-500:]


def buy(state=None, code="", name="", price=None, max_positions=3, note=""):
    """买入。资金按"目标持仓数 max_positions 的空位"均分。返回 (shares, msg)。

    LOCK 内重新读盘，故入参 state 仅为兼容保留、内部会 reload。note 写入交易备注（如"[自动]"）。
    """
    if price is None or price <= 0:
        return 0, "无有效价格"
    with LOCK:
        st = load()
        held = len(st["positions"])
        if code not in st["positions"]:
            if held >= max_positions:
                return 0, "已达最大持仓数(%d只)" % max_positions
            slots_left = max_positions - held
        else:                                   # 加仓：按多出一个空位口径分配
            slots_left = max(max_positions + 1 - held, 1)
        alloc = st["cash"] / slots_left
        shares = int(alloc / (price * (1 + FEE_BUY)) / 100) * 100
        if shares < 100:
            return 0, "可用资金不足一手"
        cost = shares * price
        fee = cost * FEE_BUY
        st["cash"] -= cost + fee

        pos = st["positions"].get(code)
        if pos:                                 # 加仓：合并持仓，成本均价
            total_shares = pos["shares"] + shares
            pos["cost_price"] = (pos["cost_price"] * pos["shares"] + price * shares) / total_shares
            pos["shares"] = total_shares
        else:
            st["positions"][code] = {"code": code, "name": name, "shares": shares,
                                     "cost_price": price, "peak": price,
                                     "buy_date": _bj_today()}
        _log(st, "buy", code, name or "", price, shares, fee, note=note)
        save(st)
        return shares, "买入 %d 股 @ %.2f (手续费%.0f)" % (shares, price, fee)


def sell(state=None, code="", price=None):
    """卖出。price=None 时用账户记录的最后成交价。返回 (shares_sold, pnl_pct, msg)。"""
    with LOCK:
        st = load()
        pos = st["positions"].get(code)
        if not pos:
            return 0, None, "无持仓"
        px = price or pos.get("last_price") or pos["cost_price"]
        gross = px * pos["shares"]
        fee = gross * FEE_SELL
        st["cash"] += gross - fee
        pnl_pct = (px / pos["cost_price"]) - 1.0
        _log(st, "sell", code, pos["name"], px, pos["shares"], fee,
             note="盈亏 %.2f%%" % (pnl_pct * 100))
        del st["positions"][code]
        save(st)
        return pos["shares"], pnl_pct, "卖出 @ %.2f, 盈亏 %+.2f%%" % (px, pnl_pct * 100)


# ATR缓存 {code: (日期, atr)}：每日每票只拉一次K线（走本地缓存文件，收盘后无额外网络请求）
_ATR_CACHE = {}


def _code_of(pos):
    """兼容新旧持仓：代码优先，缺则回退名称。"""
    return pos.get("code") or pos.get("name", "")


def _atr_for(pos):
    """持仓的ATR14（SMA(TR,14)，不含今日未完成bar）；取数失败/数据不足返回 None。"""
    code = _code_of(pos)
    today = _bj_today()
    hit = _ATR_CACHE.get(code)
    if hit and hit[0] == today:
        return hit[1]
    val = None
    try:
        from market_data import get_kline, market_closed_today
        rows = get_kline(code, days=ATR_WINDOW + 15)
        if not market_closed_today() and rows and rows[-1]["date"] == today:
            rows = rows[:-1]
        if len(rows) >= ATR_WINDOW + 1:
            trs = []
            for k in range(len(rows) - ATR_WINDOW, len(rows)):
                r, pc = rows[k], rows[k - 1]["close"]
                trs.append(max(r["high"] - r["low"],
                               abs(r["high"] - pc), abs(r["low"] - pc)))
            val = sum(trs) / ATR_WINDOW
    except Exception:  # noqa: BLE001
        val = None
    _ATR_CACHE[code] = (today, val)
    return val


def _held_days(pos):
    """持仓自然日数（近似交易日，用于时间止盈）。缺 buy_date 视为 0。"""
    bd = pos.get("buy_date")
    if not bd:
        return 0
    try:
        y, m, d = (int(x) for x in bd.split("-"))
        bjd = _date(y, m, d)
        from market_data import bj_strftime
        ty, tm, td = (int(x) for x in bj_strftime("%Y-%m-%d").split("-"))
        return max(0, (_date(ty, tm, td) - bjd).days)
    except Exception:  # noqa: BLE001
        return 0


def mark_to_market(state=None, quotes=None, execute=True):
    """用实时行情更新持仓估值；execute=True 时同时执行移动止损 + 时间止盈。

    execute=False：只刷新 last_price/peak（待机模式，保证资产曲线始终用实时价）。
    返回 {code: action_str}（execute=False 时为空 dict）"""
    if not isinstance(quotes, dict):
        return {}

    def _do_sell(st, code, px, note_pct_label):
        pos = st["positions"][code]
        gross = px * pos["shares"]
        fee = gross * FEE_SELL
        st["cash"] += gross - fee
        pnl_pct = (px / pos["cost_price"]) - 1.0
        _log(st, "sell", code, pos["name"], px, pos["shares"], fee,
             note="%s 盈亏 %.2f%%" % (note_pct_label, pnl_pct * 100))
        del st["positions"][code]
        return pnl_pct

    with LOCK:
        st = load()
        actions = {}
        touched = False                        # 有任意持仓价格被刷新即需落盘(否则待机模式更新丢失)
        for code in list(st["positions"]):
            pos = st["positions"][code]
            q = quotes.get(code) or {}
            px = q.get("price")
            if not px:
                continue
            touched = True
            pos["last_price"] = px
            pos["peak"] = max(pos.get("peak", px), px)
            if not execute:                    # 待机模式：只刷新估值，不动仓
                continue

            # 1) 移动止损：跌破有效止损价
            if ATR_MULT:
                # 波动自适应：高点 - N*ATR14，且只收紧不放松(不低于成本止损)
                atr = _atr_for(pos)
                if atr is not None:
                    trail_stop = max(pos["cost_price"] * COST_STOP, pos["peak"] - ATR_MULT * atr)
                    stop_tag = "ATR跟踪止损"
                else:
                    trail_stop = pos["cost_price"] * COST_STOP
                    stop_tag = "成本止损(ATR取数失败)"
            else:
                trail_stop = max(pos["cost_price"] * COST_STOP, pos["peak"] * STOP_LOSS)
                stop_tag = "移动止损"
            if px <= trail_stop and pos["shares"] > 0:
                pnl_pct = _do_sell(st, code, px, stop_tag)
                actions[code] = "%s触发! 已卖出@%.2f (%+.1f%%)" % (stop_tag, px, pnl_pct * 100)
                continue

            # 2) 时间止盈：持有≥5日且自高点回撤>TRAIL_EXIT（与回测口径一致）
            if _held_days(pos) >= 5 and pos["peak"] > 0 and \
                    (pos["peak"] / px - 1.0) > TRAIL_EXIT:
                pnl_pct = _do_sell(st, code, px, "获利回吐")
                actions[code] = "时间止盈触发! 已卖出@%.2f (%+.1f%%)" % (px, pnl_pct * 100)
        if touched or actions:
            save(st)
    return actions


def equity_of(state):
    """当前总资产（用记录的最后价估值）"""
    total = state["cash"]
    for code, pos in state["positions"].items():
        px = pos.get("last_price") or pos["cost_price"]
        total += px * pos["shares"]
    return total


# ---------------------------------------------------------- 权益历史(真实资产曲线)

def load_equity_history():
    """返回 [[ms, value], ...]，时区无关(Unix ms)。文件缺失/损坏返回 []。"""
    if not os.path.exists(EQUITY_HIST_PATH):
        return []
    try:
        with open(EQUITY_HIST_PATH) as f:
            data = json.load(f)
        return [[int(p[0]), float(p[1])] for p in data]
    except Exception:  # noqa: BLE001
        return []


def record_equity(equity):
    """记录当日权益快照（北京时间日期为键，同一天只保留最新值）。返回 {日期: [ts, value]}。

    由 /api/state(每轮询)与自动交易线程共同调用：盘中当日点持续刷新，收盘后定型为历史日点。
    文件很小（每年~250条），原子 tmp+rename 写入。
    """
    now_ms = int(time.time() * 1000)
    with LOCK:                                  # 读-改-写原子化，防多线程交错丢点
        daily = _load_equity_daily()
        if daily is None:                       # 首次：从旧密集序列回填每日点
            daily = _backfill_from_legacy({})
        daily[_bj_today()] = [now_ms, round(float(equity), 2)]
        try:
            tmp = EQUITY_DAILY_PATH + ".tmp"
            with open(tmp, "w") as f:
                json.dump(daily, f)
            os.replace(tmp, EQUITY_DAILY_PATH)
        except Exception:  # noqa: BLE001
            pass
    return daily


def _load_equity_daily():
    """读每日序列 {日期: [ts_ms, value]}；不存在返回 None，损坏返回 {}。"""
    if not os.path.exists(EQUITY_DAILY_PATH):
        return None
    try:
        with open(EQUITY_DAILY_PATH) as f:
            data = json.load(f)
        out = {}
        for k, v in (data or {}).items():
            try:
                out[k] = [int(v[0]), float(v[1])]
            except Exception:  # noqa: BLE001
                continue
        return out
    except Exception:  # noqa: BLE001
        return {}


def _backfill_from_legacy(daily):
    """从旧的密集分钟级序列回填每日点（每日本日最后一条）。"""
    for ts, val in load_equity_history():
        d = time.strftime("%Y-%m-%d", time.gmtime(ts / 1000 + 8 * 3600))
        if d not in daily or ts >= daily[d][0]:
            daily[d] = [int(ts), float(val)]
    return daily


def load_equity_series():
    """每日权益曲线 [[ts_ms, value], ...] 升序。当日点 ts=最近刷新时刻，故最右端≈最新时间。"""
    with LOCK:
        daily = _load_equity_daily()
        if not daily and os.path.exists(EQUITY_HIST_PATH):
            daily = _backfill_from_legacy({})   # 兼容旧数据（不落盘）
    return sorted(((v[0], v[1]) for v in (daily or {}).values()), key=lambda x: x[0])


def aggregate(series, level="day"):
    """按年/月聚合(桶内取最后一条，代表该周期最新权益)；day 原样返回。"""
    if level == "day" or not series:
        return list(series)
    fmt = "%Y-%m" if level == "month" else "%Y"
    out, cur_key = [], None
    for ts, val in series:
        key = time.strftime(fmt, time.gmtime(ts / 1000 + 8 * 3600))
        if key != cur_key:
            cur_key = key
            out.append([ts, val])
        else:
            out[-1] = [ts, val]                 # 覆盖为桶内最后一点
    return out


def reset(minimum=False):
    """重置账户。minimum=True 只清持仓与交易、保留初始资金口径；否则回到全新100万。"""
    with LOCK:
        st = {"cash": 1_000_000.0, "initial_capital": 1_000_000.0,
              "positions": {}, "trades": []}
        save(st)
        return st
