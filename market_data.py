# -*- coding: utf-8 -*-
"""行情数据模块：实时行情(腾讯) + 历史K线/股票列表(东方财富)，带本地缓存。"""
import json
import os
import random
import re as _re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(BASE_DIR, "data_cache")
os.makedirs(CACHE_DIR, exist_ok=True)

# 东财行情主机（互为镜像，网络抖动时故障切换）
_EM_HOSTS = ("push2.eastmoney.com", "push2his.eastmoney.com", "push2delay.eastmoney.com")
_GOOD_HOST: list = [None]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/124 Safari/537.36",
    "Referer": "https://quote.eastmoney.com/",
}


def _get(url, params=None, retries=2, timeout=10):
    last = None
    # 东财多主机故障切换：push2/push2his/push2delay 网络抖动时轮流挂，
    # 从上次成功的主机开始试，成功后记忆，减少无效重试。
    m = _re.match(r"^(http://)([^/]+)(/.*)$", url)
    if m and m.group(2) in _EM_HOSTS:
        variants = ["%s%s%s" % (m.group(1), h, m.group(3)) for h in _EM_HOSTS]
        if url in variants:
            variants.remove(url)
        variants.insert(0, url)
        if _GOOD_HOST[0] in variants:
            gi = variants.index(_GOOD_HOST[0])
            variants = variants[gi:] + variants[:gi]
    else:
        variants = [url]
    for v in variants:
        for i in range(retries + 1):
            try:
                r = requests.get(v, params=params, headers=HEADERS, timeout=timeout)
                if r.status_code == 200 and r.text.strip():
                    h = v.split("/")[2]
                    if h in _EM_HOSTS:
                        _GOOD_HOST[0] = h
                    return r
                last = RuntimeError("HTTP %s" % r.status_code)
            except Exception as e:  # noqa: BLE001
                last = e
            time.sleep(0.5 * (i + 1) + random.random() * 0.3)
    raise last


def secid(code):
    """6位代码 -> 东方财富secid"""
    return ("1." if code.startswith(("6", "9")) else "0.") + code


# ---------------------------------------------------------------- 股票列表

def get_stock_list(limit=250, force=False):
    """按总市值排序取前N只A股（沪深主板+创业板+科创板）。
    返回 [(code, name, price, mktcap_yuan, industry)]，industry=申万行业名(f100，与东财行业板块同名)。"""
    path = os.path.join(CACHE_DIR, "stock_list.json")
    today = time.strftime("%Y-%m-%d")
    if not force and os.path.exists(path):
        try:
            with open(path) as f:
                obj = json.load(f)
            if obj.get("date") == today and obj.get("v") == 2 and len(obj["rows"]) >= limit * 0.8:
                out = []
                for r in obj["rows"][:limit]:
                    out.append(tuple(list(r) + [""] * (5 - len(r)))[:5])
                return out
        except Exception:  # noqa: BLE001
            pass

    rows = []
    pn = 1
    try:
        while len(rows) < limit:
            r = _get("http://push2.eastmoney.com/api/qt/clist/get", params={
                "pn": pn, "pz": min(150, limit), "po": 1, "np": 1, "fltt": 2, "invt": 2,
                "fid": "f20",
                "fs": "m:0 t:6,m:0 t:80,m:1 t:2,m:1 t:23",
                "fields": "f12,f14,f2,f20,f100",
            })
            data = r.json().get("data") or {}
            diff = data.get("diff") or []
            if isinstance(diff, dict):
                diff = list(diff.values())
            if not diff:
                break
            for it in diff:
                code, name, price, mcap = str(it["f12"]), str(it["f14"]), it.get("f2"), it.get("f20")
                ind = it.get("f100")
                ind = ind if isinstance(ind, str) and ind else ""
                if len(code) == 6 and code.isdigit() and isinstance(mcap, (int, float)):
                    rows.append([code, name, price, mcap, ind])
            pn += 1
            if pn > 5:
                break
    except Exception:  # noqa: BLE001  网络抖动 → 旧缓存兜底（stale 兜底，与 K线同模式）
        if os.path.exists(path):
            try:
                with open(path) as f:
                    obj = json.load(f)
                old = obj.get("rows") or []
                if obj.get("v") == 2 and old:
                    print("[stale] 股票列表网络失败，回退旧缓存(%d行, %s)"
                          % (len(old), obj.get("date")))
                    return [tuple(list(r) + [""] * (5 - len(r)))[:5]
                            for r in old[:limit]]
            except Exception:  # noqa: BLE001
                pass
        raise

    with open(path, "w") as f:
        json.dump({"v": 2, "date": today, "rows": rows}, f)
    return [tuple(r) for r in rows[:limit]]


