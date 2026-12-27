# -*- coding: utf-8 -*-
"""内容哈希缓存冒烟。"""
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import duplicate_finder as m
import core

TOOL_CACHE = m.content_cache_path()

def clean():
    for p in (TOOL_CACHE, TOOL_CACHE + ".tmp"):
        if os.path.exists(p):
            os.remove(p)

# ---------- 1. 键格式 ----------
tmp = tempfile.mkdtemp(prefix="ccache_")
f1 = os.path.join(tmp, "a.bin")
with open(f1, "wb") as fh:
    fh.write(b"hello" * 100)
k = m.content_cache_key(f1)
assert k and k.count("|") == 2 and k.endswith(str(os.stat(f1).st_mtime_ns)), k
assert m.content_cache_key(os.path.join(tmp, "missing.bin")) is None
print("键格式 OK")

# ---------- 2. read_hash 缓存：未命中->计算->命中->改内容失效 ----------
clean()
cache = {}
d1 = m.read_hash(f1, cache=cache)
assert len(cache) == 1
d2 = m.read_hash(f1, cache=cache)          # 第二次应命中（不重算）
assert d1 == d2
# 无缓存路径结果一致
assert m.read_hash(f1) == d1
# limit 非 None（读头）不写缓存
h = m.read_hash(f1, limit=128, cache=cache)
assert len(cache) == 1
# 改内容 -> mtime 变 -> 键变 -> 重算
time.sleep(0.01)
with open(f1, "wb") as fh:
    fh.write(b"world" * 100)
d3 = m.read_hash(f1, cache=cache)
assert d3 != d1 and len(cache) == 2
print("read_hash 缓存 OK")

# ---------- 3. save/load + 剔除已删文件 ----------
cp = os.path.join(tmp, "cc.json")
cache2 = {m.content_cache_key(f1): d3}
m.save_content_cache(cp, cache2)
assert m.load_content_cache(cp) == cache2
os.remove(f1)
m.save_content_cache(cp, cache2)            # 文件没了 -> 被剔除
assert m.load_content_cache(cp) == {}
# 坏文件/不存在 -> 空字典不炸
assert m.load_content_cache(os.path.join(tmp, "nope.json")) == {}
print("save/load 剔除 OK")

# ---------- 4. 扫描级：第一次跑写入工具目录缓存，第二次应命中 ----------
# 文件必须 > HEAD_LIMIT(128KB) 且内容重复，才会走全文哈希分支（缓存只服务这条最贵的路径）
clean()
scan_dir = tempfile.mkdtemp(prefix="ccache_scan_")
blob = os.urandom(256 * 1024)
for i in range(30):
    with open(os.path.join(scan_dir, f"f{i}.bin"), "wb") as fh:
        fh.write(blob if i % 2 == 0 else os.urandom(256 * 1024))
ARGS = dict(include_sub=True, min_size=1, need_content=True, need_name=True,
            need_meta=False, need_similar=False)
r1 = m.scan_folder(scan_dir, **ARGS)
assert os.path.exists(TOOL_CACHE), "扫描结束后内容缓存应已落盘"
n_after_first = len(m.load_content_cache(TOOL_CACHE))
assert n_after_first > 0

# 第二次扫描：哈希全部命中缓存（用 monkeypatch 计数验证真的没重算）
calls = {"n": 0}
orig = m.read_hash
def counting_read_hash(path, limit=None, stop=None, cache=None):
    if limit is None and cache is not None:
        key = m.content_cache_key(path)
        if key and cache.get(key):
            calls["n"] += 1
    return orig(path, limit, stop, cache)
core.read_hash = counting_read_hash
try:
    r2 = m.scan_folder(scan_dir, **ARGS)
finally:
    core.read_hash = orig
g = lambda r: sorted(tuple(sorted(p for p, _, _ in x)) for x in r.content_groups)
assert g(r1) == g(r2), "缓存复用后分组应一致"
assert calls["n"] > 0, "第二次扫描应有缓存命中"
print(f"扫描级复用 OK（命中 {calls['n']} 次，缓存 {n_after_first} 条）")

clean()
shutil.rmtree(tmp, ignore_errors=True)
shutil.rmtree(scan_dir, ignore_errors=True)
print("CCACHE_SMOKE_OK")
