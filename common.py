# -*- coding: utf-8 -*-
"""共享基础：应用常量、扫描闸门（停止/暂停）、小工具。

不依赖 numpy / tkinter / OpenCV，任何模块都能安全导入；
APP_DIR 是状态文件（缓存/存档/偏好）与本地 ffmpeg 的统一锚点——
拆分前靠 duplicate_finder.py 的 __file__ 定位，现在各模块同目录，锚点不变。
"""
from __future__ import annotations

import os
import sys
import threading

APP_DIR = os.path.dirname(os.path.abspath(__file__))

APP_TITLE = "视频重复对比工具 v0.4.0"
APP_VERSION = "0.4.0"
CHUNK_SIZE = 4 * 1024 * 1024        # 哈希读取块加大到 4MB：大文件少 4 倍系统调用，磁盘更友好
HEAD_LIMIT = 128 * 1024             # 第一轮只读文件头 128KB 做快速比对
UNITS = ["B", "KB", "MB", "GB", "TB", "PB"]
FUZZY_MIN_STEM = 5                  # 「名字近似」要求词干至少 5 个字符：4 字符及以下的
                                    # 前缀（cum、abc…）太短，命中面太宽会把不同素材
                                    # 串成一组，宁缺毋滥。
# 结果组数超过这个数就改成「展开才加载子行」。一次性往 Treeview 插上万行会把
# 主线程卡住好几秒（界面假死），而大多数时候用户只会点开其中几组。
LAZY_GROUP_LIMIT = 60

DEFAULT_FRAMES = 12          # 整片比对每个视频抽多少帧
DEFAULT_DIST = 10.0          # 平均汉明距离上限（0~64，越小越严格）
DEFAULT_DURATION_TOL = 0.10  # 时长容差，超过就不必比对
DEFAULT_MIN_SECONDS = 3.0    # 跳过太短的片段


class ScanAborted(Exception):
    """用户点了「停止」：用它从深层的哈希 / 解码循环里立刻跳出来"""


class ScanGate:
    """停止 + 暂停的统一闸门，duck-type 兼容 threading.Event。

    现有全部调用点（scan_folder / scan_similar_videos / read_hash /
    probe_video / probe_video_dense / ff_extract_hashes）只用了
    stop.is_set() / set() / clear()，所以把 stop 参数换成 ScanGate
    无需改任何函数签名；暂停只是让 wait_if_paused() 阻塞，不改变
    is_set() 的返回值（暂停 ≠ 停止）。

    暂停期间用 _stop.wait(poll) 轮等：停止一旦置位立刻醒——
    「暂停中点停止」不用等用户点继续就能收工。
    """

    def __init__(self) -> None:
        self._stop = threading.Event()
        self._paused = threading.Event()

    # ---- threading.Event 兼容面 ----
    def is_set(self) -> bool:
        return self._stop.is_set()

    def set(self) -> None:
        self._stop.set()

    def clear(self) -> None:
        self._stop.clear()

    # ---- 暂停面 ----
    def pause(self) -> None:
        self._paused.set()

    def resume(self) -> None:
        self._paused.clear()

    @property
    def paused(self) -> bool:
        return self._paused.is_set()

    def wait_if_paused(self, poll: float = 0.2) -> None:
        while self._paused.is_set():
            if self._stop.wait(poll):
                return


def gate_wait(stop) -> bool:
    """暂停闸门：stop 是 ScanGate 且已暂停时阻塞到恢复。

    返回 True 表示「应中止」——暂停期间收到了停止，或 stop 本就处于停止态
    （对 read_hash / 解码循环就是抛 ScanAborted）。
    stop 是普通 threading.Event（测试/命令行路径）时只回答停止态，不阻塞。
    """
    wait = getattr(stop, "wait_if_paused", None)
    if wait is None:
        return stop is not None and stop.is_set()
    wait()
    return stop.is_set()


def lower_thread_priority() -> bool:
    """把当前线程优先级降一级（Windows），扫描时不跟前台程序抢 CPU。

    用线程级而不是进程级：界面线程保持正常优先级，窗口依旧流畅，
    只有后台扫描/解码线程让路。失败不影响功能。
    """
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        # 必须显式声明：GetCurrentThread 返回的伪句柄在 64 位下是 -2，
        # 若按默认 c_int 传递会被截断，SetThreadPriority 会拿到无效句柄。
        kernel32.GetCurrentThread.restype = ctypes.c_void_p
        kernel32.SetThreadPriority.argtypes = [ctypes.c_void_p, ctypes.c_int]
        kernel32.SetThreadPriority.restype = ctypes.c_int
        handle = kernel32.GetCurrentThread()
        return bool(kernel32.SetThreadPriority(handle, -1))  # THREAD_PRIORITY_BELOW_NORMAL
    except Exception:
        return False


# --------------------------------------------------------------------------
# 工具函数
# --------------------------------------------------------------------------
def human_size(num: int) -> str:
    """把字节数变成易读的大小，例如 12.34 MB"""
    if num < 1024:
        return f"{num} B"
    value = float(num)
    idx = -1
    while value >= 1024 and idx < len(UNITS) - 2:
        value /= 1024.0
        idx += 1
    return f"{value:.2f} {UNITS[idx + 1]}"


def csv_safe(value):
    """CSV 单元格防公式注入：Excel 会把 = + - @ 开头的单元格当公式执行。

    文件名是外部数据（别人给的文件叫什么都有可能），导出报告时统一加个单引号前缀，
    让它老老实实显示成文本。
    """
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@"):
        return "'" + value
    return value
