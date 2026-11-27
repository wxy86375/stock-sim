# -*- coding: utf-8 -*-
"""Web服务：实时行情 + 策略选股 + 模拟资金交易。

启动: python3 app.py            (默认 http://127.0.0.1:8765)
      python3 app.py --pool 400 --refresh-picks 6h   # 首次可扩大股票池、延长选股缓存
CLI : python3 app.py status | buy <code> | sell <code> [--price P] | picks | backtest
"""
import argparse
import json
import os
import threading
import time

from flask import Flask, jsonify, request

import market_data as md
import strategy as st
import portfolio as pf
import autotrader as at

BASE = os.path.dirname(os.path.abspath(__file__))
app = Flask(__name__)

POOL_PATH = os.path.join(BASE, "data", "pool.json")          # 股票池 {date:[codes]}
PICKS_PATH = os.path.join(BASE, "data", "picks_cache.json")  # 选股结果缓存
BT_PATH = os.path.join(BASE, "data", "backtest_result.json")


# ------------------------------------------------------------------ 工具

def _load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return default


def get_pool(codes_needed=300, force=False):
    """股票池：当日缓存，否则按市值重建。"""
    pool = _load_json(POOL_PATH, {})
    today = time.strftime("%Y-%m-%d")
    if not force and pool.get("date") == today and len(pool.get("codes", [])) >= 50:
        return pool["codes"], {c: n for c, n in pool["names"].items()}
    rows = md.get_stock_list(limit=codes_needed)
    codes = [r[0] for r in rows]
    names = {r[0]: r[1] for r in rows}
    with open(POOL_PATH, "w") as f:
        json.dump({"date": today, "codes": codes, "names": names}, f)
    return codes, names


_PICKS_LOCK = threading.Lock()
WARMING = {"flag": False}   # 启动时后台预热选股的标记


def _picks_fresh(cache, max_age_hours):
    age_h = (time.time() - cache.get("ts", 0)) / 3600
    return bool(cache.get("codes")) and age_h < max_age_hours


def compute_picks(max_age_hours=6.0, non_blocking=False):
    """基于最新收盘K线计算选股（线程安全 + 带缓存）。non_blocking=True时若正在预热则返回空结果。"""
    cache = _load_json(PICKS_PATH, {})
    if _picks_fresh(cache, max_age_hours):
        return cache
    if non_blocking and WARMING["flag"]:
        return {"ts": time.time(), "date": None, "n_pool": 0,
                "codes": [], "items": [], "warming": True}

    with _PICKS_LOCK:
        cache = _load_json(PICKS_PATH, {})          # 双检：可能别的线程刚算完
        if _picks_fresh(cache, max_age_hours):
            return cache

        codes, names = get_pool()
        rows_map = md.fetch_klines(codes, days=120)

        # 信号只基于"已走完的K线"：盘中(15:05前)当日bar是半截数据，量比/动量都会失真。
        today_str = time.strftime("%Y-%m-%d")
        if not md.market_closed_today():
            rows_map = {c: (r[:-1] if r[-1]["date"] == today_str else r)
                        for c, r in rows_map.items()}

        latest_date = None
        for c in list(rows_map):
            d = rows_map[c][-1]["date"]
            if not latest_date or d > latest_date:
                latest_date = d
        # 只保留最新交易日有数据的股票
        idx_of = {c: (len(rows) - 1 if rows[-1]["date"] == latest_date else None) for c, rows in rows_map.items()}
        # 行业前沿倾斜：与回测 --industry-tilt 同口径（配置在 data/autotrade.json，默认关闭）
        tilt = float(_load_json(os.path.join(BASE, "data", "autotrade.json"), {})
                     .get("industry_tilt", 0.0))
        code2bk, ind_score_of = {}, {}
        if tilt > 0:
            try:
                import industry as ind_mod
                uni = ind_mod.BoardUniverse(quiet=True)
                stock_rows = md.get_stock_list(limit=600)   # 带行业名(当日缓存)
                code2bk = uni.code_industry({r[0]: r[4] for r in stock_rows})
                sc = uni.scores_at(latest_date)
                ind_score_of = {c: sc[bk]["score"] for c, bk in code2bk.items()
                                if bk and sc.get(bk) and sc[bk].get("score") is not None}
            except Exception:  # noqa: BLE001
                code2bk, ind_score_of = {}, {}
        cands = []
        for code, i in idx_of.items():
            if i is None:
                continue
            sig = st.compute_signal(rows_map[code], i, name=names.get(code, ""), code=code)
            if sig:
                score, reason = sig
                if tilt and ind_score_of.get(code) is not None:
                    score += tilt * (ind_score_of[code] - 0.5)
                    reason = reason + "; 行业%.2f" % ind_score_of[code]
                cands.append({"code": code, "name": names.get(code, ""),
                              "score": round(score, 3), "reason": reason,
                              "bk": code2bk.get(code, "")})
        cands.sort(key=lambda x: -x["score"])
        result = {"ts": time.time(), "date": latest_date, "n_pool": len(rows_map),
                  "codes": [c["code"] for c in cands],
                  "items": cands[:80]}           # 存更多候选，前端滚动框全部展示
        with open(PICKS_PATH, "w") as f:
            json.dump(result, f, ensure_ascii=False)
        return result


# ------------------------------------------------------------------ API

