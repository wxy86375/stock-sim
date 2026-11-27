# -*- coding: utf-8 -*-
"""自动交易后台线程：每个交易时段定时选股票，按策略自动买入/卖出。

- 只在A股交易时段运行（9:30-11:30, 13:00-15:00，周一至周五）
- 选股与买入之间有冷却间隔，避免同一批股票连续买入
- 买入走 portfolio.buy()（含资金/仓位/ST检查），卖出走 portfolio.sell()
- 所有操作记入 portfolio 的 trades 表，Web端可见
- 配置存 data/autotrade.json: enabled/max_positions/check_sec/buy_interval_min/
  industry_tilt/max_per_industry

行业前沿倾斜（industry_tilt>0 时生效，默认0=关闭）：
- 选股得分 += tilt*(板块得分-0.5)，板块得分见 industry.py
- 每行业同时持仓不超过 max_per_industry 只（默认3）
用法: python3 autotrader.py status | start | stop | once
"""
import os
import threading
import time
import json
import calendar

import market_data as md
import portfolio as pf
import strategy as st

BASE = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.path.join(BASE, "data", "autotrade.json")

_thread = None
_stop_evt = threading.Event()

def default_cfg():
    return {
        "enabled": False,
        "max_positions": 10,
        "check_sec": 30,
        "buy_interval_min": 5,
        "industry_tilt": 0.0,
        "max_per_industry": 3,
    }

def load_cfg():
    d = default_cfg()
    try:
        with open(CFG_PATH) as f:
            d.update(json.load(f))
    except Exception:  # noqa: BLE001
        pass
    return d

def save_cfg(cfg):
    os.makedirs(os.path.dirname(CFG_PATH), exist_ok=True)
    with open(CFG_PATH, "w") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=1)

# ---------------------------------------------------------------- 交易时段

def _is_trading_time(now=None):
    """A股交易时段：周一~周五 9:30-11:30 / 13:00-15:00"""
    now = now or time.localtime()
    if now.tm_wday > 4:
        return False
    t = now.tm_hour * 3600 + now.tm_min * 60 + now.tm_sec
    am = 9 * 3600 + 25 * 60 <= t <= 11 * 3600 + 35 * 60
    pm = 12 * 3600 + 55 * 60 <= t <= 15 * 3600 + 2 * 60
    return am or pm

# ---------------------------------------------------------------- 选股

def pick_candidates(limit=20):
    """按策略选出当前可买候选。返回 ([(code,name,score,reason,bk)], {code: bk})。

    盘中剥离当日未完成bar（与回测口径一致）；停牌/数据不足的自动跳过。
    配置 industry_tilt>0 时加行业前沿软倾斜，并返回个股→板块映射（供每行业上限用）。
    """
    cfg = load_cfg()
    tilt = float(cfg.get("industry_tilt", 0.0))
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

    code2bk, ind_map = {}, {}
    if tilt > 0:
        import industry as ind_mod
        uni = ind_mod.BoardUniverse(quiet=True)
        code2bk = uni.code_industry({c[0]: c[4] for c in pool})
        sc = uni.scores_at(latest_date)
        ind_map = {c: sc[bk]["score"] for c, bk in code2bk.items()
                   if bk and sc.get(bk) and sc[bk].get("score") is not None}

    out = []
    for code, rows in rows_map.items():
        if rows[-1]["date"] != latest_date:
            continue
        sig = st.compute_signal(rows, len(rows) - 1, name=names.get(code, ""), code=code)
        if sig:
            score, reason = sig
            bk = code2bk.get(code, "")
            if tilt and ind_map.get(code) is not None:
                score += tilt * (ind_map[code] - 0.5)
                reason = reason + "; 行业%.2f" % ind_map[code]
            out.append((code, names.get(code, ""), round(score, 3), reason, bk))
    out.sort(key=lambda x: -x[2])
    return out[:limit], code2bk

# ---------------------------------------------------------------- 主循环