# ---------------------------------------------------------------- 历史K线

def _bj_now():
    """当前北京时间 (tm_hour/tm_min)，系统时钟为任意时区。"""
    return time.gmtime(time.time() + 8 * 3600)


def market_closed_today():
    """北京时间15:05后视为当日K线已完整。"""
    return (_bj_now().tm_hour, _bj_now().tm_min) >= (15, 5)


def bj_strftime(fmt="%Y-%m-%d %H:%M:%S"):
    """按北京时间格式化当前时间（系统时钟为任意时区）。用于所有面向用户的展示。"""
    return time.strftime(fmt, time.gmtime(time.time() + 8 * 3600))


def bj_epoch_ms():
    """当前 Unix 毫秒（时区无关，前端按 Asia/Shanghai 渲染）。"""
    return int(time.time() * 1000)


def _kline_cache_valid(meta):
    """缓存有效性：同一天内，盘中(15:05前)最长用1小时；收盘后只认收盘时刻之后抓的数据。"""
    if not meta or meta.get("date") != time.strftime("%Y-%m-%d"):
        return False
    ts = meta.get("ts", 0)
    if market_closed_today():
        fetched_bj = time.gmtime(ts + 8 * 3600) if ts else None
        return bool(fetched_bj and (fetched_bj.tm_hour, fetched_bj.tm_min) >= (15, 5))
    # 盘中：1小时内的数据可用（当日bar未完成，但价格/量级足够用于模拟盘估值）
    return ts > 0 and time.time() - ts < 3600


def _read_kline_file(path):
    """读取K线缓存文件，返回 (meta, rows)。文件不存在/损坏时返回 ({}, [])"""
    try:
        with open(path) as f:
            head = f.readline().strip()
        # 头行是纯JSON（如 {"date": "2026-11-17", "ts": 1.0}），直接解析整行
        meta = json.loads(head) if head.startswith("{") else {}
        rows = []
        with open(path) as f:
            for line in f:
                p = line.strip().split(",")
                if len(p) >= 7 and not line.startswith("{"):
                    rows.append({"date": p[0], "open": float(p[1]), "close": float(p[2]),
                                 "high": float(p[3]), "low": float(p[4]),
                                 "volume": float(p[5]), "amount": float(p[6])})
        return meta, rows
    except Exception:  # noqa: BLE001
        return {}, []


def _kline(sid, fname, days, force, cache_check=None):
    """按secid抓日K并落盘缓存（存全历史，返回最近days根）。返回 list[dict] 日期升序。

    cache_check(meta, rows)->bool 决定缓存有效期：个股用 _kline_cache_valid（盘中1小时，严格）；
    板块用 _board_cache_ok（盘中旧缓存即可）。网络失败时回退旧缓存(>=80根)后raise。
    """
    path = os.path.join(CACHE_DIR, fname)
    today = time.strftime("%Y-%m-%d")
    if not force and os.path.exists(path):
        meta, rows = _read_kline_file(path)
        valid = cache_check(meta, rows) if cache_check is not None else _kline_cache_valid(meta)
        if valid and rows:
            return rows[-days:]

    try:
        r = _get("http://push2his.eastmoney.com/api/qt/stock/kline/get", params={
            "secid": sid,
            "fields1": "f1,f2,f3",
            "fields2": "f51,f52,f53,f54,f55,f56,f57",
            "klt": 101, "fqt": 1, "beg": 0, "end": 20500101,
        })
    except Exception:  # noqa: BLE001
        # 盘中网络抖动/限流时回退旧缓存：信号可能滞后一天，但保住股票池覆盖
        if os.path.exists(path):
            _, old_rows = _read_kline_file(path)
            if len(old_rows) >= 80:
                return old_rows[-days:]
        raise
    kl = (r.json().get("data") or {}).get("klines") or []
    rows = []
    for line in kl:
        p = line.split(",")
        if len(p) >= 7:
            rows.append({"date": p[0], "open": float(p[1]), "close": float(p[2]),
                         "high": float(p[3]), "low": float(p[4]),
                         "volume": float(p[5]), "amount": float(p[6])})

    with open(path, "w") as f:
        f.write(json.dumps({"date": today, "ts": time.time()}) + "\n")
        for x in rows:
            f.write("%s,%s,%s,%s,%s,%s,%s\n" % (x["date"], x["open"], x["close"],
                                                 x["high"], x["low"], x["volume"], x["amount"]))
    return rows[-days:]


def get_kline(code, days=600, force=False):
    """前复权日K。返回 list[dict]: date/open/close/high/low/volume(手)/amount(元)，日期升序"""
    return _kline(secid(code), "kline_%s.csv" % code, days, force)


