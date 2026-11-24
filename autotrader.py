# -*- coding: utf-8 -*-
"""自动交易引擎：后台线程，盘中持续盯盘。

职责（每个 tick）：
  1) 实时估值 + 移动止损 / 时间止盈 —— 复用 portfolio.mark_to_market；
  2) 有空位时按策略选股自动买入 —— 从股票池取最新"已走完K线"评估信号，
     买得分最高的候选（剔除已持仓），单票资金 = 可用资金 / 剩余空位，最多 max_positions(默认10)。

配置持久化在 data/autotrade.json；启停由 Web(/api/autotrade)或 CLI 控制。
与手动买卖共用 portfolio.LOCK，可安全交错。
"""
import json
import os
import threading
import time

import market_data as md
import strategy as st
import portfolio as pf

BASE = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.path.join(BASE, "data", "autotrade.json")


def default_cfg():
    return {
        "enabled": False,
        "max_positions": 10,     # 自动交易目标/上限持仓数（题目要求最多10支）
        "check_sec": 30,         # 盯盘(止损/估值)间隔，秒
        "buy_interval_min": 5,   # 有空位时重算选股的冷却，分钟
        "last_buy_ts": 0.0,
    }


def load_cfg():
    try:
        with open(CFG_PATH) as f:
            cfg = default_cfg()
            cfg.update(json.load(f))
            return cfg
    except Exception:  # noqa: BLE001
        return default_cfg()


def save_cfg(cfg):
    os.makedirs(os.path.dirname(CFG_PATH), exist_ok=True)
    tmp = CFG_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=1)
    os.replace(tmp, CFG_PATH)


def set_enabled(enabled):
    cfg = load_cfg()
    cfg["enabled"] = bool(enabled)
    save_cfg(cfg)
    return cfg


# ---------------------------------------------------------- 选股(独立于Web缓存, 取最新完整K线)

def pick_candidates(limit=20):
    """从股票池按策略选出当前可用候选，返回 [(code,name,score,reason)]（按得分降序）。

    盘中剔除当日未完成bar（与回测口径一致）；收盘后含今日。失败/停牌自动跳过。
    """
    pool = md.get_stock_list(limit=300)
    codes = [c[0] for c in pool]
    names = {c[0]: c[1] for c in pool}
    rows_map = md.fetch_klines(codes, days=120)

    today_str = time.strftime("%Y-%m-%d")
    if not md.market_closed_today():
        rows_map = {c: (r[:-1] if r and r[-1]["date"] == today_str else r)
                    for c, r in rows_map.items()}

    latest_date = None
    for c in rows_map:
        d = rows_map[c][-1]["date"]
        if not latest_date or d > latest_date:
            latest_date = d

    out = []
    for code, rows in rows_map.items():
        if rows[-1]["date"] != latest_date:      # 只要最新交易日有数据的
            continue
        sig = st.compute_signal(rows, len(rows) - 1, name=names.get(code, ""), code=code)
        if sig:
            out.append((code, names.get(code, ""), round(sig[0], 3), sig[1]))
    out.sort(key=lambda x: -x[2])
    return out[:limit]


# ---------------------------------------------------------- tick

def tick():
    """执行一次自动交易。返回本次产生的动作描述列表（供日志/UI）。"""
    actions = []

    # 1) 实时估值 + 止损/止盈
    state = pf.load()
    held = list(state["positions"].keys())
    if held:
        quotes = md.get_realtime(held)
        stops = pf.mark_to_market(None, quotes)
        for code, msg in stops.items():
            actions.append("%s  [%s]" % (msg, code))

    # 2) 有空位 → 选股买入（带冷却，避免每个 tick 都重算信号）
    cfg = load_cfg()
    max_pos = int(cfg.get("max_positions", 10))
    state = pf.load()                       # 重新读盘（止损可能已改变持仓）
    if len(state["positions"]) < max_pos:
        now = time.time()
        if now - float(cfg.get("last_buy_ts", 0)) >= cfg.get("buy_interval_min", 5) * 60:
            try:
                cands = pick_candidates(limit=max_pos + 5)
            except Exception as e:  # noqa: BLE001
                actions.append("选股失败(跳过本轮): %s" % e)
                cands = []
            bought_any = False
            for code, name, score, reason in cands:
                state = pf.load()
                if len(state["positions"]) >= max_pos or code in state["positions"]:
                    continue
                q = (md.get_realtime([code]).get(code) or {})
                px = q.get("price")
                if not px:
                    continue
                shares, msg = pf.buy(None, code, name, px, max_positions=max_pos, note="[自动]")
                if shares > 0:
                    actions.append("自动买入 %s %s 得分%.3f (%s)" % (code, name, score, msg))
                    bought_any = True
            # 扫描即刷新冷却(无论是否买成)：现金不足/无候选时避免每tick重扫300只K线
            cfg2 = load_cfg()
            cfg2["last_buy_ts"] = time.time()
            if not bought_any and cands:
                actions.append("本轮%d个候选未买入(空位满或资金不足)" % len(cands))
            save_cfg(cfg2)

    return actions


# ---------------------------------------------------------- 后台线程

_STOP = threading.Event()
_THREAD = None
_RUNNING = {"flag": False}
_TICK_LOCK = threading.Lock()


def _loop():
    while not _STOP.is_set():
        try:
            cfg = load_cfg()
            busy = cfg.get("enabled") and not _TICK_LOCK.acquire(blocking=False)
            if busy:
                pass                           # 上一tick还在跑，本轮跳过(末尾照常休眠)
            else:
                try:
                    if not cfg.get("enabled"):
                        # 待机模式：只用实时价刷新估值(不触发卖出)，保证资产曲线持续反映真实市况
                        held = list(pf.load()["positions"].keys())
                        if held:
                            pf.mark_to_market(None, md.get_realtime(held), execute=False)
                    else:
                        for a in tick():
                            print("[autotrade] %s" % a, flush=True)
                    pf.record_equity(pf.equity_of(pf.load()))   # 无论开关都累积真实资产曲线
                finally:
                    if _TICK_LOCK.locked():
                        _TICK_LOCK.release()
        except Exception as e:  # noqa: BLE001
            print("[autotrade] loop error:", e, flush=True)
        _STOP.wait(max(3, int(load_cfg().get("check_sec", 30))))


def start():
    global _THREAD
    with _TICK_LOCK:                       # 防止重复起线程
        if _THREAD and _THREAD.is_alive():
            return False
        _STOP.clear()
        _THREAD = threading.Thread(target=_loop, daemon=True)
        _THREAD.start()
        print("[autotrade] 后台引擎已启动(默认%s)" % ("开启" if load_cfg().get("enabled") else "待机"), flush=True)
    return True


def stop():
    _STOP.set()
