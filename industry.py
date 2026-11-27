# -*- coding: utf-8 -*-
"""行业前沿模块：申万行业(东财行业板块)动量+资金流评分，个股行业软倾斜。

数据口径（2026-11-27 实证，详见 docs/industry-frontier-plan.md）：
  - 行业板块 = 东财 t:2 板块列表（申万2021全分类，496个，一/二/三级混排）
  - 个股行业归属 = 个股 clist f100 字段，与板块名同套分类，精确匹配（实测100%）
  - 板块K线 secid=90.BKxxxx（fqt=1）；资金流 fflow/kline/get 同 90. 前缀（f52=主力净流入,元）

板块得分（决策日 t，只用 ≤t 的 bar，无前视）：
  score_b = 0.75*rank(ret20) + 0.25*rank(ret60)
  ret20/ret60: 板块20/60日涨幅
  rank 为全部板块横截面百分位 [0,1]；缺失项按中性 0.5 计。
  数据不足的板块 score=None（不参与倾斜）。
  历史：原设计 0.6*rank(ret20)+0.2*rank(ret60)+0.2*rank(flow20)，2026-11-27 消融
  判定资金流分项 OOS 无贡献后砍除（WEIGHTS 注释有依据），flow20 仍在 scores_at
  输出中供展示层使用。

已知口径限制（文档明示）：个股→行业映射用当日 f100 作用于全历史回测；
板块指数历史由东财按当前成分维护。v2 计划以 f100 每日快照根治。
"""
import bisect
import os

import market_data as md

NEED_DAYS = 300                  # 板块数据回取深度（60日窗口 + 回测起点余量）
# 生产权重 2026-11-27 消融定稿（OOS 150d, tilt=0.5, 见 docs/industry-frontier-plan.md §10）:
#   full(0.6,0.2,0.2) -23.52% / 砍资金流(0.75,0.25,0.0) -21.45%（收益+2.07pp、回撤+1.24pp）
#   → 资金流分项无 OOS 贡献，按 §5-3 消融规则砍除；fflow 数据管道保留（展示层仍用）。
#   窗口稳定性（§5-4）：20→{15,25}×60→{40,120} 全组合 Spearman 0.743~0.990 ≥ 0.7，通过。
WEIGHTS = (0.75, 0.25, 0.0)      # (ret20, ret60, flow20)
W_SHORT, W_LONG = 20, 60


def _rank_map(vals):
    """{值: 百分位rank[0,1]}，并列取平均名次。O(n log n)。"""
    order = sorted(vals)
    n = len(order)
    out = {}
    if n == 0:
        return out
    if n == 1:
        out[order[0]] = 0.5
        return out
    i = 0
    while i < n:
        j = i
        while j + 1 < n and order[j + 1] == order[i]:
            j += 1
        out[order[i]] = ((i + j) / 2.0) / (n - 1)
        i = j + 1
    return out


