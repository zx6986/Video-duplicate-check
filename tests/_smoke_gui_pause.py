# -*- coding: utf-8 -*-
"""GUI 暂停状态机无头验证（root.withdraw()，不弹窗）。"""
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import tkinter as tk
import duplicate_finder as m

root = tk.Tk()
root.withdraw()
app = m.App(root)

def state():
    return (str(app.btn_start.cget("state")), str(app.btn_pause.cget("state")),
            app.btn_pause.cget("text"), str(app.btn_stop.cget("state")))

# 空闲态：开始可用，暂停/停止禁用，文字为「暂停」
assert state() == ("normal", "disabled", "暂停", "disabled"), state()

# 构造一个小目录并起一次真扫描
tmp = tempfile.mkdtemp(prefix="gui_pause_")
for i in range(120):
    with open(os.path.join(tmp, f"f{i}.bin"), "wb") as fh:
        fh.write(os.urandom(64) * (1 + i % 3))
app.folder_var.set(tmp)
app.meta_var.set(False); app.similar_var.set(False); app.dense_var.set(False)
app.start_scan()
time.sleep(0.3)   # 让 worker 起来
# 扫描中：开始禁用，暂停/停止可用
assert state() == ("disabled", "normal", "暂停", "normal"), state()

# 点暂停 -> 按钮变「继续」，进度条停
app.toggle_pause()
assert app.gate.paused and state()[1:3] == ("normal", "继续"), state()
# 再点 -> 恢复
app.toggle_pause()
assert not app.gate.paused and state()[1:3] == ("normal", "暂停"), state()

# 等扫描自然结束 -> finish_controls 复位
for _ in range(100):
    root.update()
    if app.btn_start.cget("state") == "normal":
        break
    time.sleep(0.1)
assert state() == ("normal", "disabled", "暂停", "disabled"), state()

# 停止流程复位：再起一次扫描，直接停止
app.start_scan()
time.sleep(0.2)
app.stop_scan()
for _ in range(100):
    root.update()
    if app.btn_start.cget("state") == "normal":
        break
    time.sleep(0.1)
assert state() == ("normal", "disabled", "暂停", "disabled"), state()

# 暂停中点停止：闸住后点停止，必须能收尾退出
app.start_scan()
time.sleep(0.15)
app.toggle_pause()          # 先暂停
app.stop_scan()             # 暂停中停止
for _ in range(150):
    root.update()
    if app.btn_start.cget("state") == "normal":
        break
    time.sleep(0.1)
assert state() == ("normal", "disabled", "暂停", "disabled"), state()

root.destroy()
import shutil
shutil.rmtree(tmp, ignore_errors=True)
print("GUI_SMOKE_OK")