def _board_cache_ok(meta, rows):
    """板块K线缓存有效性（比个股宽松）：15:05前调用方统一剥离当日未完成bar，
    故盘中旧缓存即可用；收盘后要求当日抓过且末bar为当日，确保含今天完整bar。"""
    if not rows:
        return False
    today = time.strftime("%Y-%m-%d")
    if not market_closed_today():
        return True
    return meta.get("date") == today and rows[-1]["date"] == today


def get_board_kline(bk, days=600, force=False):
    """板块指数日K（secid=90.BKxxxx）。缓存有效性见 _board_cache_ok。"""
    return _kline("90." + bk, "kline_%s.csv" % bk, days, force, cache_check=_board_cache_ok)


def get_board_list(force=False):
    """东财行业板块列表（t:2，申万2021全分类约496个板块）。
    返回 [(bk, name, chg_pct, up_n, down_n, leader, leader_chg)]。每日缓存。"""
    path = os.path.join(CACHE_DIR, "board_list.json")
    today = time.strftime("%Y-%m-%d")
    if not force and os.path.exists(path):
        try:
            with open(path) as f:
                obj = json.load(f)
            if obj.get("date") == today and len(obj.get("rows", [])) >= 100:
                return [tuple(r) for r in obj["rows"]]
        except Exception:  # noqa: BLE001
            pass

    rows, pn = [], 1
    while True:
        r = _get("http://push2.eastmoney.com/api/qt/clist/get", params={
            "pn": pn, "pz": 100, "po": 1, "np": 1, "fltt": 2, "invt": 2,
            "fid": "f12", "fs": "m:90 t:2",
            "fields": "f12,f14,f3,f104,f105,f128,f136",
        })
        data = r.json().get("data") or {}
        diff = data.get("diff") or []
        if isinstance(diff, dict):
            diff = list(diff.values())
        if not diff:
            break
        for it in diff:
            rows.append([str(it.get("f12", "")), str(it.get("f14", "")),
                         it.get("f3"), it.get("f104"), it.get("f105"),
                         str(it.get("f128", "")), it.get("f136")])
        if len(diff) < 100 or pn > 8:
            break
        pn += 1

    with open(path, "w") as f:
        json.dump({"date": today, "rows": rows}, f)
    return [tuple(r) for r in rows]


def _read_fflow_file(path):
    try:
        with open(path) as f:
            head = f.readline().strip()
        meta = json.loads(head) if head.startswith("{") else {}
        rows = []
        with open(path) as f:
            for line in f:
                p = line.strip().split(",")
                if len(p) >= 2:
                    rows.append({"date": p[0], "main_net": float(p[1])})
        return meta, rows
    except Exception:  # noqa: BLE001
        return {}, []


def get_board_fflow(bk, days=600, force=False):
    """板块主力净流入日历史（元，升序 [{date, main_net}]）。缓存同 _board_cache_ok 口径。"""
    path = os.path.join(CACHE_DIR, "fflow_%s.csv" % bk)
    today = time.strftime("%Y-%m-%d")
    if not force and os.path.exists(path):
        meta, rows = _read_fflow_file(path)
        if rows:
            if not market_closed_today():
                return rows[-days:]
            # 收盘后要求当日抓过且数据完整（push2delay 只回最近1天，短缓存视为未完成）
            if meta.get("date") == today and len(rows) >= 30:
                return rows[-days:]
    try:
        r = _get("http://push2his.eastmoney.com/api/qt/stock/fflow/kline/get", params={
            "secid": "90." + bk,
            "fields1": "f1,f2,f3",
            "fields2": "f51,f52",
            "klt": 101, "beg": 0, "end": 20500101,
        })
    except Exception:  # noqa: BLE001
        if os.path.exists(path):
            _, old_rows = _read_fflow_file(path)
            if len(old_rows) >= 80:
                return old_rows[-days:]
        raise
    kl = (r.json().get("data") or {}).get("klines") or []
    rows = []
    for line in kl:
        p = line.split(",")
        if len(p) >= 2:
            try:
                rows.append({"date": p[0], "main_net": float(p[1])})
            except ValueError:
                continue
    # 短响应自愈：本次拿到的天数比旧缓存还少/相近时不覆盖旧缓存（等 push2his 恢复后补全）
    if len(rows) < 30 and os.path.exists(path):
        _, old_rows = _read_fflow_file(path)
        if len(old_rows) >= len(rows):
            return (old_rows if len(old_rows) > len(rows) else rows)[-days:]
    with open(path, "w") as f:
        f.write(json.dumps({"date": today, "ts": time.time()}) + "\n")
        for x in rows:
            f.write("%s,%s\n" % (x["date"], x["main_net"]))
    return rows[-days:]