class BoardUniverse:
    """板块打分集：加载板块列表 + 板块K线 + 资金流，提供任意决策日(无前视)的板块得分。

    同一实例内同一 as_of_date 只算一次（内部缓存）。K线/资金流走 market_data 文件缓存，
    当日重复构造实例基本零网络开销。
    """

    def __init__(self, days=NEED_DAYS, quiet=False, offline=False,
                 weights=None, short_win=None, long_win=None):
        """offline=True 时只读本地文件缓存、不发网络请求（用于回填进程运行期间，
        避免两个进程并发写同一份缓存文件）。
        weights/short_win/long_win 可注入（消融与窗口稳定性验证用），默认=模块常量。"""
        self.quiet = quiet
        self.WEIGHTS = tuple(weights) if weights else WEIGHTS
        self.W_SHORT = int(short_win) if short_win else W_SHORT
        self.W_LONG = int(long_win) if long_win else W_LONG
        bl = md.get_board_list()
        self.name2bk = {name: bk for bk, name, *_ in bl}
        self.bk2name = {bk: name for bk, name, *_ in bl}
        self.list_by_bk = {r[0]: r for r in bl}
        bks = list(self.bk2name)
        if offline:
            kl, ff = {}, {}
            for bk in bks:
                p = os.path.join(md.CACHE_DIR, "kline_%s.csv" % bk)
                if os.path.exists(p):
                    _, rows = md._read_kline_file(p)
                    if len(rows) >= 80:
                        kl[bk] = rows[-days:]
                p2 = os.path.join(md.CACHE_DIR, "fflow_%s.csv" % bk)
                if os.path.exists(p2):
                    _, frows = md._read_fflow_file(p2)
                    if frows:
                        ff[bk] = frows[-days:]
        else:
            kl, ff = md.fetch_board_data(bks, days=days)
        # 瘦身只留 (date, close, amount)，省内存
        self._kl = {bk: [(r["date"], r["close"], r["amount"]) for r in rows]
                    for bk, rows in kl.items()}
        self._ff = {bk: [(r["date"], r["main_net"]) for r in rows] for bk, rows in ff.items()}
        self._cache = {}
        if not quiet:
            print("     板块数据: K线 %d/%d, 资金流 %d/%d" % (len(kl), len(bks), len(ff), len(bks)))

    def kl_dates(self):
        """各板块K线日期列表（供判断最近完成交易日）。"""
        return [[t[0] for t in arr] for arr in self._kl.values()]

    def code_industry(self, codes_ind):
        """{code: 行业名} -> {code: BK码}（行业名缺失/对不上 → None）。"""
        return {c: self.name2bk.get(ind) for c, ind in codes_ind.items()}

    def scores_at(self, as_of_date):
        """决策日 as_of_date 的全板块得分。只用 ≤as_of_date 的 bar。

        返回 {bk: {"score","ret20","ret60","flow20"} | None}（None=数据不足,中性）。
        """
        hit = self._cache.get(as_of_date)
        if hit is not None:
            return hit

        last_idx = {}
        for bk, arr in self._kl.items():
            j = bisect.bisect_right([t[0] for t in arr], as_of_date) - 1
            if j >= self.W_LONG + 1:
                last_idx[bk] = j
        if not last_idx:
            self._cache[as_of_date] = {bk: None for bk in self.bk2name}
            return self._cache[as_of_date]

        ret20, ret60, flow20 = {}, {}, {}
        for bk, j in last_idx.items():
            arr = self._kl[bk]
            c_j, c_s, c_l = arr[j][1], arr[j - self.W_SHORT][1], arr[j - self.W_LONG][1]
            if c_s > 0:
                ret20[bk] = c_j / c_s - 1.0
            if c_l > 0:
                ret60[bk] = c_j / c_l - 1.0
            ff = self._ff.get(bk)
            if not ff or len(ff) < self.W_SHORT:
                continue
            fj = bisect.bisect_right([t[0] for t in ff], as_of_date) - 1
            if fj < self.W_SHORT - 1:
                continue
            kamt = {t[0]: t[2] for t in arr[j - self.W_SHORT: j + 1]}
            num = den = 0.0
            for dt, net in ff[fj - self.W_SHORT + 1: fj + 1]:
                num += net
                den += kamt.get(dt, 0.0)
            if den > 0:
                flow20[bk] = num / den

        r20 = _rank_map(list(ret20.values()))
        r60 = _rank_map(list(ret60.values()))
        rf = _rank_map(list(flow20.values()))
        out = {}
        for bk in self.bk2name:
            if bk not in last_idx:
                out[bk] = None
                continue
            out[bk] = {
                "score": round(self.WEIGHTS[0] * r20.get(ret20[bk], 0.5)
                               + self.WEIGHTS[1] * r60.get(ret60[bk], 0.5)
                               + self.WEIGHTS[2] * rf.get(flow20.get(bk), 0.5), 4),
                "ret20": ret20.get(bk),
                "ret60": ret60.get(bk),
                "flow20": flow20.get(bk),
            }
        self._cache[as_of_date] = out
        return out