@app.route("/api/state")
def api_state():
    state = pf.load()
    picks = compute_picks(non_blocking=True)   # 预热中不阻塞页面轮询
    pick_items = picks.get("items", [])         # 全部候选(上限80)，前端滚动框展示
    codes = list(state["positions"].keys()) + [it["code"] for it in pick_items]
    seen, uniq = set(), []
    for c in codes:
        if c not in seen:
            seen.add(c)
            uniq.append(c)
    quotes = md.get_realtime(uniq) if uniq else {}

    positions_out = []
    total_mkt_val = 0.0
    for code, pos in state["positions"].items():
        q = quotes.get(code) or {}
        last = q.get("price") or pos.get("last_price") or pos["cost_price"]
        mv = last * pos["shares"]
        total_mkt_val += mv
        positions_out.append({
            "code": code, "name": pos["name"], "shares": pos["shares"],
            "cost": pos["cost_price"], "last": last,
            "pct_now": (last / pos["cost_price"] - 1) * 100 if pos["cost_price"] else 0,
            "mv": round(mv, 2), "peak": pos.get("peak", last),
            "buy_date": pos.get("buy_date"),
        })

    pick_rows = []
    for it in pick_items:
        q = quotes.get(it["code"]) or {}
        px = q.get("price")
        prev = q.get("prev_close")
        pick_rows.append({**it, "last": px,
                          "pct_chg": (px / prev - 1) * 100 if px and prev else None})

    eq = state["cash"] + total_mkt_val
    pf.record_equity(eq)                      # 每次轮询都累积真实资产曲线（节流在内部）
    at_cfg = at.load_cfg()
    return jsonify({
        "server_time": md.bj_strftime("%Y-%m-%d %H:%M:%S"),   # 北京时间(修复#1)
        "cash": round(state["cash"], 2),
        "initial_capital": state["initial_capital"],
        "equity": round(eq, 2),
        "total_return_pct": (eq / state["initial_capital"] - 1) * 100 if state["initial_capital"] else 0,
        "positions": positions_out,
        "trades": list(reversed(state["trades"][-60:])),
        "picks_date": picks.get("date"),
        "pick_pool_size": picks.get("n_pool", 0),
        "picks_warming": bool(picks.get("warming")),
        "picks_age_hours": round((time.time() - picks.get("ts", time.time())) / 3600, 1),
        "picks": pick_rows,
        # 自动交易(#3)
        "auto_enabled": bool(at_cfg.get("enabled")),
        "auto_max_positions": int(at_cfg.get("max_positions", 10)),
        "auto_industry_tilt": float(at_cfg.get("industry_tilt", 0.0)),
        "auto_max_per_industry": int(at_cfg.get("max_per_industry", 3)),
    })


@app.route("/api/equity")
def api_equity():
    """真实资产曲线 [[ms, value],...]，最右端≈最新。?level=day|month|year 控制粒度(默认日)。"""
    level = request.args.get("level", "day").lower()
    if level not in ("day", "month", "year"):
        level = "day"
    return jsonify({"series": pf.aggregate(pf.load_equity_series(), level),
                    "level": level, "server_time": md.bj_strftime("%Y-%m-%d %H:%M:%S")})


@app.route("/api/autotrade", methods=["POST"])
def api_autotrade():
    body = request.get_json(force=True) or {}
    if "enabled" in body:
        at.set_enabled(bool(body["enabled"]))
        return jsonify({"ok": True, "msg": "自动交易已%s" % ("开启" if body["enabled"] else "关闭")})
    cfg = at.load_cfg()
    for k in ("max_positions", "check_sec", "buy_interval_min"):
        if k in body:
            try:
                cfg[k] = int(body[k])
            except (TypeError, ValueError):
                continue
    for k in ("industry_tilt",):
        if k in body:
            try:
                cfg[k] = max(0.0, min(0.5, float(body[k])))
            except (TypeError, ValueError):
                continue
    for k in ("max_per_industry",):
        if k in body:
            try:
                cfg[k] = max(1, min(10, int(body[k])))
            except (TypeError, ValueError):
                continue
    at.save_cfg(cfg)
    return jsonify({"ok": True, "msg": "已更新自动交易配置"})


@app.route("/api/reset", methods=["POST"])
def api_reset():
    state = pf.reset()
    # 清空权益历史(每日序列+旧密集序列)，曲线从新本金重新计（保留回测曲线不受影响）
    for p in (pf.EQUITY_DAILY_PATH, pf.EQUITY_HIST_PATH):
        try:
            os.remove(p)
        except OSError:
            pass
    return jsonify({"ok": True, "msg": "已重置为初始100万"})



@app.route("/api/backtest")
def api_backtest():
    return jsonify(_load_json(BT_PATH, {}))


# ------------------------------------------------------------------ 行业前沿

_IND_CACHE = {"ts": 0.0, "data": None}   # 10分钟进程内缓存（板块数据当日基本不变）
_FETCH_SENT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data_cache", ".fetching")


def _board_as_of(uni):
    """最近完成交易日：各板块K线末日取众数。"""
    from collections import Counter
    last_dates = [arr[-1][0] for arr in uni._kl.values() if arr]
    if not last_dates:
        return None
    return Counter(last_dates).most_common(1)[0][0]


