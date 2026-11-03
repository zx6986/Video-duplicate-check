# -*- coding: utf-8 -*-
"""GUI 层断点续扫冒烟：横幅出现/继续/丢弃/参数回填/关窗收尾。"""
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import tkinter as tk
import duplicate_finder as m

CKPT = m.checkpoint_path()
CCACHE = m.content_cache_path()
VCACHE = m.video_cache_path()

def clean():
    for p in (CKPT, CCACHE, VCACHE):
        if os.path.exists(p):
            os.remove(p)

def make_dir():
    d = tempfile.mkdtemp(prefix="gui_ckpt_")
    blob = os.urandom(256 * 1024)
    for i in range(20):
        with open(os.path.join(d, f"big{i}.bin"), "wb") as fh:
            fh.write(blob if i % 4 == 0 else os.urandom(256 * 1024))
    for i in range(3):
        sub = os.path.join(d, f"s{i}")
        os.makedirs(sub, exist_ok=True)
        with open(os.path.join(sub, "same_name.bin"), "wb") as fh:
            fh.write(os.urandom(256 * 1024))
    return d

ARGS = dict(include_sub=True, min_size=1, need_content=True, need_name=True,
            need_meta=False, need_similar=False)

def pump(app, until, timeout=30):
    t0 = time.time()
    while time.time() - t0 < timeout:
        app.root.update()
        if until():
            return True
        time.sleep(0.05)
    return False

def btn_state(btn):
    return str(btn.cget("state"))

# ---------- 1. 制造一个中断的扫描存档 ----------
clean()
d = make_dir()
gate = m.ScanGate()
def status(msg):
    if "正在校验同名文件的内容" in msg:
        gate.set()
m.scan_folder(d, status=status, stop=gate, **ARGS)
ckpt = m.load_checkpoint()
assert ckpt and "content" in ckpt["phases_done"], "应先有中断存档"

# ---------- 2. 启动 App：横幅应出现，文案含文件夹与已完成阶段 ----------
root = tk.Tk()
root.withdraw()
app = m.App(root)
assert app.resume_bar.winfo_manager() != "", "应显示续扫横幅"
label = app.resume_label.cget("text")
assert d in label and "内容查重" in label, f"横幅文案不对: {label}"
print("横幅出现 OK")

# ---------- 3. 点「继续上次扫描」：参数回填 + 真续扫 + 完成清存档 ----------
app._resume_scan()
assert app.folder_var.get() == d, "文件夹应回填"
assert not app.meta_var.get() and not app.similar_var.get(), "选项应回填"
assert btn_state(app.btn_start) == "disabled", "续扫也应进入扫描中状态"
ok = pump(app, lambda: btn_state(app.btn_start) == "normal")
assert ok, "续扫应在超时内完成"
assert app.result is not None and not app.result.stopped
assert not os.path.exists(CKPT), "完成后检查点应清除"
assert app.resume_bar.winfo_manager() == "", "完成后横幅应隐藏"
n_content = len(app.result.content_groups)
n_name = len(app.result.name_groups)
assert n_content >= 1 and n_name >= 1, f"续扫结果应有分组: {n_content}/{n_name}"
print(f"继续上次扫描 OK（内容组 {n_content}，同名组 {n_name}）")

# ---------- 4. 丢弃流程：再制造存档 -> 丢弃 -> 横幅隐藏、文件删除 ----------
gate2 = m.ScanGate()
def status2(msg):
    if "正在校验同名文件的内容" in msg:
        gate2.set()
m.scan_folder(d, status=status2, stop=gate2, **ARGS)
assert os.path.exists(CKPT)
app._offer_resume()
assert app.resume_bar.winfo_manager() != ""
app._discard_checkpoint()
assert not os.path.exists(CKPT)
assert app.resume_bar.winfo_manager() == ""
print("丢弃存档 OK")

# ---------- 5. 关窗收尾：扫描中关窗 -> 停止收尾 -> 窗口销毁 ----------
clean()
app.folder_var.set(d)
app.meta_var.set(False); app.similar_var.set(False); app.dense_var.set(False)
app.start_scan()
time.sleep(0.2)
assert app.worker.is_alive()
app._on_close()
assert app._closing and app.gate.is_set(), "关窗应触发停止收尾"
t0 = time.time()
while time.time() - t0 < 25:          # 轮询直到窗口被销毁
    try:
        if not root.winfo_exists():
            break
        root.update()
    except tk.TclError:
        break
    time.sleep(0.05)
alive = True
try:
    alive = bool(root.winfo_exists())
except tk.TclError:
    alive = False
assert not alive, "收尾后窗口应已销毁"
print("关窗收尾 OK")

try:
    root.destroy()
except tk.TclError:
    pass
clean()
shutil.rmtree(d, ignore_errors=True)
print("GUI_CKPT_SMOKE_OK")