def _loop():
    cfg = load_cfg()
    max_pos = cfg.get("max_positions", 10)
    check_sec = cfg.get("check_sec", 30)
    buy_interval = cfg.get("buy_interval_min", 5) * 60
    last_pick = 0
    last_buy_day = {}
    while not _stop_evt.is_set():
        try:
            cfg = load_cfg()
            if not cfg.get("enabled"):
                _stop_evt.wait(3)
                continue
            now = time.localtime()
            if not _is_trading_time(now):
                _stop_evt.wait(30)
                continue
            state = pf.load()
            # ---- 卖出检查（每个tick都查）----
            held = list(state["positions"].items())
            if held:
                quotes = md.get_realtime([c for c, _ in held])
                for code, pos in held:
                    try:
                        px = (quotes.get(code) or {}).get("price")
                        if not px:
                            continue
                        rows = md.get_kline(code, days=120)
                        if not rows or rows[-1]["date"] != time.strftime("%Y-%m-%d"):
                            continue
                        # 与回测同口径：买入日起的bar序列 + check_exit，
                        # 盘中把当日bar的开盘价替换为最新价，实现实时止损
                        pos_rows = [r for r in rows
                                    if r["date"] >= pos.get("buy_date", "0000-01-01")]
                        if len(pos_rows) < 2:
                            continue
                        live = dict(pos_rows[-1])
                        live["open"] = px
                        live["low"] = min(live.get("low", px), px)
                        pos_rows = pos_rows[:-1] + [live]
                        should, reason = st.check_exit(pos_rows, pos["cost_price"],
                                                       cost_stop=st.COST_STOP,
                                                       atr_mult=st.ATR_STOP_MULT)
                        if should:
                            pf.sell(None, code, px)
                    except Exception:  # noqa: BLE001
                        continue
            # ---- 买入检查（有冷却）----
            now_ts = time.time()
            if now_ts - last_pick >= buy_interval:
                actions = []
                try:
                    cands, code2bk = pick_candidates(limit=max_pos + 5)
                except Exception as e:  # noqa: BLE001
                    actions.append("选股失败(跳过本轮): %s" % e)
                    cands, code2bk = [], {}
                last_pick = now_ts
                tilt = float(cfg.get("industry_tilt", 0.0))
                max_per_ind = int(cfg.get("max_per_industry", 3))
                ind_held = {}
                if tilt and code2bk:
                    for c in state["positions"]:
                        bk = code2bk.get(c)
                        if bk:
                            ind_held[bk] = ind_held.get(bk, 0) + 1
                for code, name, score, reason, bk in cands:
                    state = pf.load()
                    if len(state["positions"]) >= max_pos or code in state["positions"]:
                        continue
                    if tilt and bk and ind_held.get(bk, 0) >= max_per_ind:
                        continue
                    q = (md.get_realtime([code]).get(code) or {})
                    px = q.get("price")
                    if not px:
                        continue
                    shares, msg = pf.buy(None, code, name, px, max_positions=max_pos, note="[auto]")
                    if shares > 0:
                        if tilt and bk:
                            ind_held[bk] = ind_held.get(bk, 0) + 1
                        actions.append("自动买入 %s %s 得分%.3f (%s)" % (code, name, score, msg))
                if actions:
                    _log_actions(actions)
        except Exception as e:  # noqa: BLE001
            print("[autotrade] loop error:", e, flush=True)
        _stop_evt.wait(check_sec)

def _log_actions(actions):
    path = os.path.join(BASE, "logs", "autotrade.log")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a") as f:
        for a in actions:
            f.write(time.strftime("[%Y-%m-%d %H:%M:%S] ") + a + "\n")
    for a in actions:
        print("[autotrade]", a, flush=True)

# ---------------------------------------------------------------- 控制

def start():
    global _thread
    cfg = load_cfg()
    cfg["enabled"] = True
    save_cfg(cfg)
    if _thread and _thread.is_alive():
        return "已在运行"
    _stop_evt.clear()
    _thread = threading.Thread(target=_loop, daemon=True, name="autotrade")
    _thread.start()
    return "已启动"

def stop():
    global _thread
    cfg = load_cfg()
    cfg["enabled"] = False
    save_cfg(cfg)
    _stop_evt.set()
    time.sleep(0.5)
    _stop_evt.clear()
    _thread = None
    return "已停止"

def status():
    cfg = load_cfg()
    return {
        "enabled": cfg.get("enabled", False),
        "running": bool(_thread and _thread.is_alive()),
        "trading_hours": _is_trading_time(),
        "config": cfg,
    }

if __name__ == "__main__":
    import sys
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "start":
        print(start())
    elif cmd == "stop":
        print(stop())
    elif cmd == "status":
        s = status()
        c = s["config"]
        tilt_txt = ("%.2f(每行业≤%d只)" % (c.get("industry_tilt", 0.0), c.get("max_per_industry", 3))
                    if c.get("industry_tilt", 0) > 0 else "关")
        print("自动交易: %s | 最多%d只 | 检查间隔%ds | 选股冷却%dm | 行业倾斜%s"
              % ("运行中" if s["running"] else "待机",
                 c.get("max_positions", 10), c.get("check_sec", 30),
                 c.get("buy_interval_min", 5), tilt_txt))
    elif cmd == "once":
        cands, _ = pick_candidates(20)
        for code, name, score, reason, bk in cands:
            print("%s %s 得分%.3f %s" % (code, name, score, reason))
    else:
        print("用法: autotrader.py [status|start|stop|once]")