def compute_industries(force=False):
    """行业板块前沿分析：496板块得分 + 当前持仓行业暴露（板块数据未缓存时返回空结构）。"""
    if not force and _IND_CACHE["data"] is not None and (time.time() - _IND_CACHE["ts"]) < 600:
        return _IND_CACHE["data"]
    import industry as ind_mod
    fetching = os.path.exists(_FETCH_SENT)
    uni = ind_mod.BoardUniverse(quiet=True, offline=fetching)
    out = {"ok": False, "n_boards": 0, "n_scored": 0, "as_of": None,
           "leaders": [], "laggards": [], "holdings": []}
    if len(uni._kl) < 100:
        out["note"] = ("板块数据回填中（%d/496已缓存），完成后点刷新" % len(uni._kl)
                       if fetching else
                       "板块数据未缓存完整（%d/496）：运行 scripts/fetch_boards.py 后点刷新" % len(uni._kl))
        _IND_CACHE.update(ts=time.time(), data=out)
        return out
    as_of = _board_as_of(uni)
    if not as_of:
        out["note"] = "板块K线无数据"
        _IND_CACHE.update(ts=time.time(), data=out)
        return out
    sc = uni.scores_at(as_of)
    valid = sorted(((bk, v) for bk, v in sc.items() if v), key=lambda x: -x[1]["score"])
    if not valid:
        out["note"] = "无足够板块数据（需60日K线）"
        _IND_CACHE.update(ts=time.time(), data=out)
        return out
    import portfolio as pf
    state = pf.load()
    stock_rows = md.get_stock_list(limit=600)
    code_ind = {r[0]: r[4] for r in stock_rows}
    code2bk = uni.code_industry(code_ind)
    held_bk = {}
    for code in state["positions"]:
        bk = code2bk.get(code)
        if bk:
            held_bk[bk] = held_bk.get(bk, 0) + 1
    holdings = []
    for bk, n in sorted(held_bk.items(), key=lambda x: -(sc.get(bk) or {}).get("score", 0)):
        v = sc.get(bk) or {}
        holdings.append({"bk": bk, "name": uni.bk2name.get(bk, bk), "n": n,
                         "score": v.get("score"), "ret20": v.get("ret20")})
    out.update(ok=True, n_boards=len(uni.bk2name), n_scored=len(valid), as_of=as_of,
               leaders=[{"bk": bk, "name": uni.bk2name.get(bk, bk), **v} for bk, v in valid[:12]],
               laggards=[{"bk": bk, "name": uni.bk2name.get(bk, bk), **v} for bk, v in valid[-12:][::-1]],
               holdings=holdings)
    _IND_CACHE.update(ts=time.time(), data=out)
    return out


@app.route("/api/industries")
def api_industries():
    try:
        return jsonify(compute_industries(force=request.args.get("refresh") == "1"))
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "note": "行业模块异常: %s" % e})


@app.route("/api/buy", methods=["POST"])
def api_buy():
    body = request.get_json(force=True) or {}
    code = str(body.get("code", "")).strip()
    if len(code) != 6 or not code.isdigit():
        return jsonify({"ok": False, "msg": "代码格式错误"})
    state = pf.load()
    quotes = md.get_realtime([code])
    q = quotes.get(code) or {}
    price = body.get("price") or q.get("price")
    shares, msg = pf.buy(state, code, q.get("name", ""), float(price) if price else None)
    return jsonify({"ok": shares > 0, "msg": msg})


@app.route("/api/sell", methods=["POST"])
def api_sell():
    body = request.get_json(force=True) or {}
    code = str(body.get("code", "")).strip()
    state = pf.load()
    quotes = md.get_realtime([code])
    q = quotes.get(code) or {}
    price = float(body["price"]) if body.get("price") else q.get("price")
    shares, pnl_pct, msg = pf.sell(state, code, price)
    return jsonify({"ok": shares > 0, "msg": msg})


@app.route("/api/stopcheck", methods=["POST"])
def api_stopcheck():
    """手动触发移动止损检查（按最新价）"""
    state = pf.load()
    codes = list(state["positions"].keys())
    if not codes:
        return jsonify({"ok": True, "actions": []})
    quotes = md.get_realtime(codes)
    actions = pf.mark_to_market(state, quotes)
    return jsonify({"ok": True, "actions": [{"code": c, "msg": m} for c, m in actions.items()]})


# ------------------------------------------------------------------ 页面

