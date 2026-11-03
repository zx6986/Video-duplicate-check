# -*- coding: utf-8 -*-
"""暂停/恢复冒烟：不打开 GUI，直接驱动 ScanGate + scan_folder。"""
import os
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import duplicate_finder as m

# ---------- 1. ScanGate 语义 ----------
g = m.ScanGate()
assert not g.is_set() and not g.paused
g.pause()
assert g.paused and not g.is_set()          # 暂停 != 停止
g.resume()
assert not g.paused
g.set()
assert g.is_set()
g.clear()
assert not g.is_set()

# 暂停期间 set stop -> wait_if_paused 立即返回（不挂死）
g2 = m.ScanGate()
g2.pause()
done = threading.Event()

def waiter():
    g2.wait_if_paused()
    done.set()

threading.Thread(target=waiter, daemon=True).start()
time.sleep(0.1)
assert not done.is_set(), "暂停中不应提前醒"
g2.set()
assert done.wait(2.0), "停止后 wait_if_paused 未在 2s 内返回"
print("ScanGate 语义 OK")

# ---------- 2. 构造临时目录：300 个文件，含重复 ----------
tmp = tempfile.mkdtemp(prefix="pause_smoke_")
for i in range(300):
    sub = os.path.join(tmp, f"d{i % 7}")
    os.makedirs(sub, exist_ok=True)
    with open(os.path.join(sub, f"f{i}.bin"), "wb") as fh:
        fh.write(os.urandom(64) * (1 + i % 3))   # 部分内容重复
with open(os.path.join(tmp, "dup_a.bin"), "wb") as fh:
    fh.write(b"X" * 4096)
with open(os.path.join(tmp, "dup_b.bin"), "wb") as fh:
    fh.write(b"X" * 4096)                        # 与 dup_a 逐字节相同

ARGS = dict(include_sub=True, min_size=1, need_content=True, need_name=True,
            need_meta=False, need_similar=False)

# ---------- 3. 基线：不暂停一次跑完 ----------
base = m.scan_folder(tmp, **ARGS)
base_groups = sorted(tuple(sorted(p for p, _, _ in g)) for g in base.content_groups)
assert not base.stopped and base_groups, "基线扫描应有重复组"

# ---------- 4. 中途暂停 -> 恢复 -> 跑完，结果必须一致 ----------
gate = m.ScanGate()
paused_once = threading.Event()

def status(msg):
    if "正在比对内容" in msg and not paused_once.is_set():
        paused_once.set()
        gate.pause()
        time.sleep(0.6)          # 停在半途足够久，确保循环真的被闸住
        gate.resume()

res = m.scan_folder(tmp, status=status, stop=gate, **ARGS)
assert not res.stopped, "暂停/恢复后不应标记为已停止"
res_groups = sorted(tuple(sorted(p for p, _, _ in g)) for g in res.content_groups)
assert res_groups == base_groups, "暂停/恢复后分组与一次跑完不一致！"
print("暂停/恢复结果一致性 OK（%d 组）" % len(res_groups))

# ---------- 5. 暂停中点停止：必须不挂死 ----------
gate2 = m.ScanGate()
stop_calls = []

def status2(msg):
    if "正在比对内容" in msg and not stop_calls:
        stop_calls.append(1)
        gate2.pause()

t = threading.Thread(target=lambda: m.scan_folder(tmp, status=status2, stop=gate2, **ARGS),
                     daemon=True)
t.start()
time.sleep(1.0)
gate2.set()                     # 暂停中直接停止
t.join(timeout=10)
assert not t.is_alive(), "暂停中停止后线程未在 10s 内退出（挂死）"
print("暂停中停止 OK")

import shutil
shutil.rmtree(tmp, ignore_errors=True)
print("SMOKE_ALL_OK")
