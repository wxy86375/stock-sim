# -*- coding: utf-8 -*-
"""板块数据冷启动/补拉：行业板块列表 + 496板块K线 + 资金流。

用法: python3 scripts/fetch_boards.py [--force] [--rounds 6] [--pause 120]

多轮重试：东财主机(push2/push2his/push2delay)网络抖动时会自动故障切换，
但整站挂起时需要多轮补拉（已缓存的板块不会重复请求）。
"""
import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import market_data as md  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--force", action="store_true", help="忽略缓存强制重拉")
ap.add_argument("--rounds", type=int, default=6, help="最多补拉轮数")
ap.add_argument("--pause", type=int, default=120, help="轮间等待秒数")
a = ap.parse_args()

# 哨兵文件：告知Web端当前正在回填（此时 /api/industries 走离线只读缓存，
# 避免两个进程并发写同一份板块缓存文件）
SENT = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                    os.pardir, "data_cache", ".fetching")
os.makedirs(os.path.dirname(SENT), exist_ok=True)
with open(SENT, "w") as _f:
    _f.write(str(os.getpid()))


def _clean_sentinel():
    try:
        os.remove(SENT)
    except OSError:
        pass


import atexit  # noqa: E402
atexit.register(_clean_sentinel)


t0 = time.time()
bl = md.get_board_list(force=a.force)
bks = [r[0] for r in bl]
print("板块列表: %d 个板块" % len(bks), flush=True)

for rnd in range(1, a.rounds + 1):
    t1 = time.time()
    kl, ff = md.fetch_board_data(bks, days=400, workers=8)
    miss_k = [b for b in bks if b not in kl]
    miss_f = [b for b in bks if b not in ff or len(ff[b]) < 30]
    print("[轮%d] K线 %d/%d, 资金流完整 %d/%d, 本轮耗时 %.0fs"
          % (rnd, len(kl), len(bks), len(bks) - len(miss_f), len(bks), time.time() - t1), flush=True)
    if len(miss_k) <= 5 and len(miss_f) <= 10:
        break
    if rnd < a.rounds:
        print("[轮%d] K线缺%d个(%s...) 资金流缺%d个, %ds后重试"
              % (rnd, len(miss_k), miss_k[:5], len(miss_f), a.pause), flush=True)
        time.sleep(a.pause)

print("总耗时 %.0fs" % (time.time() - t0), flush=True)
print("最终: K线 %d/%d, 资金流完整 %d/%d" % (len(kl), len(bks), len(bks) - len(miss_f), len(bks)), flush=True)
if miss_k:
    print("K线缺失: %d %s" % (len(miss_k), miss_k[:20]), flush=True)
if miss_f:
    print("资金流不完整: %d %s" % (len(miss_f), miss_f[:20]), flush=True)