def fetch_board_data(bks, days=600, workers=8):
    """并发拉取板块K线+资金流（冷启动用）。失败回退旧缓存。
    返回 ({bk: kline_rows}, {bk: fflow_rows})；K线不足80根的板块从K线字典剔除。"""
    kl_out, ff_out = {}, {}
    n_fail = 0

    def _one(bk):
        r = None
        try:
            r = get_board_kline(bk, days)
        except Exception:  # noqa: BLE001
            if os.path.exists(os.path.join(CACHE_DIR, "kline_%s.csv" % bk)):
                _, old = _read_kline_file(os.path.join(CACHE_DIR, "kline_%s.csv" % bk))
                r = old[-days:] if len(old) >= 80 else None
        f = None
        try:
            f = get_board_fflow(bk, days)
        except Exception:  # noqa: BLE001
            if os.path.exists(os.path.join(CACHE_DIR, "fflow_%s.csv" % bk)):
                _, old = _read_fflow_file(os.path.join(CACHE_DIR, "fflow_%s.csv" % bk))
                f = old[-days:] if len(old) >= 80 else None
        return bk, r, f

    with ThreadPoolExecutor(max_workers=workers) as ex:
        for bk, r, f in ex.map(_one, bks):
            if r and len(r) >= 80:
                kl_out[bk] = r
            if f:
                ff_out[bk] = f
            if r is None:
                n_fail += 1
    if n_fail:
        print("     [warn] %d个板块K线不足（将按中性分处理）" % n_fail)
    return kl_out, ff_out


def fetch_klines(codes, days=600, workers=8):
    """并发抓取多只股票K线，返回 {code: rows}。

    优先新数据；网络失败时回退本地旧缓存（哪怕隔了几天），保证股票池覆盖不被限流/断网静默缩小。
    只有完全没有历史数据的代码才会被剔除。
    """
    out = {}
    stale_count = 0
    for c in codes:
        path = os.path.join(CACHE_DIR, "kline_%s.csv" % c)
        _, old_rows = _read_kline_file(path) if os.path.exists(path) else ({}, [])
        try:
            rows = get_kline(c, days)   # 内部已带当日缓存校验，失败时返回旧缓存并抛回
            out[c] = rows
        except Exception:  # noqa: BLE001
            if len(old_rows) >= 80:     # 新数据拿不到 → 用旧缓存兜底
                out[c] = old_rows[-days:]
                stale_count += 1
    if stale_count:
        print("     [warn] %d只股票使用本地旧缓存(网络/限流)" % stale_count)
    return out


def fetch_klines_parallel(codes, days=600, workers=8):
    """并发版抓取（首次冷启动用）。返回 {code: rows}，失败且无旧缓存的跳过。"""
    def _one(code):
        path = os.path.join(CACHE_DIR, "kline_%s.csv" % code)
        try:
            return code, get_kline(code, days)
        except Exception:  # noqa: BLE001
            if os.path.exists(path):
                _, old_rows = _read_kline_file(path)
                if len(old_rows) >= 80:
                    return code, old_rows[-days:]
            return code, None

    out = {}
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for c, rows in ex.map(_one, codes):
            if rows and len(rows) >= 80:
                out[c] = rows
    return out


# ---------------------------------------------------------------- 实时行情

def get_realtime(codes):
    """批量实时行情(腾讯)。返回 {code: {...}}，price/current 为最新价。"""
    url_codes = [("sh" if c.startswith(("6", "9")) else "sz") + c for c in codes]
    result = {}
    for i in range(0, len(url_codes), 50):
        chunk = url_codes[i:i + 50]
        try:
            r = requests.get("https://qt.gtimg.cn/q=" + ",".join(chunk), headers=HEADERS, timeout=8)
            text = r.content.decode("gbk", errors="ignore")
        except Exception as e:  # noqa: BLE01
            print("  [warn] 实时行情请求失败: %s" % e)
            continue
        for line in text.split(";"):
            line = line.strip()
            if "=" not in line or '"' not in line:
                continue
            var, payload = line.split("=", 1)
            f = payload.strip('"').split("~")
            if len(f) < 40:
                continue
            code = var[-6:]

            def num(idx):
                try:
                    return float(f[idx])
                except Exception:  # noqa: BLE001
                    return None

            result[code] = {
                "name": f[1], "price": num(3), "prev_close": num(4), "open": num(5),
                "volume_lots": num(6), "time": f[30] if len(f) > 30 else "",
                "change": num(31), "pct_chg": num(32), "high": num(33), "low": num(34),
                "amount_wan": num(37), "turnover_rate": num(38),
            }
    return result
