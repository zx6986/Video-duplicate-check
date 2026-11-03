# -*- coding: utf-8 -*-
"""断点续扫冒烟：中断 -> 存档 -> 续扫 -> 一致性 / 清单变更 / 完成清除。"""
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import duplicate_finder as m

CKPT = m.checkpoint_path()
CCACHE = m.content_cache_path()
VCACHE = m.video_cache_path()

def clean():
    for p in (CKPT, CCACHE, VCACHE):
        if os.path.exists(p):
            os.remove(p)

def make_dir():
    d = tempfile.mkdtemp(prefix="ckpt_")
    blob = os.urandom(256 * 1024)
    for i in range(24):
        with open(os.path.join(d, f"big{i}.bin"), "wb") as fh:
            fh.write(blob if i % 3 == 0 else os.urandom(256 * 1024))
    # 同名 + 同大小 + 不同内容 + >HEAD_LIMIT：内容阶段不会全文哈希它们（内容不同），
    # 名字阶段的 todo 列表才有活干，停止检查点才落得到循环里
    for i in range(3):
        sub = os.path.join(d, f"s{i}")
        os.makedirs(sub, exist_ok=True)
        with open(os.path.join(sub, "same_name.bin"), "wb") as fh:
            fh.write(os.urandom(256 * 1024))
    return d

ARGS = dict(include_sub=True, min_size=1, need_content=True, need_name=True,
            need_meta=False, need_similar=False)

def groups_of(res):
    return (
        sorted(tuple(sorted(p for p, _, _ in g)) for g in res.content_groups),
        sorted(tuple(sorted(p for p, _, _ in g)) for g in res.name_groups),
    )

# ---------- 1. 基线 ----------
clean()
d = make_dir()
base = m.scan_folder(d, **ARGS)
assert not os.path.exists(CKPT), "正常完成后检查点应被清除"
bg = groups_of(base)

# ---------- 2. 中断：名字阶段校验内容时停 -> 检查点应含 content ----------
clean()
stop_at_name = {"hit": False}
current_gate = {"g": None}
def status(msg):
    if "正在校验同名文件的内容" in msg and not stop_at_name["hit"]:
        stop_at_name["hit"] = True
        current_gate["g"].set()
gate = m.ScanGate()
current_gate["g"] = gate
res_stop = m.scan_folder(d, status=status, stop=gate, **ARGS)
assert res_stop.stopped, "应标记为已停止"
ckpt = m.load_checkpoint()
assert ckpt and "content" in ckpt["phases_done"], f"检查点应记录 content: {ckpt}"
assert "name" not in ckpt["phases_done"]
assert "similar" not in ckpt["phases_done"]
print(f"中断存档 OK（phases_done={ckpt['phases_done']}）")

# ---------- 3. 续扫：跳过 content，跑完 name，结果与基线一致 ----------
res_resume = m.scan_folder(d, resume=ckpt, **ARGS)
assert not res_resume.stopped
assert groups_of(res_resume) == bg, "续扫结果与一次跑完不一致！"
assert not os.path.exists(CKPT), "续扫完成后检查点应被清除"
print("续扫结果一致性 OK")

# ---------- 4. 清单变更：暂停期间加了文件 -> 存档作废，全量重算且结果正确 ----------
clean()
gate2 = m.ScanGate()
current_gate["g"] = gate2
stop_at_name["hit"] = False
res_stop2 = m.scan_folder(d, status=status, stop=gate2, **ARGS)
ckpt2 = m.load_checkpoint()
assert ckpt2
with open(os.path.join(d, "intruder.bin"), "wb") as fh:     # 清单变了
    fh.write(os.urandom(256 * 1024))
messages = []
res_resume2 = m.scan_folder(d, resume=ckpt2,
                            status=lambda msg: messages.append(msg), **ARGS)
assert any("不一致" in x for x in messages), f"应提示存档作废: {messages}"
bg2 = groups_of(base)
extra = bg2  # 基线没有 intruder，组集合不变（intruder 无同伴）
assert groups_of(res_resume2) == extra, "清单变更后重算结果应与基线一致"
print("清单变更防护 OK")

# ---------- 5. 版本不符 -> load_checkpoint 返回 None ----------
import json
with open(CKPT, "w", encoding="utf-8") as fh:
    json.dump({"version": 999, "phases_done": ["content"]}, fh)
assert m.load_checkpoint() is None
os.remove(CKPT)
# 损坏文件也不炸
with open(CKPT, "w", encoding="utf-8") as fh:
    fh.write("{not json")
assert m.load_checkpoint() is None
print("版本/损坏防护 OK")

# ---------- 6. groups 形状 round-trip（tuple 键 contains） ----------
clean()
d2 = make_dir()
r = m.scan_folder(d2, **ARGS)
payload = m.groups_to_checkpoint(r)
s = json.dumps(payload, ensure_ascii=False)          # 不能抛 TypeError
back = json.loads(s)
res2 = m.ScanResult()
m.groups_from_checkpoint(back, res2)
assert res2.content_groups == r.content_groups
assert res2.name_groups == r.name_groups
assert all(isinstance(f, tuple) for g in res2.content_groups for f in g)
print("分组形状 round-trip OK")

clean()
shutil.rmtree(d, ignore_errors=True)
shutil.rmtree(d2, ignore_errors=True)
print("CKPT_SMOKE_OK")