INDEX_HTML = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>A股多因子选股 · 模拟盘</title>
<script src="https://cdn.jsdelivr.net/npm/echarts@5/dist/echarts.min.js"></script>
<style>
:root{--bg:#0e1117;--card:#161b24;--line:#232a36;--tx:#dce3ee;--dim:#8a94a6;
      --red:#f0524f;--green:#2ebd85;--gold:#e8b04b;}
*{box-sizing:border-box;margin:0;padding:0}
body{background:var(--bg);color:var(--tx);font:13px/1.6 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif;padding:18px 22px}
h1{font-size:19px;font-weight:700}.sub{color:var(--dim);font-size:12px;margin-top:2px}
.grid{display:grid;gap:14px;margin-top:16px}
.cols3{grid-template-columns:repeat(3,1fr)}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px}
.card h2{font-size:13px;color:var(--dim);font-weight:600;margin-bottom:10px;letter-spacing:.5px}
.big{font-size:26px;font-weight:700}.pos{color:var(--red)}.neg{color:var(--green)}
.kv{display:flex;justify-content:space-between;padding:3px 0;color:var(--dim)}
.kv b{color:var(--tx);font-weight:600}
table{width:100%;border-collapse:collapse;font-size:12.5px}
th{color:var(--dim);text-align:left;font-weight:500;padding:5px 8px;border-bottom:1px solid var(--line)}
td{padding:6px 8px;border-bottom:1px solid #1b212c;white-space:nowrap}
tr:hover td{background:#1a2130}
.reason{color:var(--dim);font-size:11.5px;max-width:340px;overflow:hidden;text-overflow:ellipsis;white-space:normal}
.scrollbox{max-height:352px;overflow-y:auto;border-radius:6px}
.scrollbox th{position:sticky;top:0;background:#1a2130;z-index:1}
button{background:#264f78;border:none;color:#fff;border-radius:6px;padding:4px 12px;cursor:pointer;font-size:12px}
button:hover{background:#2f639a}button.sellb{background:#5c3d78}
.autobtn{min-width:40px;padding:2px 10px;font-weight:700;border-radius:6px}
.autobtn.on{background:#1f7a4d}.autobtn.on:hover{background:#27945f}
.autobtn.off{background:#4a5568}.autobtn.off:hover{background:#5b687e}
.seg{display:inline-flex;border:1px solid var(--line);border-radius:6px;overflow:hidden;margin-left:auto;font-size:11.5px}
.seg button{border:none;background:#1a2130;color:var(--dim);padding:2px 10px}
.seg button.active{background:#2f639a;color:#fff}
.card h2 .right{float:right;font-weight:400}
.tag{display:inline-block;background:#1f2937;border:1px solid var(--line);border-radius:4px;padding:0 6px;color:var(--dim);font-size:11px;margin-left:6px}
#chart{width:100%;height:280px}
.note{color:var(--dim);font-size:11.5px;margin-top:8px;line-height:1.7}
.banner{background:#1a2433;border:1px solid #2b3b55;border-radius:10px;padding:10px 16px;font-size:12.5px;color:#9fc0e8;margin-top:16px;display:none}
</style></head><body>
<h1 style="display:flex;align-items:center;gap:14px">A股多因子选股 · 模拟盘
 <span class="tag" id="srvtime"></span>
 <button id="autobtn" class="autobtn off" style="margin-left:auto" title="开启后自动盯盘止损/止盈, 并从股票池按策略自动买入(最多10只)">⏻ 自动交易: 关</button>
 <button id="resetbtn" class="sellb" title="清空持仓与交易, 回到初始100万">重置账户</button>
</h1>
<div class="sub">策略：MA20&gt;MA60多头排列 + 20日动量 + 放量确认 + 波动约束 | T+1开盘买入(回测)/实时价(模拟) | 移动止损(成本9%/高点回撤12%) / 持有5日后获利回吐7%离场</div>

<div id="banner" class="banner"></div>

<div class="grid cols3">
 <div class="card"><h2>账户资产（实时估值）</h2>
   <div class="big" id="equity">-</div>
   <div class="kv"><span>总收益率</span><b id="ret">-</b></div>
   <div class="kv"><span>可用资金</span><b id="cash">-</b></div>
   <div class="kv"><span>持仓市值</span><b id="mvv">-</b></div>
   <div class="kv"><span>初始资金</span><b id="initcap">-</b></div>
   <div class="kv" style="margin-top:6px;border-top:1px solid var(--line);padding-top:8px">
     <span id="autostatuslbl">自动交易</span><b id="autostatus" class="neg">待机(最多10只)</b></div>
 </div>
 <div class="card"><h2>历史回测统计（真实行情）</h2><div id="bt" style="color:var(--dim)">加载中…</div></div>
 <div class="card"><h2>资产曲线 <span class="right">
   <span class="seg" id="seglevel" style="margin-right:8px"><button data-lv="day" class="active">日</button><button data-lv="month">月</button><button data-lv="year">年</button></span>
   <span class="seg"><button id="segreal" class="active">实时</button><button id="segbt">回测</button></span></span>
   </h2><div id="chart"></div></div>
</div>

<div class="grid cols3">
 <div class="card"><h2>当前持仓<button id="stopbtn" style="margin-left:10px;padding:2px 10px;font-size:11.5px">移动止损检查</button></h2>
   <table><thead><tr><th>代码/名称</th><th>成本</th><th>现价</th><th>盈亏%</th><th>股数</th><th></th></tr></thead>
   <tbody id="posbody"></tbody></table></div>

 <div class="card"><h2>策略选股推荐 <span class="tag" id="pickmeta"></span></h2>
   <div class="scrollbox">
   <table><thead><tr><th>#</th><th>代码/名称</th><th>现价</th><th>今日%</th><th>得分</th><th style="width:170px">买入</th><th>逻辑</th></tr></thead>
   <tbody id="pickbody"></tbody></table>
   </div>
 </div>

 <div class="card"><h2>最近交易记录</h2>
   <table><thead><tr><th>时间</th><th>操作</th><th>名称</th><th>价格</th><th>股数</th><th>备注</th></tr></thead>
   <tbody id="tradebody"></tbody></table></div>
</div>

<div class="grid" style="grid-template-columns:1fr">
 <div class="card"><h2>行业前沿（申万行业 · 20日动量60% + 60日动量20% + 主力净流入20%）
   <span class="right"><span class="tag" id="indmeta"></span>
   <button id="indrefresh" style="margin-left:8px;padding:1px 10px;font-size:11px">刷新</button></span></h2>
   <div id="indbody" style="color:var(--dim)">加载中…（首次需板块数据缓存, 约1-2分钟）</div>
   <div class="note" id="indnote"></div></div>
</div>

<div class="note">说明：① 行情来自腾讯/东方财富公开接口，盘中约3-5秒延迟；② 手动买入按最新实时价成交、动用1/3可用资金(最多3只)；自动交易则从股票池按策略分批买入(最多10只)，两者共用同一账户与止损规则；③ 费用=佣金万2.5(双边)+印花税万7.5(卖出)；④ 真实T+1开盘成交口径见「回测」。</div>

<script>
const $=id=>document.getElementById(id);
const fmt=n=>n==null?"-":Number(n).toLocaleString("zh-CN",{maximumFractionDigits:2});
const cls=p=>p>=0?"pos":"neg";
function pct(p){return p==null?"-":(p>=0?"+":"")+p.toFixed(2)+"%";}

async function j(u,o){const r=await fetch(u,o);return r.json()}

function render(s){
  $("srvtime").textContent=s.server_time+" (北京时间)";     // #1 server已返回北京时间
  $("equity").textContent="¥ "+fmt(s.equity);
  const r=$("ret");r.textContent=pct(s.total_return_pct);r.className=cls(s.total_return_pct);
  $("cash").textContent="¥ "+fmt(s.cash);
  $("initcap").textContent="¥ "+fmt(s.initial_capital);
  let mvv=0; s.positions.forEach(p=>mvv+=p.mv); $("mvv").textContent="¥ "+fmt(mvv);

  // #3 自动交易按钮 + 状态
  const ab=$("autobtn");
  if(ab){
    if(s.auto_enabled){ab.className="autobtn on";ab.textContent="⏻ 自动交易: 开";}
    else{ab.className="autobtn off";ab.textContent="⏻ 自动交易: 关";}
  }
  const as_=$("autostatus");
  if(as_){as_.textContent=s.auto_enabled?("运行中 · 最多"+(s.auto_max_positions||10)+"只"):"待机(最多"+(s.auto_max_positions||10)+"只)";as_.className=s.auto_enabled?"pos":"neg";}

  $("posbody").innerHTML=s.positions.length?s.positions.map(p=>`<tr>
    <td>${p.code} ${p.name}</td><td>${fmt(p.cost)}</td><td>${fmt(p.last)}${(p.buy_date?' <span class="tag">'+p.buy_date+'</span>':'')}</td>
    <td class="${cls(p.pct_now)}">${pct(p.pct_now)}</td><td>${p.shares}</td>
    <td><button class="sellb" onclick="doSell('${p.code}')">卖出</button></td></tr>`).join("")
   :'<tr><td colspan="6" style="color:var(--dim)">暂无持仓 — 打开右上「自动交易」或从右侧选股列表买入</td></tr>';

  $("pickmeta").textContent=s.picks_warming?"选股引擎预热中(首次约1分钟, 自动刷新)":((s.picks_date||"")+" · 池"+(s.pick_pool_size)+"只");
  $("pickbody").innerHTML=s.picks.length?s.picks.map((p,i)=>`<tr>
    <td>${i+1}</td><td>${p.code} ${p.name}</td><td>${fmt(p.last)}</td>
    <td class="${cls(p.pct_chg)}">${pct(p.pct_chg)}</td><td>${p.score}</td>
    <td><button onclick="doBuy('${p.code}','${(p.name||"").replace(/'/g,"")}')">买入</button></td>
    <td class="reason">${p.reason}</td></tr>`).join("")
   :(s.picks_warming?'<tr><td colspan="7" style="color:var(--dim)">选股引擎预热中… 首次需拉取约300只股票K线，请稍候自动刷新</td></tr>'
                    :'<tr><td colspan="7" style="color:var(--dim)">今日无符合条件的股票（趋势市才有信号，这本身就是风控）</td></tr>');

  $("tradebody").innerHTML=s.trades.length?s.trades.slice(0,25).map(t=>`<tr>
    <td>${t.time}</td><td class="${t.side==='buy'?'pos':'neg'}">${t.side==='buy'?'买入':'卖出'}</td>
    <td>${t.code} ${t.name}</td><td>${fmt(t.price)}</td><td>${t.shares}</td>
    <td style="color:var(--dim)">${t.note||""}</td></tr>`).join("")
   :'<tr><td colspan="6" style="color:var(--dim)">暂无交易</td></tr>';
}

async function doBuy(code,name){
  if(!confirm(`模拟买入 ${code} ${name}?\\n按最新价成交，动用约1/3可用资金`))return;
  const r=await j("/api/buy",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({code})});
  alert(r.msg); refresh();
}
async function doSell(code){
  if(!confirm(`模拟卖出 ${code}?`))return;
  const r=await j("/api/sell",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({code})});
  alert(r.msg); refresh();
}
$("stopbtn").onclick=async()=>{
  const r=await j("/api/stopcheck",{method:"POST"});
  if(r.actions&&r.actions.length)alert(r.actions.map(a=>a.msg).join("\\n"));
  else alert("检查完成，未触发止损");
  refresh();
};

let chart;
let CHART_MODE = "real";   // #2 "real" 实时资产曲线 | "bt" 回测曲线
let CHART_LEVEL = "day";   // #1 实时曲线粒度: day|month|year（默认日，可选年月）

// x轴标签按粒度自适应：日→MM-DD(跨年带年份)、月→YYYY-MM、年→YYYY
function axLabel(level,v){const d=new Date(v);const p=n=>String(n).padStart(2,"0");
  if(level==="year")return String(d.getFullYear());
  if(level==="month")return d.getFullYear()+"-"+p(d.getMonth()+1);
  return (d.getFullYear()!==new Date().getFullYear()?d.getFullYear():"")+ (p(d.getMonth()+1)+"-"+p(d.getDate()));}
function tipLabel(level,v){const d=new Date(v);const p=n=>String(n).padStart(2,"0");
  if(level==="year")return String(d.getFullYear());
  if(level==="month")return d.getFullYear()+"年"+(d.getMonth()+1)+"月";
  return d.getFullYear()+"-"+p(d.getMonth()+1)+"-"+p(d.getDate())+" "+p(d.getHours())+":"+p(d.getMinutes());}

function ensureChart(){ if(!chart && window.echarts) chart=echarts.init($("chart"),"dark",{backgroundColor:"transparent"}); return chart;}

// ---- #2 真实资产曲线：按粒度(日/月/年)x轴type=time, min/max钉死数据首尾 → 最右端恒为最新 ----
async function renderRealEquity(){
  if(CHART_MODE!=="real")return;
  const c=ensureChart(); if(!c)return;
  let d; try{d=await j("/api/equity?level="+CHART_LEVEL)}catch(e){return}
  CHART_LEVEL=d.level||CHART_LEVEL;   // 服务端可能纠正非法值
  syncLevelBtns();
  const s=d.series||[];
  if(s.length<2){
    c.setOption({backgroundColor:"transparent",xAxis:{show:false},yAxis:{show:false},series:[],
      title:{text:s.length?"累积第1个数据点…":"尚无实时数据(每日收盘后定型,盘中当日点实时更新)",left:"center",top:"middle",textStyle:{color:"#8a94a6",fontSize:12}}});
    return;
  }
  const min=s[0][0], max=s[s.length-1][0];
  c.setOption({backgroundColor:"transparent",title:{},
   tooltip:{trigger:"axis",formatter:p=>{const it=p[0];return tipLabel(CHART_LEVEL,it.value[0])+"\\n¥ "+fmt(it.value[1]);}},
   grid:{left:64,right:14,top:18,bottom:30},
   xAxis:{type:"time",min:min,max:max,axisLabel:{color:"#8a94a6",formatter:v=>axLabel(CHART_LEVEL,v)}},
   yAxis:{type:"value",scale:true,min:v=>Math.floor((v.min-(v.max-v.min)*0.5)/1000)*1000,max:v=>Math.ceil((v.max+(v.max-v.min)*0.2)/1000)*1000,axisLabel:{color:"#8a94a6",formatter:v=>(v/10000).toFixed(0)+"万"}},
   series:[{name:"实时资产",type:"line",data:s,smooth:.15,symbol:"none",connectNulls:true,
     lineStyle:{width:2,color:"#e8b04b"},areaStyle:{color:{type:"linear",x:0,y:0,x2:0,y2:1,
       colorStops:[{offset:0,color:"rgba(232,176,75,.28)"},{offset:1,color:"rgba(232,176,75,0)"}]}}}]
  },true);
}

// ---- 回测曲线（保留）----
async function renderBtEquity(){
  if(CHART_MODE!=="bt")return;
  const c=ensureChart(); if(!c)return;
  let b; try{b=await j("/api/backtest")}catch(e){return}
  if(!b||!b.equity_curve){c.setOption({series:[],xAxis:{show:false},yAxis:{show:false}});return}
  const dates=b.equity_curve.map(x=>x[0]),vals=b.equity_curve;
  c.setOption({backgroundColor:"transparent",title:{},
   tooltip:{trigger:"axis"},grid:{left:60,right:12,top:14,bottom:24},
   xAxis:{type:"category",data:dates,axisLabel:{color:"#8a94a6"}},
   yAxis:{type:"value",scale:true,axisLabel:{color:"#8a94a6",formatter:v=>(v/10000).toFixed(0)+"万"}},
   series:[{name:"回测资产",type:"line",data:vals,smooth:.2,symbol:"none",
     lineStyle:{width:2,color:"#5b8def"},areaStyle:{color:{type:"linear",x:0,y:0,x2:0,y2:1,
       colorStops:[{offset:0,color:"rgba(91,141,239,.22)"},{offset:1,color:"rgba(91,141,239,0)"}]}}}]
  },true);
}

// ---- 回测统计文本（不依赖曲线模式）----
async function loadBacktestText(){
  const b=await j("/api/backtest");
  if(!b||!b.period){$("bt").textContent="尚未回测 — 运行: python3 backtest.py";return}
  $("bt").innerHTML=`<div class="kv"><span>区间</span><b>${b.period[0]}~${b.period[1]}</b></div>
   <div class="kv"><span>总收益(百万本金)</span><b class="${cls(b.total_return_pct)}">${pct(b.total_return_pct)}</b></div>
   <div class="kv"><span>最大回撤</span><b>${b.max_drawdown_pct}%</b></div>
   <div class="kv"><span>交易/胜/负</span><b>${b.n_trades}/${b.wins}/${b.losses}</b></div>
   <div class="kv"><span style="font-size:15px">胜率</span><b style="color:var(--gold);font-size:17px">${b.win_rate_pct}%</b></div>
   <div class="kv"><span>平均盈/亏</span><b>+${b.avg_win_pct}% / ${b.avg_loss_pct}%</b></div>
   <div class="kv"><span>盈亏比PF</span><b>${b.profit_factor||"-"}</b></div>
   <div class="kv"><span>平均持仓</span><b>${b.avg_hold_days} 天</b></div>`;
}

function setSeg(){$("segreal").className=CHART_MODE==="real"?"active":"";$("segbt").className=CHART_MODE==="bt"?"active":"";
  $("seglevel").style.visibility=CHART_MODE==="real"?"visible":"hidden";}   // #1 粒度按钮仅实时模式有效
function syncLevelBtns(){[...$("seglevel").children].forEach(b=>b.className=b.dataset.lv===CHART_LEVEL?"active":"");}
[...$("seglevel").children].forEach(b=>b.onclick=()=>{CHART_LEVEL=b.dataset.lv;syncLevelBtns();renderRealEquity()});
$("segreal").onclick=()=>{CHART_MODE="real";setSeg();renderRealEquity()};
$("segbt").onclick=()=>{CHART_MODE="bt";setSeg();renderBtEquity()};

// #3 自动交易开关 / 重置账户
$("autobtn").onclick=async()=>{
  const on=$("autobtn").className.indexOf("on")<0;
  if(on&&!confirm("开启自动交易？\\n将每~30秒盯盘(止损/止盈)，并从股票池按策略自动买入，最多持有10只。"))return;
  const r=await j("/api/autotrade",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({enabled:on})});
  alert(r.msg); refresh();
};
$("resetbtn").onclick=async()=>{
  if(!confirm("重置账户？将清空持仓与交易记录，回到初始100万。(不影响回测)"))return;
  const r=await j("/api/reset",{method:"POST"});alert(r.msg);refresh();renderRealEquity();
};

// ---- 行业前沿卡片 ----
function indTbl(title,rows,empty){
  const body=rows.length?rows.map(b=>`<tr><td>${b.name}</td><td>${b.score}</td>
    <td class="${cls((b.ret20||0)*100)}">${pct((b.ret20||0)*100)}</td></tr>`).join("")
    :`<tr><td colspan="3" style="color:var(--dim)">${empty}</td></tr>`;
  return `<div style="flex:1;min-width:0"><h3 style="font-size:12px;color:var(--dim);margin:2px 0 4px">${title}</h3>
  <table><thead><tr><th>行业</th><th>得分</th><th>20日涨跌</th></tr></thead><tbody>${body}</tbody></table></div>`;
}
async function loadIndustries(refresh){
  const box=$("indbody");
  try{
    const d=await j("/api/industries"+(refresh?"?refresh=1":""));
    if(!d.ok){box.textContent=d.note||"板块数据未就绪";$("indnote").textContent="";return;}
    $("indmeta").textContent=(d.as_of||"")+" · "+(d.n_scored||0)+"/"+(d.n_boards||0)+"板块";
    const holds=(d.holdings||[]).length
      ? d.holdings.map(h=>`<span class="tag">${h.name}(${h.n}只) ${h.score??"-"}</span>`).join(" ")
      : "<span style='color:var(--dim)'>当前无持仓或持仓行业未匹配</span>";
    box.innerHTML=`<div style="display:flex;gap:18px">
      ${indTbl("领涨行业 TOP12",d.leaders||[],"暂无")}
      ${indTbl("落后行业 TOP12",d.laggards||[],"暂无")}</div>
      <div class="kv" style="margin-top:8px"><span>当前持仓行业暴露</span><b>${holds}</b></div>`;
    $("indnote").textContent="得分=0.6×rank(20日涨幅)+0.2×rank(60日涨幅)+0.2×rank(20日主力净流入强度)，横截面百分位。自动交易开启行业倾斜(默认关)时按此得分加分+每行业限3只。";
  }catch(e){box.textContent="加载失败: "+e;}
}
$("indrefresh").onclick=()=>loadIndustries(true);

async function refresh(){try{const s=await j("/api/state");render(s);renderRealEquity()}catch(e){
  $("banner").style.display="block";$("banner").textContent="连接服务器失败: "+e;}}

refresh();loadBacktestText();loadIndustries();setSeg();
setInterval(refresh,10000);window.onresize=()=>chart&&chart.resize();
</script></body></html>"""


@app.route("/")
def index():
    return INDEX_HTML


# ------------------------------------------------------------------ CLI

def _cli(args):
    if args.cmd == "status":
        s = pf.load()
        codes = list(s["positions"].keys())
        quotes = md.get_realtime(codes) if codes else {}
        print("现金: {:,.2f}".format(s["cash"]))
        for c, p in s["positions"].items():
            last = (quotes.get(c) or {}).get("price") or p.get("last_price", 0)
            pnl = (last / p["cost_price"] - 1) * 100 if p["cost_price"] else 0
            print("持仓: {} {} | 成本 {:>8.2f} 现价 {:>8.2f} ({:+6.2f}%) x{}股"
                  .format(c, p["name"], p["cost_price"], last, pnl, p["shares"]))
        eq = pf.equity_of(s)
        print("总资产: {:,.2f}  (收益率 {:+.2f}%)"
              .format(eq, (eq / s["initial_capital"] - 1) * 100))
    elif args.cmd == "buy":
        state = pf.load()
        q = md.get_realtime([args.code]).get(args.code) or {}
        px = args.price or q.get("price")
        shares, msg = pf.buy(state, args.code, q.get("name", ""), float(px))
        print(msg)
    elif args.cmd == "sell":
        state = pf.load()
        q = md.get_realtime([args.code]).get(args.code) or {}
        px = args.price or q.get("price")
        shares, pnl_pct, msg = pf.sell(state, args.code, float(px))
        print(msg + ("  (盈亏 %+.2f%%)" % (pnl_pct * 100) if pnl_pct is not None else ""))
    elif args.cmd == "stopcheck":
        state = pf.load()
        codes = list(state["positions"].keys())
        quotes = md.get_realtime(codes) if codes else {}
        actions = pf.mark_to_market(state, quotes)
        print("触发止损:" if actions else "未触发移动止损")
        for c, m in actions.items():
            print("  ", c, m)
    elif args.cmd == "picks":
        r = compute_picks(max_age_hours=args.refresh or 6.0)
        print("选股日期: %s (股票池%d只)" % (r.get("date"), r.get("n_pool")))
        for i, it in enumerate(r["items"][:20], 1):
            print("%2d. %-6s %-8s 得分%.3f  %s" % (i, it["code"], it["name"], it["score"], it["reason"]))
    elif args.cmd == "auto":
        if getattr(args, "action", None) == "on":
            at.set_enabled(True); print("自动交易已开启(最多%d只)。Web服务运行时由后台线程执行。" % at.load_cfg().get("max_positions", 10))
        elif getattr(args, "action", None) == "off":
            at.set_enabled(False); print("自动交易已关闭")
        else:
            c = at.load_cfg()
            print("自动交易: %s | 最多%d只 | 盯盘间隔%d秒 | 选股冷却%d分钟 | 行业倾斜%s(每行业≤%d只)"
                  % ("开启中" if c.get("enabled") else "待机", c.get("max_positions", 10),
                     c.get("check_sec", 30), c.get("buy_interval_min", 5),
                     c.get("industry_tilt", 0.0), c.get("max_per_industry", 3)))
    elif args.cmd == "industries":
        d = compute_industries(force=args.refresh)
        if not d.get("ok"):
            print("板块数据未就绪: %s" % d.get("note", ""))
            return
        print("行业前沿  %s  得分板块%d/%d" % (d["as_of"], d["n_scored"], d["n_boards"]))
        print("-- 领涨 TOP10 --")
        for b in d["leaders"][:10]:
            print("  %-12s 得分%.3f  20日%+.2f%%" % (b["name"], b["score"], (b.get("ret20") or 0) * 100))
        print("-- 落后 TOP10 --")
        for b in d["laggards"][:10]:
            print("  %-12s 得分%.3f  20日%+.2f%%" % (b["name"], b["score"], (b.get("ret20") or 0) * 100))
        if d["holdings"]:
            print("-- 当前持仓行业暴露 --")
            for h in d["holdings"]:
                print("  %-12s %d只  得分%s" % (h["name"], h["n"], h["score"]))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--refresh-picks", dest="refresh_picks", type=float, default=6.0)
    sub = ap.add_subparsers(dest="cmd")
    for c in ["status", "stopcheck"]:
        sub.add_parser(c)
    pb, ps = sub.add_parser("buy"), sub.add_parser("sell")
    for p in (pb, ps):
        p.add_argument("code"); p.add_argument("--price", type=float, default=None)
    pp = sub.add_parser("picks"); pp.add_argument("--refresh", type=float, default=6.0)
    pa = sub.add_parser("auto")
    pa.add_argument("action", nargs="?", choices=["on", "off"], default=None,
                    help="on/off切换; 不带参数则显示状态")
    pi = sub.add_parser("industries", help="行业前沿(申万行业动量+资金流)")
    pi.add_argument("--refresh", action="store_true", help="跳过10分钟缓存强制重算")

    args, rest = ap.parse_known_args()
    if args.cmd:
        _cli(args)
        return
    # 默认：启动web服务，并在后台预热选股
    import threading
    def warmup():
        try:
            print("[warmup] 计算今日选股(首次约1分钟)...")
            WARMING["flag"] = True
            r = compute_picks(max_age_hours=args.refresh_picks)
            print("[warmup] 完成: %s, %d只候选" % (r.get("date"), len(r.get("items", []))))
        except Exception as e:  # noqa: BLE001
            print("[warmup] 失败:", e)
        finally:
            WARMING["flag"] = False
    threading.Thread(target=warmup, daemon=True).start()
    at.start()                       # #3 启动自动交易后台引擎(是否执行取决于开关)
    print("Web界面: http://127.0.0.1:%d" % args.port)
    app.run(host="127.0.0.1", port=args.port, debug=False, threaded=True)


if __name__ == "__main__":
    main()
