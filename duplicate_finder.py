# -*- coding: utf-8 -*-
"""
视频重复对比工具 v0.4.0
=====================================
功能（0.2.0 起整合为「两大功能」；实际执行按成本从低到高：功能一 → 内容查重 → 同名分组 → 功能二）：
  1. 通用查重：内容完全相同的重复文件（所有类型，BLAKE2b 逐字节校验）
  2. 功能一 · 名字+大小+时长 三同：先遍历一遍「文件名 + 大小 + 时长」，只读视频容器
     信息、不解码画面，秒级出结果并**先行显示**；组内自动做哈希校验，给出
     「逐字节相同 / 内容不同（不同版本）/ 未校验内容」三档结论
  3. 功能二 · 视频内容对比：抽帧算感知哈希（pHash），一次扫描同时给两类结论：
     ① 相同视频的不同版本（1080p/720p、换码率、改名字）
     ② 超长合集里收录了哪些小视频，定位到第几分几秒（可选项，较慢）

  结果按文件大小排列，标出完整路径与大小，可导出 CSV / TXT 报告，
  双击打开文件、右键打开所在文件夹；删除后结果就地更新，不重新解码。

运行环境：
  - 通用查重：Python 3.8+ 标准库即可
  - 功能一 / 功能二：需要 OpenCV（import cv2），没有则这两项自动禁用
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed

# numpy 是 opencv-python 的传递依赖：装了 cv2 就一定有它，不额外引入依赖。
# 仍做防御性导入——万一环境里没有，指纹比对自动退回纯 Python（结果一致，只是慢）。
# 实测提速（滑动汉明距离比对）：12~61 倍，短 150 帧 / 长 1200 帧场景达 50 倍。
try:
    import numpy as _np
    from numpy.lib.stride_tricks import sliding_window_view as _sliding_window
except Exception:
    _np = None
    _sliding_window = None

if sys.platform == "win32":  # 让窗口在高分屏上不发虚
    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass

import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from tkinter import font as tkfont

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
# 同名组「内容也完全相同」这个标注的体积门槛：超过就不全文重读，只如实标注「未校验内容」。
# （只查同名的模式下，一个装满同名同大小大文件的素材库否则要整套重读一遍。）
NAME_HASH_LIMIT = 50 * 1024 * 1024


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


def read_hash(path: str, limit: int | None = None,
              stop: threading.Event | None = None,
              cache: dict | None = None) -> str:
    """计算文件 BLAKE2b 摘要（比 SHA1 快 2~3 倍，结果同样稳定）。
    limit 不为 None 时只读前面 limit 字节；stop 置位时抛 ScanAborted，
    让几十 GB 的大文件也能中途停下，不必等它读完。

    cache：可选的内容哈希缓存（见 content_cache_key）。仅 limit 为 None
    （全文哈希）时查询与回写——读头 128KB 本就便宜，不值得占缓存位。
    键带大小 + mtime_ns，文件一变自动失效，续扫/重扫不再重算。
    """
    # digest_size=20 与 SHA1 同为 160 位，碰撞概率可忽略，但速度快得多
    key = content_cache_key(path) if (cache is not None and limit is None) else None
    if key is not None:
        hit = cache.get(key)
        if hit:
            return hit
    h = hashlib.blake2b(digest_size=20)
    read = 0
    with open(path, "rb") as fh:
        while True:
            if stop is not None and stop.is_set():
                raise ScanAborted()
            if gate_wait(stop):
                raise ScanAborted()
            if limit is None:
                n = CHUNK_SIZE
            else:
                n = min(CHUNK_SIZE, limit - read)
                if n <= 0:
                    break
            block = fh.read(n)
            if not block:
                break
            h.update(block)
            read += len(block)
    digest = h.hexdigest()
    if key is not None:
        cache[key] = digest
    return digest


def name_key(name: str, ignore_ext: bool) -> str:
    """同名比较用的键；Windows 下文件名不区分大小写"""
    if ignore_ext:
        name = os.path.splitext(name)[0]
    return name.casefold()


def fuzzy_name_clusters(stems: list[str], min_stem: int = FUZZY_MIN_STEM) -> list[list[int]]:
    """「名字近似」聚类：入参是词干（去扩展名 + casefold），返回下标簇。

    规则：**一方词干是另一方词干的前缀**（前缀长度 ≥min_stem）即连成一簇。
    针对的命名习惯：同一素材被别的程序加工后在名字尾部追加字符，
    例如 `cumkey.mp4` 与 `cumkeysfm.mp4`——精确同名会漏掉这种「名字缺了一点」。

    太短的词干（<min_stem，默认 5 个字符）不做前缀：`cum`、`abc` 这类命中面太宽，
    会把不同素材串成一组；长度门槛只卡「当前缀的人」，被匹配的一方想多长都行。
    等长的不同词干不可能互为前缀，跳过。词干完全相等也不在这里合并——
    那是精确同名的活，调用方会先按精确键分组。

    实现按字典序排序：以 s 为前缀的串在排序后紧接在 s 后面连续出现，
    所以每个 s 只需向后扫到第一个不以它开头的为止（桶内通常就几个到几十个名字，
    最坏也远好于两两比对的 O(n²)）。
    """
    order = sorted(range(len(stems)), key=lambda i: stems[i])
    ordered = [stems[i] for i in order]
    parent = list(range(len(stems)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for pos, i in enumerate(order):
        s = stems[i]
        if len(s) < min_stem:
            continue
        j = pos + 1
        # 以 s 开头的词干在排序后紧接在 s 后面连续出现，扫到第一个不开头的为止。
        # 完全等于 s 的也要连进来（同一个词干不同扩展名：cumkey.mp4 / cumkey.avi）。
        while j < len(order) and ordered[j].startswith(s):
            ra, rb = find(i), find(order[j])
            if ra != rb:
                parent[rb] = ra
            j += 1
    clusters: dict[int, list[int]] = defaultdict(list)
    for i in range(len(stems)):
        clusters[find(i)].append(i)
    return [idx for idx in clusters.values() if len(idx) >= 2]


def csv_safe(value):
    """CSV 单元格防公式注入：Excel 会把 = + - @ 开头的单元格当公式执行。

    文件名是外部数据（别人给的文件叫什么都有可能），导出报告时统一加个单引号前缀，
    让它老老实实显示成文本。
    """
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@"):
        return "'" + value
    return value


# cmd.exe 会把这些字符当语法：路径里出现的话，拼进命令行就会被错误解析
_CMD_META = set('&|^<>()"\'!%')


def _win_select_in_explorer(path: str) -> bool:
    """用 SHOpenFolderAndSelectItems 在资源管理器里高亮选中该文件。

    原先走 explorer.exe 命令行：它不认带引号的参数，只能手工拼裸命令行，于是路径里
    一旦出现 & ^ | 这类 cmd 元字符就会被 cmd.exe 拆开解析（Tom & Jerry.mp4 这种名字
    很常见）。这个 API 直接吃路径字符串，根本没有命令行解析这一层。成功返回 True。
    """
    try:
        import ctypes
        from ctypes import wintypes

        shell32 = ctypes.windll.shell32
        shell32.ILCreateFromPathW.argtypes = [wintypes.LPCWSTR]
        shell32.ILCreateFromPathW.restype = ctypes.c_void_p
        pidl = shell32.ILCreateFromPathW(os.path.abspath(path))
        if not pidl:
            return False
        try:
            shell32.SHOpenFolderAndSelectItems.argtypes = [
                ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, wintypes.DWORD]
            shell32.SHOpenFolderAndSelectItems.restype = ctypes.c_int
            return shell32.SHOpenFolderAndSelectItems(pidl, 0, None, 0) == 0
        finally:
            shell32.ILFree.argtypes = [ctypes.c_void_p]
            shell32.ILFree(pidl)
    except Exception:
        return False


def reveal_in_explorer(path: str) -> None:
    """在资源管理器中打开所在文件夹并选中该文件（macOS / Linux 用对应命令）"""
    path = os.path.normpath(path)
    if not os.path.exists(path):
        messagebox.showwarning(APP_TITLE, f"文件已不存在，可能刚被删除或移动：\n{path}")
        return
    try:
        if sys.platform == "win32":
            if _win_select_in_explorer(path):
                return
            # 兜底仍走 explorer.exe：它不认带引号的参数，只能拼裸命令行，
            # 所以路径含 cmd 元字符时不能拼 /select（会被 cmd 拆开），
            # 退一步只打开所在文件夹——至少不会打开到错误的目录。
            if any(c in _CMD_META for c in path):
                subprocess.Popen(["explorer.exe", os.path.dirname(path) or "."])
                return
            cmd = f'explorer.exe /select,"{path}"' if " " in path \
                else f'explorer.exe /select,{path}'
            subprocess.Popen(cmd, creationflags=0)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", path])
        else:
            subprocess.Popen(["xdg-open", os.path.dirname(path) or "."])
    except Exception:
        pass


def open_file(path: str) -> None:
    try:
        if sys.platform == "win32":
            os.startfile(path)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])
    except Exception as exc:
        messagebox.showerror(APP_TITLE, f"无法打开文件：\n{path}\n\n{exc}")


def recycle_delete(path: str) -> int:
    """把文件移入回收站（Windows）。返回 SHFileOperationW 的原始码，**仅供诊断**。

    ⚠️ 不能用返回码判断删除成败——实测文件已成功进回收站，它照样返回非 0：
    带 FOF_NOCONFIRMATION 时返回 2（ERROR_FILE_NOT_FOUND），不带时返回 1223
    （ERROR_CANCELLED）且 fAnyOperationsAborted=1。这是 SHFileOperation 的已知
    怪癖，微软自己也建议新代码改用 IFileOperation。所以调用方一律以
    「文件是否还在」为准，别信这个返回值。

    标志位：FOF_ALLOWUNDO(0x0040) 进回收站、FOF_NOCONFIRMATION(0x0010) 不弹确认、
    FOF_NOERRORUI(0x0400) 出错时不弹系统对话框（交由调用方统一报告）。
    别把 0x0004 当成「不弹错误框」——那是 FOF_SILENT（不显示进度框），
    少了 0x0400 的话删除失败会弹系统错误框，界面上却以为删成功了。
    """
    import ctypes
    from ctypes import wintypes

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("wFunc", wintypes.UINT),
            ("pFrom", wintypes.LPCWSTR),
            ("pTo", wintypes.LPCWSTR),
            ("fFlags", ctypes.c_ushort),
            ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", wintypes.LPCWSTR),
        ]

    op = SHFILEOPSTRUCTW()
    op.wFunc = 3                     # FO_DELETE
    op.pFrom = path + "\0\0"         # pFrom 必须以两个 \0 结尾
    op.fFlags = 0x0040 | 0x0010 | 0x0400
    shell32 = ctypes.windll.shell32
    shell32.SHFileOperationW.argtypes = [ctypes.POINTER(SHFILEOPSTRUCTW)]
    shell32.SHFileOperationW.restype = ctypes.c_int
    return shell32.SHFileOperationW(ctypes.byref(op))


# --------------------------------------------------------------------------
# 相似视频检测：抽帧 + 感知哈希（pHash）
#   逐字节查重抓不到「1080p 与 720p」这类同一内容的不同版本，因为它们每次
#   转码后字节完全不同。这里改用感知哈希：对画面做 DCT 取低频，分辨率、
#   码率、轻微压缩都不影响结果，再按时间顺序比对汉明距离。
# --------------------------------------------------------------------------
VIDEO_EXTS = {
    ".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".m4v", ".ts", ".m2ts", ".mts",
    ".webm", ".mpg", ".mpeg", ".rmvb", ".rm", ".3gp", ".vob", ".f4v", ".asf", ".ogv",
}
DEFAULT_FRAMES = 12          # 整片比对每个视频抽多少帧
DEFAULT_DIST = 10.0          # 平均汉明距离上限（0~64，越小越严格）
DEFAULT_DURATION_TOL = 0.10  # 时长容差，超过就不必比对
DEFAULT_MIN_SECONDS = 3.0    # 跳过太短的片段
CACHE_VERSION = 6            # 抽帧/哈希方式变更时递增，旧缓存自动作废
# 缓存里最多留多少个指纹。密集模式单个视频最多 DENSE_MAX_FRAMES 帧，按指纹数
# （而不是条目数）限量才真正反映 JSON 的体积上限。
# 上限从 200 万降到 50 万：实测单个 16 位十六进制指纹串占 57 字节，200 万指纹光是
# 常驻内存就要约 139 MB、JSON 约 36 MB，而每次扫描结束都会整体重写一遍。
# 50 万 ≈ 35 MB 内存 / 9 MB JSON，但只够缓存 16 个「7 小时 @1 秒 = 2.5 万帧」的
# 合集——被挤掉就要重解 7 小时。所以抬到 100 万 ≈ 17 MB JSON / 65 MB 内存，
# 够缓存约 40 个超长合集，短视频用户不受影响（他们的指纹本来就远不到上限）。
CACHE_MAX_HASHES = 1_000_000
# 内容哈希缓存（blake2b 全文摘要）的条目上限。单个条目约「路径 + 40 位摘要」≈ 150 字节，
# 30 万条 ≈ 45 MB JSON——与指纹缓存同量级，够覆盖大多数素材库；超了丢最旧的一批。
CONTENT_CACHE_MAX = 300_000
HASH_SIZE = 32               # 算 pHash 前先把帧缩到这个边长（32×32 灰度）
# 密集模式单个视频的指纹上限（超长视频自动放大抽帧间隔）。
# 原为 2000：7 小时合集 = 25200 秒 / 2000 = 12.6 秒 1 帧，30 秒的片段只剩 2 帧，
# 短片段在长合集里必然漏检（用户实测报的就是这个）。
# 抬到 30000 的理由：**放大间隔省不下任何解码时间**——ffmpeg 的 fps 滤镜是先整片
# 顺序解码、再按间隔丢帧，抽 1 帧和抽 12 帧的解码量完全一样；多出来的成本只有
# pHash 计算（25200 帧约 1~2 秒，对比 7 小时的解码时间可忽略）和缓存体积。
# 30000 ≈ 8.3 小时 @1 秒，够覆盖 7 小时合集按 1 秒原样取样。
DENSE_MAX_FRAMES = 30000
# v4：密集抽帧改走 ffmpeg 顺序解码管线（哈希与 v3 的 cv2 seek 管线不通用，
#     缓存键也按管线分开，避免混用导致漏检）。
# v5：缓存键把 hash_size / max_frames 也带上，mtime 改用纳秒（同一秒内改写不再复用
#     旧指纹）。键格式一变，旧条目自然失效，不需要用户手工清缓存。
# v6：密集抽帧上限 2000 → 30000（DENSE_MAX_FRAMES）。长合集的抽帧网格整个变了，
#     旧的 ff:/cv: 条目必须作废——虽然 max_frames 已在键里、混用不会算错，但留着
#     只会白占缓存额度。递增版本号让它们一次性自然失效。
# v6 同期：新增「元数据条目」（功能一只读容器信息，条目形状是 {dur,w,h,fps,codec}，
#     没有 hash）。读写都用 meta: 前缀的独立键 + 独立的命中函数，与指纹条目
#     互不污染，所以旧指纹缓存继续有效，CACHE_VERSION 不必递增。
META_VERSION = 1                 # 元数据读取方式变更时递增（与指纹缓存互不影响）

# ffmpeg 解码管线（可选）：存在 ffmpeg.exe 时，抽帧改走「顺序解码+按间隔抽帧」。
# 实测（90s 1080p，每 2 秒抽 1 帧）：cv2 逐帧 seek ≈2.9s 且全程占满 CPU；
# ffmpeg 顺序解码 ≈1.0s、真实 CPU 时间只要 0.47s，再以 IDLE 优先级运行——
# 既快几倍，又不跟前台程序抢 CPU，笔记本风扇也不会狂转。
# 注意：ffmpeg 管线与 cv2 seek 管线抽出的帧位置/缩放不同，pHash 不通用，
# 缓存键必须按管线分开（见 ff_pipeline_tag），否则会漏检。

def find_ffmpeg() -> str | None:
    """定位可用的 ffmpeg.exe：先看工具自身目录（含其下的 ffmpeg 文件夹），
    再找 PATH，再看常见安装位置，最后找已安装的 imageio-ffmpeg。"""
    here = os.path.dirname(os.path.abspath(__file__))
    for cand in ("ffmpeg.exe", os.path.join("ffmpeg", "ffmpeg.exe"),
                 "ffmpeg-win-x86_64-v7.1.exe", "ffmpeg-win64.exe"):
        local = os.path.join(here, cand)
        if os.path.isfile(local):
            return local
    found = shutil.which("ffmpeg")
    if found:
        return found
    # 常见的安装位置：winget/chocolatey/scoop、Gyan FFmpeg、以及 imageio-ffmpeg 的缓存
    for cand in _ffmpeg_dirs_cached():
        if os.path.isfile(cand):
            return cand
    try:
        import imageio_ffmpeg  # type: ignore
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and os.path.isfile(exe):
            return exe
    except Exception:
        pass
    return None


def _ffmpeg_known_dirs() -> list:
    """Windows 上几个最常见的 ffmpeg.exe 落点（都是拼路径，不做目录扫描，够快）。"""
    out = []
    local = os.environ.get("LOCALAPPDATA", "")
    program_files = os.environ.get("PROGRAMFILES", "")
    if local:
        out.append(os.path.join(local, "Microsoft", "WinGet", "Links", "ffmpeg.exe"))
        out.append(os.path.join(local, "imageio_ffmpeg", "binaries"))
    if program_files:
        out.append(os.path.join(program_files, "ffmpeg", "bin", "ffmpeg.exe"))
    home = os.path.expanduser("~")
    for d in (".", r"ffmpeg-master-latest-win64-gpl\bin", r"scoop\shims",
              r"AppData\Roaming\Python"):
        out.append(os.path.join(home, d))
    result = []
    for p in out:
        if os.path.isdir(p):
            try:
                for name in os.listdir(p):
                    if name.lower().startswith("ffmpeg") and name.lower().endswith(".exe"):
                        result.append(os.path.join(p, name))
            except OSError:
                pass
        elif os.path.isfile(p):
            result.append(p)
    return result


# 常见安装位置只在真正要找 ffmpeg 时才探测一次（导入期不做目录扫描，也不 listdir 用户主目录）
_FFMPEG_KNOWN_DIRS: list | None = None


def _ffmpeg_dirs_cached() -> list:
    global _FFMPEG_KNOWN_DIRS
    if _FFMPEG_KNOWN_DIRS is None:
        _FFMPEG_KNOWN_DIRS = _ffmpeg_known_dirs()
    return _FFMPEG_KNOWN_DIRS


def _creationflags_idle() -> int:
    """Windows：ffmpeg 子进程的启动标志 = IDLE 优先级 + 不分配控制台窗口。

    IDLE_PRIORITY_CLASS：只在 CPU 空闲时干活，前台程序（游戏/浏览器/Office）
    永远优先，扫描不再拖慢整机。
    CREATE_NO_WINDOW：工具用 pythonw.exe 静默启动，自身没有控制台——不显式
    隐藏的话，每个 ffmpeg 子进程都会新开一个黑色控制台窗口（3 个解码线程
    = 3 个「弹窗」，扫描结束才消失）。"""
    if sys.platform == "win32":
        return subprocess.IDLE_PRIORITY_CLASS | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return 0


def ff_extract_hashes(exe: str, path: str, interval: float, hash_size: int,
                      hw: str | None, stop=None, max_frames: int = DENSE_MAX_FRAMES):
    """ffmpeg 顺序解码 + 按固定间隔抽帧 + 缩到 hash_size 灰度，逐帧算 pHash。

    返回 (hashes, stamps)；hashes 是 16 位十六进制字符串列表，stamps 是每帧秒数。
    - 只回传 hash_size×hash_size 的小帧（45 帧才 46KB），管道搬运开销可忽略；
    - `-threads` 按整机核数缩放（32 核机器 → 8）：实测顺序解码同样吃得满多核，
      本机 1080p60 3 分钟片段 2 线程 21.2s → 8 线程 10.0s（2.1x），3 路并发 × 8
      线程也只占 24/32 核；IDLE 优先级保证整进程始终让路给前台程序；
    - hw 非 None 时加 `-hwaccel` 走显卡解码（解码搬到 GPU，CPU 时间几乎为零；
      实测同一管线内 GPU 与 CPU 解出的帧 pHash 差异 ≤1 bit——GPU 缩放器的取整
      和软解不同，但阈值是 10/64，这个量级不影响分组，缓存可共用）；
    - 解码失败/0 帧时返回空列表，由调用方决定回退到 cv2。
    """
    import numpy as np  # cv2 的依赖，必随 opencv-python 存在
    cv2 = load_cv2()
    hasher = cv2.img_hash.PHash_create()
    # 解码线程数按整机核数缩放：顺序解码同样吃得满多核——实测本机 1080p60
    # 3 分钟片段 2 线程 21.2s → 8 线程 10.0s（2.1x），3 路并发 × 8 线程也只占
    # 24/32 核。按 核数//3（收录模式最多 3 路并发）缩放，给小机器留余地不超订；
    # 进程仍是 IDLE 优先级，不抢前台。显卡解码时 CPU 只做缩放/格式转换，
    # 线程同样放宽（实测 HEVC cuda+threads8 比 threads2 快 20%）。
    threads = max(2, min(8, (os.cpu_count() or 4) // 3))
    cmd = [exe, "-hide_banner", "-loglevel", "error", "-nostdin", "-an",
           "-threads", str(threads)]
    if hw:
        cmd += ["-hwaccel", hw]
    cmd += ["-i", path,
            "-vf", f"fps=1/{interval:.6g},scale={hash_size}:{hash_size}:flags=bilinear,format=gray",
            "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1"]
    hashes: list[str] = []
    stamps: list[float] = []
    frame_bytes = hash_size * hash_size
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                         creationflags=_creationflags_idle())
    assert p.stdout is not None
    try:
        buf = bytearray()
        idx = 0
        while len(hashes) < max_frames:
            if stop is not None and stop.is_set():
                raise ScanAborted()
            if gate_wait(stop):
                raise ScanAborted()
            chunk = p.stdout.read(frame_bytes)     # 流式：解码一帧就能读到一帧
            if not chunk:
                break
            buf += chunk
            while len(buf) >= frame_bytes:
                frame = np.frombuffer(bytes(buf[:frame_bytes]), dtype=np.uint8)
                del buf[:frame_bytes]
                frame = frame.reshape(hash_size, hash_size)
                hashes.append(f"{int.from_bytes(hasher.compute(frame).tobytes(), 'big'):016x}")
                stamps.append(round(idx * interval, 3))
                idx += 1
    finally:
        if p.poll() is None:
            p.kill()          # 停止/出错：立刻掐掉解码进程
        p.wait(timeout=5)
        p.stdout.close()
    return hashes, stamps


CV2_THREADS = 2   # OpenCV 内部并行上限（见 load_cv2 里的实测说明）


def load_cv2():
    """导入 OpenCV；没有则返回 None（其余功能不受影响）"""
    try:
        import cv2  # type: ignore
        # 限制 OpenCV 内部线程数：它默认按 CPU 核数开满（本机实测 32 线程），
        # 再叠加 2~4 路并发抽帧，是走 cv2 路径时唯一还能明显吃掉多核的地方。
        # 实测 1080p 30s 逐帧 seek（每 2 秒 1 帧）：32 线程 1178ms → 限 2 线程 958ms——
        # 反而更快，因为 seek+read 是串行操作，多线程只带来调度开销。
        # 所以这一项既降整机占用，又不掉速。
        try:
            cv2.setNumThreads(CV2_THREADS)
        except Exception:
            pass
        return cv2
    except Exception:
        return None


def popcount(value: int) -> int:
    try:
        return value.bit_count()            # Python 3.10+
    except AttributeError:
        return bin(value).count("1")


def mmss(seconds: float) -> str:
    if seconds is None or seconds < 0:
        return "--:--"
    total = int(round(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def video_cache_path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "similar_video_cache.json")


def video_cache_key(path: str, pipeline: str = ""):
    """缓存键：路径 + 大小 + 修改时间（+ 管线），文件一变缓存自动失效。

    pipeline：抽帧管线标签（见 cache_tag）。cv2 seek 与 ffmpeg 顺序解码取到的帧位置/
    缩放不同，算出的 pHash 不通用，混用会漏检，所以按键分开存。
    修改时间用**纳秒**：秒级精度下，同一秒内改写文件（脚本重编码、FAT/网络盘 2 秒
    粒度）会命中旧指纹 —— 错而不报错，比慢危险得多。
    Windows 文件名不允许出现“|”，所以用“|”作分隔符是安全的（键最多 4 段）。"""
    try:
        st = os.stat(path)
    except OSError:
        return None
    base = f"{path}|{st.st_size}|{st.st_mtime_ns}"
    return f"{base}|{pipeline}" if pipeline else base


def cache_tag(kind: str, param, hash_size: int, max_frames: int) -> str:
    """缓存键里的「管线标签」，形如 cv:2:h32:f2000。

    kind：uni（整片抽帧）/ ff（ffmpeg 顺序解码）/ cv（OpenCV 逐帧 seek）——
    三条路取到的帧位置与缩放都不同，pHash 互不通用，必须分开存。
    末尾带上 hash_size 与 max_frames：这两个参数一旦变化，旧指纹同样不再通用，
    混用会算出错误的相似度。它们现在是常量，但键里带上就不怕以后改成可配置。
    """
    return f"{kind}:{param:g}:h{hash_size}:f{max_frames}"


def load_video_cache(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _cache_mtime(key: str) -> float:
    """从缓存键里取出文件修改时间（纳秒）。键格式 path|size|mtime_ns[|pipeline]，
    末尾那段可能是管线标签，所以要按段数判断取哪个。"""
    parts = key.rsplit("|", 3)
    try:
        return float(parts[-2] if len(parts) > 3 else parts[-1])
    except (ValueError, IndexError):
        return 0.0


def save_video_cache(path: str, cache: dict) -> None:
    try:
        # 键格式 path|size|mtime_ns[|pipeline]：从右往左剥掉固定字段就是路径
        alive = {k: v for k, v in cache.items() if os.path.exists(k.rsplit("|", 3)[0])}
        # 只剔除「文件已不存在」还不够：文件被移动或改名后，旧键在缓存里找不到
        # 对应文件却也不会被这条规则清掉，缓存只增不减。所以再按指纹总量设上限，
        # 超了就丢最旧的一批（密集模式单个视频可达 DENSE_MAX_FRAMES 个指纹，很占地方）。
        total = sum(len(v.get("hash", [])) for v in alive.values())
        if total > CACHE_MAX_HASHES:
            ordered = sorted(alive.items(), key=lambda kv: _cache_mtime(kv[0]), reverse=True)
            kept, acc = {}, 0
            for k, v in ordered:
                n = len(v.get("hash", []))
                if acc + n > CACHE_MAX_HASHES:
                    break
                kept[k] = v
                acc += n
            alive = kept
        # 先写临时文件再原子替换：直接覆盖写的话，中途被杀（关窗口/断电）会留下半个
        # JSON，下次读出来是空缓存（只丢性能，但白扫一遍）。
        tmp = f"{path}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(alive, fh, ensure_ascii=False)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
    except Exception:
        pass


def content_cache_path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "content_hash_cache.json")


def content_cache_key(path: str) -> str | None:
    """内容哈希缓存键：路径 + 大小 + mtime_ns。与指纹缓存同款失效理由——
    文件一变（改内容/改名/移动）键就变，旧摘要永远不会被误用。

    只缓存**全文**哈希：读头 128KB 本就便宜（HEAD_LIMIT），不值得占位置；
    键里不带管线/参数标签，因为 BLAKE2b-160 与怎么读无关，只与文件内容有关。
    """
    try:
        st = os.stat(path)
    except OSError:
        return None
    return f"{path}|{st.st_size}|{st.st_mtime_ns}"


def load_content_cache(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_content_cache(path: str, cache: dict) -> None:
    """与 save_video_cache 同款三道保护：剔除已删除文件、按条目数设上限丢最旧、
    临时文件原子替换（中途被杀不会留下半个 JSON）。"""
    try:
        # 逐键剔除：文件没了的、键畸形的（如上游 stat 失败产出 None）单独丢。
        # 早先是一行推导式包在整段 try 里——一个毒键会让整个保存中止，
        # 盘上留着上一版的旧缓存，表现为「剔除没生效」。
        alive = {}
        for k, v in cache.items():
            # 键形态 path|size|mtime_ns：从右侧切两段取路径（Windows 文件名
            # 不允许 "|"，与 save_video_cache 的 rsplit 同思路）
            parts = k.rsplit("|", 2) if isinstance(k, str) else []
            if len(parts) == 3 and os.path.exists(parts[0]):
                alive[k] = v
        if len(alive) > CONTENT_CACHE_MAX:
            ordered = sorted(alive.items(), key=lambda kv: _cache_mtime(kv[0]),
                             reverse=True)
            alive = dict(ordered[:CONTENT_CACHE_MAX])
        tmp = f"{path}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(alive, fh, ensure_ascii=False)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
    except Exception:
        pass


# --------------------------------------------------------------------------
# 缓存清单（「缓存清单」按钮）：把两个缓存文件读成可展示的结构
#
# 存在的理由：缓存「好像在不在、能用多少」只能打开 JSON 翻，而键里带
# 路径|大小|mtime|管线标签 四段，人肉看不出名堂。这里按标签分组计数、
# 逐条判定下次扫描还能不能命中——排查「缓存是不是丢了」的标准入口：
# 上次勾了合集收录存下的是 ff:/cv: 键，这次没勾就走 uni:，两边永远
# 互不命中，观感就是缓存没了，其实两边都躺在那儿。
# --------------------------------------------------------------------------
# 条目的五档「用不了」原因 + 两档异常（键畸形 / 数据不完整）：
#   有效        文件没动、版本对、形状对——下次扫描真的能命中
#   文件已变动  键里的大小/mtime 与磁盘不一致（改过、移动过、被重编码）
#   文件已删除  文件没了，条目是死重
#   版本过旧    条目还是旧算法版本的（v / mv 对不上），扫了也不会命中
#   数据不完整  指纹条目没有 hash 列表 / 元数据条目没有 dur
#   键畸形      键拆不出 路径|大小|mtime[|标签]（手改过或上游 bug），永不会命中
CACHE_STATUS_DEAD = "文件已删除"
CACHE_STATUS_CHANGED = "文件已变动"
CACHE_STATUS_STALE = "版本过旧"
CACHE_STATUS_PARTIAL = "数据不完整"
CACHE_STATUS_BADKEY = "键畸形"
CACHE_STATUS_OK = "有效"

_CACHE_KIND_LABELS = {
    "meta": "容器元数据",
    "uni": "整片指纹",
    "ff": "合集指纹·顺序解码",
    "cv": "合集指纹·逐帧定位",
}


def _cache_kind_label(tag: str) -> str:
    """管线标签 → 人话。标签形如 uni:12:h32:f0，冒号前那段才是种类。"""
    kind = tag.split(":", 1)[0] if tag else ""
    return _CACHE_KIND_LABELS.get(kind, "其他")


def _split_cache_key(key, tagged: bool):
    """缓存键 → (路径, 大小, mtime_ns, 标签或 None)；拆不动返回 None。

    tagged：视频缓存键是 路径|大小|mtime_ns|标签（4 段），内容缓存是
    路径|大小|mtime_ns（3 段）。Windows 文件名不允许出现 "|"，所以按段数
    拆分是安全的（与 save_video_cache 的 rsplit 同思路）。
    """
    if not isinstance(key, str):
        return None
    parts = key.rsplit("|", 3) if tagged else key.rsplit("|", 2)
    if len(parts) != (4 if tagged else 3):
        return None
    try:
        return parts[0], int(parts[1]), int(parts[2]), (parts[3] if tagged else None)
    except ValueError:
        return None


def _file_state(path: str, size: int, mtime_ns: int) -> str | None:
    """None = 文件与键里记录的一致；否则是用不了的原因（删除/变动）。"""
    try:
        st = os.stat(path)
    except OSError:
        return CACHE_STATUS_DEAD
    if st.st_size != size or st.st_mtime_ns != mtime_ns:
        return CACHE_STATUS_CHANGED
    return None


def _video_entry_verdict(tag: str, entry: dict) -> str | None:
    """None = 下次扫描能命中；否则是用不了的原因。

    与 _cache_hit / _meta_hit 严格同口径：指纹条目（uni/ff/cv）要有
    hash 且 v == CACHE_VERSION；元数据条目（meta）要有 dur、没有 hash
    且 mv == META_VERSION。两者形状不同，混放会互相误判，所以按标签
    前缀分流，不按条目内容猜。
    """
    if not isinstance(entry, dict):
        return CACHE_STATUS_PARTIAL
    if tag.split(":", 1)[0] == "meta":
        if entry.get("dur") and not entry.get("hash"):
            return None if entry.get("mv") == META_VERSION else CACHE_STATUS_STALE
        return CACHE_STATUS_PARTIAL
    if entry.get("hash"):
        return None if entry.get("v") == CACHE_VERSION else CACHE_STATUS_STALE
    return CACHE_STATUS_PARTIAL


def _video_inventory(path: str) -> dict:
    """similar_video_cache.json 的清单。文件不存在时返回 exists=False 的空账。"""
    info = {"path": path, "exists": os.path.exists(path), "size": 0, "entries": 0,
            "hashes": 0, "tags": {}, "usable": 0, "counts": {}, "rows": []}
    if not info["exists"]:
        return info
    try:
        info["size"] = os.path.getsize(path)
    except OSError:
        pass
    cache = load_video_cache(path)
    info["entries"] = len(cache)
    for key, entry in cache.items():
        parts = _split_cache_key(key, tagged=True)
        if parts is None:
            # 键拆不动：永不会命中，但它照样占着缓存文件里的地方，指纹数要如实计
            status = CACHE_STATUS_BADKEY
            fpath, size, mtime_ns, tag = (key if isinstance(key, str) else ""), 0, 0, ""
            n_hash = len(entry.get("hash") or []) if isinstance(entry, dict) else 0
        else:
            fpath, size, mtime_ns, tag = parts
            n_hash = len(entry.get("hash") or []) if isinstance(entry, dict) else 0
            status = _file_state(fpath, size, mtime_ns)
            if status is None:
                status = _video_entry_verdict(tag, entry)
        if status is None:
            status = CACHE_STATUS_OK
            info["usable"] += 1
        info["counts"][status] = info["counts"].get(status, 0) + 1
        info["tags"][tag] = info["tags"].get(tag, 0) + 1
        info["hashes"] += n_hash
        info["rows"].append((_cache_kind_label(tag), fpath, tag, n_hash,
                             size, mtime_ns, status))
    return info


def _content_inventory(path: str) -> dict:
    """content_hash_cache.json 的清单（键 3 段、值是摘要字符串，没有标签）。"""
    info = {"path": path, "exists": os.path.exists(path), "size": 0, "entries": 0,
            "hashes": None, "tags": {}, "usable": 0, "counts": {}, "rows": []}
    if not info["exists"]:
        return info
    try:
        info["size"] = os.path.getsize(path)
    except OSError:
        pass
    cache = load_content_cache(path)
    info["entries"] = len(cache)
    for key, digest in cache.items():
        parts = _split_cache_key(key, tagged=False)
        if parts is None:
            status = CACHE_STATUS_BADKEY
            fpath, size, mtime_ns = (key if isinstance(key, str) else ""), 0, 0
        else:
            fpath, size, mtime_ns, _tag = parts
            status = _file_state(fpath, size, mtime_ns)
            if status is None and not (isinstance(digest, str) and digest):
                status = CACHE_STATUS_PARTIAL
        if status is None:
            status = CACHE_STATUS_OK
            info["usable"] += 1
        info["counts"][status] = info["counts"].get(status, 0) + 1
        info["rows"].append(("内容哈希", fpath, "", 1, size, mtime_ns, status))
    return info


def _fmt_cache_mtime(mtime_ns: int) -> str:
    """缓存键里的 mtime_ns → 本地时间字符串；0（键畸形补位）显示成破折号。"""
    if not mtime_ns:
        return "—"
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime_ns / 1e9))
    except (OSError, OverflowError, ValueError):
        return "—"


def cache_inventory(video_path: str | None = None,
                    content_path: str | None = None) -> dict:
    """读取两个缓存文件，汇总成「缓存清单」弹窗用的清单（纯函数，便于测试）。

    返回 {"video": info, "content": info}，info 的字段见 _video_inventory。
    rows 每行 (类型, 文件, 管线标签, 指纹数, 文件大小, mtime_ns, 状态)，
    状态取值见本文件顶部的六档常量。
    """
    return {"video": _video_inventory(video_path or video_cache_path()),
            "content": _content_inventory(content_path or content_cache_path())}


# --------------------------------------------------------------------------
# 扫描检查点（断点续扫）：阶段边界写一份小存档，下次启动可跳过已完成阶段
#
# 与两个缓存的分工：指纹/哈希缓存回答「这个文件的指纹/摘要有了吗」，
# 检查点回答「哪些阶段的分组已经算完了」。分组本身都是小对象（只含命中的组），
# 真正占地方的指纹与哈希不进来——恢复时遍历照跑、阶段计算跳过、I/O 全吃缓存。
# --------------------------------------------------------------------------
CHECKPOINT_VERSION = 1            # 存档结构变更时递增，旧结构整体作废重算
CHECKPOINT_FILE = "scan_checkpoint.json"
CKPT_PHASES = ("meta", "content", "name", "similar")


def checkpoint_path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), CHECKPOINT_FILE)


def manifest_of(files) -> dict:
    """文件清单摘要：{count, total_size, digest}。

    恢复时与当前遍历结果比对：不一致（暂停期间文件有增删/改动）就丢弃全部分组
    重算——宁可重算几分钟，也不拿「文件都变了你还在算」吓人。排序后再哈希，
    不依赖 scandir 的枚举顺序（同一目录树两次遍历的顺序理论上不保证一致）。
    """
    h = hashlib.blake2b(digest_size=20)
    total = 0
    lines = []
    for path, size, _name in files:
        total += size
        lines.append(f"{path}|{size}\n")
    lines.sort()
    for line in lines:
        h.update(line.encode("utf-8", "replace"))
    return {"count": len(files), "total_size": total, "digest": h.hexdigest()}


def save_checkpoint(payload: dict) -> None:
    """原子写（临时文件 + replace），与两个缓存同款防半截 JSON。"""
    data = dict(payload)
    data["version"] = CHECKPOINT_VERSION
    data["saved_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    path = checkpoint_path()
    tmp = f"{path}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        pass
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def load_checkpoint() -> dict | None:
    """读存档；版本不符/文件损坏一律返回 None（当作没有，重新全扫）。"""
    try:
        with open(checkpoint_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return None
    if not isinstance(data, dict) or data.get("version") != CHECKPOINT_VERSION:
        return None
    if not isinstance(data.get("phases_done"), list):
        return None
    return data


def clear_checkpoint() -> None:
    try:
        os.remove(checkpoint_path())
    except OSError:
        pass


def groups_from_checkpoint(carry: dict, result: "ScanResult") -> None:
    """把存档分组装载进 ScanResult（JSON round-trip 后的形状修回内部形状：
    元组键的 contains、元组成员的组、inode 元组）。"""
    result.meta_groups = carry.get("meta_groups") or []
    result.content_groups = [[tuple(f) for f in g]
                             for g in carry.get("content_groups") or []]
    result.name_groups = [[tuple(f) for f in g]
                          for g in carry.get("name_groups") or []]
    groups = []
    for g in carry.get("video_groups") or []:
        g = dict(g)
        contains_list = g.pop("contains_list", []) or []
        g["contains"] = {(c[0], c[1]): c[2] for c in contains_list}
        groups.append(g)
    result.video_groups = groups
    result.inode_map = {p: tuple(v) for p, v in (carry.get("inode_map") or {}).items()}
    result.video_stats = carry.get("video_stats") or {}


def groups_to_checkpoint(res: "ScanResult") -> dict:
    """分组 → 可 JSON 序列化的形状（groups_from_checkpoint 的逆操作）。

    contains 的键是 (短路径, 长路径) 元组，JSON 对象键只收字符串——必须先转成
    contains_list[[短, 长, 详情], ...]，并把元组键的原件从组里剔掉，否则
    json.dump 直接 TypeError。
    """
    video_groups = []
    for g in res.video_groups:
        g2 = {k: v for k, v in g.items() if k != "contains"}
        g2["contains_list"] = [[ps, pl, hit]
                               for (ps, pl), hit in (g.get("contains") or {}).items()]
        video_groups.append(g2)
    return {
        "meta_groups": res.meta_groups,
        "content_groups": [[list(f) for f in g] for g in res.content_groups],
        "name_groups": [[list(f) for f in g] for g in res.name_groups],
        "video_groups": video_groups,
        "inode_map": {p: list(v) for p, v in res.inode_map.items()},
        "video_stats": res.video_stats,
    }


# --------------------------------------------------------------------------
# 上次扫描结果（结果持久化）：让「读取缓存」无需重扫就能摊回上一次分组
#
# 与两个缓存的分工：指纹/哈希缓存回答「这个文件的指纹/哈希下次还能不能用」，
# 这份存档回答「上次到底扫出了哪些组」。分组对象很小，抽帧指纹不进这里。
#
# 最重要的一条约束：**个别文件被删不能拖垮整份结果**。
#   · JSON 不会因为文件消失而变；装载时不要求路径存在；
#   · 逐组容错：某一段/某一组形状坏了只跳过那一组，其他照常显示；
#   · 显示前才把「已不存在」的成员剔除（复用 prune_result，组不足 2 个自然消失），
#     并如实报告跳过了几个——绝不因为一个路径 404 就整份读不出来。
# --------------------------------------------------------------------------
LAST_RESULT_VERSION = 1
LAST_RESULT_FILE = "last_scan_result.json"


def last_result_path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), LAST_RESULT_FILE)


def save_last_result(res: "ScanResult", path: str | None = None,
                     saved_at: str | None = None) -> bool:
    """把结果分组写成 last_scan_result.json（临时文件 + 原子替换）。

    只存分组与展示需要的附属信息（meta_map/hash_map/inode_map/参数摘要），
    不存整份文件清单，也不存视频指纹——大文件都在另外两个缓存里。
    写失败只返回 False，不影响扫描本身。
    """
    if res is None:
        return False
    data = {
        "version": LAST_RESULT_VERSION,
        "saved_at": saved_at or time.strftime("%Y-%m-%d %H:%M:%S"),
        "root": getattr(res, "root", ""),
        "options": dict(getattr(res, "options", {}) or {}),
        "phase": res.phase,
        "scanned": res.scanned,
        "seconds": res.seconds,
        "stopped": bool(res.stopped),
        "video_note": res.video_note,
        "errors": list(res.errors),
        "meta_map": res.meta_map,
        "hash_map": res.hash_map,
        "groups": groups_to_checkpoint(res),
    }
    path = path or last_result_path()
    tmp = f"{path}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        os.replace(tmp, path)
        return True
    except Exception:
        return False
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def load_last_result(path: str | None = None) -> dict | None:
    """读上次结果存档；不存在 / 损坏 / 版本不符一律返回 None（当作没有）。"""
    try:
        with open(path or last_result_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return None
    if not isinstance(data, dict) or data.get("version") != LAST_RESULT_VERSION:
        return None
    return data


def _as_path_list(value) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return [p for p in value if isinstance(p, str) and p]


def _as_file_group(value) -> list[tuple[str, int, str]]:
    """一个内容重复/同名组 → [(路径, 字节, 文件名)]；坏成员逐条跳过。"""
    out: list[tuple[str, int, str]] = []
    if not isinstance(value, (list, tuple)):
        return out
    for f in value:
        if not isinstance(f, (list, tuple)) or len(f) < 3:
            continue
        path, size, name = f[0], f[1], f[2]
        if not isinstance(path, str) or not path:
            continue
        try:
            size = int(size)
        except (TypeError, ValueError):
            continue
        out.append((path, size,
                    str(name) if name is not None else os.path.basename(path)))
    return out


_META_VERDICTS = ("identical", "different", "unchecked")


def _as_meta_group(value) -> dict | None:
    """三同组 → 内部形状；关键字段缺失就返回 None（只丢这一组）。"""
    if not isinstance(value, dict):
        return None
    paths = _as_path_list(value.get("paths"))
    if len(paths) < 2:
        return None
    try:
        size, dur = int(value["size"]), float(value["dur"])
    except (KeyError, TypeError, ValueError):
        return None
    group = {
        "name": str(value.get("name") or os.path.basename(paths[0])),
        "size": size,
        "dur": dur,
        "paths": paths,
        "verified": (value.get("verified")
                     if value.get("verified") in _META_VERDICTS else "unchecked"),
    }
    if value.get("approx"):
        group["approx"] = str(value["approx"])
    return group


def _as_video_row(value) -> dict | None:
    if not isinstance(value, dict):
        return None
    path = value.get("path")
    if not isinstance(path, str) or not path:
        return None
    try:
        size = int(value.get("size") or 0)
        dur = float(value.get("dur") or 0.0)
        w = int(value.get("w") or 0)
        h = int(value.get("h") or 0)
    except (TypeError, ValueError):
        return None
    row = dict(value)
    sim = value.get("sim")
    try:
        row["sim"] = float(sim) if sim is not None else None
    except (TypeError, ValueError):
        row["sim"] = None
    row.update(path=path,
               name=str(value.get("name") or os.path.basename(path)),
               size=size, dur=dur, w=w, h=h)
    return row


def _as_video_group(value) -> dict | None:
    """功能二组 → 内部形状（contains 元组键、edges 元组），坏行跳过。"""
    if not isinstance(value, dict):
        return None
    items = [r for r in (_as_video_row(x) for x in (value.get("items") or [])) if r]
    if len(items) < 2:
        return None
    contains: dict = {}
    raw_contains = value.get("contains_list")
    if isinstance(raw_contains, (list, tuple)):
        for c in raw_contains:
            if not isinstance(c, (list, tuple)) or len(c) < 3:
                continue
            short, long_, hit = c[0], c[1], c[2]
            if not isinstance(short, str) or not isinstance(long_, str) \
                    or not isinstance(hit, dict):
                continue
            detail = dict(hit)
            try:
                detail["start"] = float(detail.get("start") or 0.0)
            except (TypeError, ValueError):
                detail["start"] = 0.0
            contains[(short, long_)] = detail
    edges: list[tuple[str, str, float]] = []
    for e in value.get("edges") or []:
        if not isinstance(e, (list, tuple)) or len(e) < 3:
            continue
        a, b, sim = e[0], e[1], e[2]
        if not isinstance(a, str) or not isinstance(b, str):
            continue
        try:
            sim = float(sim)
        except (TypeError, ValueError):
            continue
        edges.append((a, b, sim))
    try:
        dur = float(value.get("dur") or max(r["dur"] for r in items))
    except (TypeError, ValueError):
        dur = max(r["dur"] for r in items)
    avg = value.get("avg_sim")
    try:
        avg = float(avg) if avg is not None else None
    except (TypeError, ValueError):
        avg = None
    kind = value.get("kind")
    if kind not in ("same", "contains"):
        kind = "contains" if contains else "same"
    group = dict(value)
    group.pop("contains_list", None)
    group.update(items=items, contains=contains, edges=edges,
                 dur=dur, avg_sim=avg, kind=kind)
    return group


def _as_inode_map(value) -> dict:
    out: dict = {}
    if isinstance(value, dict):
        for path, pair in value.items():
            if not isinstance(path, str) or not isinstance(pair, (list, tuple)) \
                    or len(pair) < 2:
                continue
            try:
                out[path] = (int(pair[0]), int(pair[1]))
            except (TypeError, ValueError):
                continue
    return out


def last_result_to_scan(data: dict | None) -> "ScanResult | None":
    """存档 → ScanResult。逐段容错：一段坏了只空着，不拖垮其他段。"""
    if not isinstance(data, dict) or data.get("version") != LAST_RESULT_VERSION:
        return None
    res = ScanResult()
    res.root = str(data.get("root") or "")
    options = data.get("options")
    res.options = {str(k): bool(v) for k, v in options.items()
                   if isinstance(k, str) and isinstance(v, bool)} \
        if isinstance(options, dict) else {}
    res.phase = str(data.get("phase") or "上次扫描结果")
    try:
        res.scanned = max(0, int(data.get("scanned") or 0))
    except (TypeError, ValueError):
        res.scanned = 0
    try:
        res.seconds = max(0.0, float(data.get("seconds") or 0.0))
    except (TypeError, ValueError):
        res.seconds = 0.0
    res.stopped = bool(data.get("stopped"))
    res.video_note = str(data.get("video_note") or "")
    if isinstance(data.get("errors"), list):
        res.errors = [str(e) for e in data["errors"]]
    if isinstance(data.get("hash_map"), dict):
        res.hash_map = {p: h for p, h in data["hash_map"].items()
                        if isinstance(p, str) and isinstance(h, str) and h}
    if isinstance(data.get("meta_map"), dict):
        for path, meta in data["meta_map"].items():
            if isinstance(path, str) and isinstance(meta, dict):
                res.meta_map[path] = {k: meta.get(k)
                                      for k in ("dur", "w", "h", "fps", "codec")}

    groups = data.get("groups")
    groups = groups if isinstance(groups, dict) else {}
    res.meta_groups = [g for g in (_as_meta_group(x)
                                   for x in (groups.get("meta_groups") or [])) if g]
    res.content_groups = [g for g in (_as_file_group(x)
                                      for x in (groups.get("content_groups") or []))
                          if len(g) >= 2]
    res.name_groups = [g for g in (_as_file_group(x)
                                   for x in (groups.get("name_groups") or []))
                       if len(g) >= 2]
    res.video_groups = [g for g in (_as_video_group(x)
                                    for x in (groups.get("video_groups") or [])) if g]
    res.inode_map = _as_inode_map(groups.get("inode_map"))
    stats = groups.get("video_stats")
    res.video_stats = stats if isinstance(stats, dict) else {}
    return res


def result_member_paths(res: "ScanResult") -> set:
    """结果里所有会被画出来的成员路径（只查这些，不碰整份文件清单）。"""
    paths: set = set()
    for g in res.meta_groups:
        paths.update(_as_path_list(g.get("paths")))
    for group in res.content_groups:
        paths.update(p for p, _s, _n in group)
    for group in res.name_groups:
        paths.update(p for p, _s, _n in group)
    for group in res.video_groups:
        for row in group.get("items") or []:
            path = row.get("path") if isinstance(row, dict) else None
            if isinstance(path, str) and path:
                paths.add(path)
    return paths


def _path_gone(path: str) -> bool:
    """只有「确定不存在」才算删除：权限/网络盘临时错误不剔成员，免得误伤。"""
    try:
        os.stat(path)
        return False
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False


def prune_missing_files(res: "ScanResult", gone=_path_gone) -> list[str]:
    """剔除已不存在的成员，返回被剔除的路径。

    单个文件被删只影响它自己：prune_result 会按剩余成员重算各组
    （组不足 2 个自然消失），res.scanned 保留上次扫描的总数。
    prune_result 自身若因形状异常失败，宁可原样显示也不让整份结果读不出来。
    """
    if res is None:
        return []
    try:
        members = result_member_paths(res)
    except Exception:
        return []            # 结果形状异常时宁可不剔，也不能让「读取」整段失败
    missing = []
    for path in members:
        try:
            if gone(path):
                missing.append(path)
        except Exception:
            continue
    if not missing:
        return []
    total = res.scanned
    try:
        prune_result(res, set(missing))
    except Exception:
        return []
    res.scanned = total
    return missing


def _cache_hit(cache: dict | None, key):
    """缓存命中检查：键存在、有哈希、且是当前算法版本才复用。"""
    if cache is None or not key or key not in cache:
        return None
    entry = cache[key]
    if entry.get("hash") and entry.get("v") == CACHE_VERSION:
        return entry
    return None


def _meta_hit(cache: dict | None, key):
    """元数据缓存命中：只有容器信息（dur/w/h/fps/codec）、没有指纹的条目。

    与 _cache_hit 分开是因为二者条目形状不同：指纹条目必须有 hash 列表，
    元数据条目没有——混用会互相误判成脏数据。版本号也用独立的 META_VERSION：
    元数据读取方式变了不该让几十 MB 的指纹缓存一起作废。"""
    if cache is None or not key or key not in cache:
        return None
    entry = cache[key]
    if (entry.get("dur") and not entry.get("hash")
            and entry.get("mv") == META_VERSION):
        return entry
    return None


def probe_video(cv2, path: str, frame_count: int, cache: dict | None = None,
                hash_size: int = HASH_SIZE, stop: threading.Event | None = None,
                hits: set | None = None):
    """整片模式抽帧并算 pHash，返回 {"dur","w","h","fps","hash":[16 位十六进制, ...]}；失败返回 None

    hash_size：pHash 内部计算前先把帧缩到这个尺寸（默认 32）。这是纯 CPU 的降采样，
    占用极小，但能让 OpenCV 解码器用更轻的 scaler，降低解码时的 CPU 占用。
    stop：置位时抛 ScanAborted，让「停止」在解码途中就能生效。
    hits：命中缓存时把键塞进这个集合，供调用方如实统计「真的复用了缓存」。

    这里只抽 frame_count 帧（默认 12），实测 CPU 时间与片长基本无关（90s 1080p 约 0.3s），
    犯不上起 ffmpeg 子进程；密集/合集模式才用 ffmpeg 顺序解码（见 probe_video_dense）。
    缓存键带帧数与 hash_size：换了抽帧数量/哈希尺寸都不能复用旧指纹。
    """
    key = video_cache_key(path, cache_tag("uni", frame_count, hash_size, 0))
    if key is None:
        return None

    entry = _cache_hit(cache, key)
    if entry is not None:
        entry.setdefault("pipe", "cv")         # 旧条目没有管线标记，按键标签补上
        if hits is not None:
            hits.add(key)                      # 如实记录「这次真的复用了缓存」
        return entry                           # 命中当前版本的缓存，直接复用

    cap = cv2.VideoCapture(path)
    if not cap.isOpened():
        cap.release()
        return None
    try:
        if hasattr(cv2, "CAP_PROP_ORIENTATION_AUTO"):
            try:
                cap.set(cv2.CAP_PROP_ORIENTATION_AUTO, 1)   # 手机竖拍视频自动转正
            except Exception:
                pass
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        duration = total / fps if (fps > 0 and total > 0) else 0.0

        # 拿到真实分辨率后，让解码器直接输出小图（hash_size×hash_size）。
        # pHash 反正只算 32x32，全尺寸帧的搬运和内部缩放全省了；
        # 只在 FFmpeg 后端启用（MSMF 等后端可能不兼容，保持原样）
        if width > 0 and height > 0 and hash_size > 0:
            try:
                backend = cap.get(cv2.CAP_PROP_BACKEND) if hasattr(cv2, "CAP_PROP_BACKEND") else -1
                if backend in (-1, cv2.CAP_FFMPEG):
                    cap.set(cv2.CAP_PROP_FRAME_WIDTH, hash_size)
                    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, hash_size)
            except Exception:
                pass
        hasher = cv2.img_hash.PHash_create()
        hashes: list[int] = []

        if total > 1 and fps > 0:
            # 常规：按比例定位，均匀抽 frame_count 帧
            for i in range(frame_count):
                if stop is not None and stop.is_set():
                    raise ScanAborted()
                if gate_wait(stop):
                    raise ScanAborted()
                idx = max(0, min(int((i + 0.5) * total / frame_count), total - 1))
                if not cap.set(cv2.CAP_PROP_POS_FRAMES, idx):
                    continue
                ok, frame = cap.read()
                if not ok or frame is None:
                    continue
                if not width or not height:
                    height, width = frame.shape[:2]
                hashes.append(int.from_bytes(hasher.compute(frame).tobytes(), "big"))
        else:
            # 元数据不全（个别流媒体/损坏文件）：顺读一段再均匀取样
            raw: list[int] = []
            for _ in range(4000):
                if stop is not None and stop.is_set():
                    raise ScanAborted()
                if gate_wait(stop):
                    raise ScanAborted()
                ok, frame = cap.read()
                if not ok or frame is None:
                    break
                if not width or not height:
                    height, width = frame.shape[:2]
                raw.append(int.from_bytes(hasher.compute(frame).tobytes(), "big"))
            if len(raw) > frame_count:
                picks = [min(int((i + 0.5) * len(raw) / frame_count), len(raw) - 1)
                         for i in range(frame_count)]
                hashes = [raw[k] for k in picks]
            else:
                hashes = raw
            duration = 0.0

        entry = {
            "dur": round(duration, 3), "w": width, "h": height,
            "fps": round(fps, 2), "hash": [f"{h:016x}" for h in hashes],
            "v": CACHE_VERSION, "pipe": "cv",
        }
        if cache is not None and key:
            cache[key] = entry
        return entry
    except ScanAborted:
        raise
    except Exception:
        return None
    finally:
        cap.release()


def _u64_array(hashes: list):
    """16 位十六进制指纹列表 → uint64 数组（向量化比对的前提）"""
    return _np.array([int(h, 16) for h in hashes], dtype=_np.uint64)


def _popcounts(values):
    """逐元素 popcount。numpy>=2.0 有原生 bitwise_count，旧版退回 unpackbits"""
    native = getattr(_np, "bitwise_count", None)
    if native is not None:
        return native(values)
    return _np.unpackbits(values.view(_np.uint8), axis=-1).sum(axis=-1)


def hash_distances(hashes_a: list, hashes_b: list):
    """按时间顺序逐帧比汉明距离；两个序列长度差太多时先重采样对齐"""
    if abs(len(hashes_a) - len(hashes_b)) > 2 and hashes_a and hashes_b:
        n = min(len(hashes_a), len(hashes_b))
        hashes_a = [hashes_a[int(i * len(hashes_a) / n)] for i in range(n)]
        hashes_b = [hashes_b[int(i * len(hashes_b) / n)] for i in range(n)]
    n = min(len(hashes_a), len(hashes_b))
    if n < 2:
        return None
    if _np is not None:
        return _popcounts(_u64_array(hashes_a[:n]) ^ _u64_array(hashes_b[:n])).tolist()
    return [popcount(int(hashes_a[i], 16) ^ int(hashes_b[i], 16)) for i in range(n)]


def _u64_distances(arr_a, arr_b):
    """hash_distances 的 uint64 数组版：重采样与截断口径完全一致，只是不重新解析十六进制"""
    na, nb = len(arr_a), len(arr_b)
    if abs(na - nb) > 2 and na and nb:
        n = min(na, nb)
        arr_a = arr_a[[int(i * na / n) for i in range(n)]]
        arr_b = arr_b[[int(i * nb / n) for i in range(n)]]
    else:
        n = min(na, nb)
        arr_a = arr_a[:n]
        arr_b = arr_b[:n]
    if n < 2:
        return None
    return _popcounts(arr_a ^ arr_b)


# --------------------------------------------------------------------------
# 密集抽帧（固定间隔）+ 序列包含比对：解决「合集包含了别的视频」
# --------------------------------------------------------------------------
FFMPEG_MIN_BYTES = 25 * 1024 * 1024   # 实测拐点：小文件 cv2 seek 只要 17ms，ffmpeg 起进程要 158ms
FFMPEG_ANY_BYTES = 4 * 1024 * 1024    # 「纯 CPU 顺序解码」模式下更激进地走 ffmpeg
# 只要批里有这么大的文件，就整批改走 ffmpeg（见 scan_similar_videos 的路由）。
# 200MB 按常见码率基本对应 30 分钟以上：密集抽帧要取上万帧，cv2 逐帧 seek 会退化到
# 分钟级，而 ffmpeg 顺序解码与抽帧间隔无关。用它兜住「大合集 + 一堆小片段」这种
# 中位数失灵的混批。
LONG_VIDEO_BYTES = 200 * 1024 * 1024

# 界面上的「逐帧解码」选项 → 内部代码（见 wants_gpu / route_bytes_for）
# 实测（32 核 + RTX 4060 笔记本，4 个 36~488MB 视频整批逐帧扫描）：
#   OpenCV 逐帧 seek：8.6s 墙钟，平均吃 25.5% 全部核心，峰值 87.8%  ← 会满载
#   ffmpeg 顺序解码：7~19s 墙钟，平均 0.3%，峰值 2.9%              ← 完全不抢前台
# 下拉框只放短标签，解释交给下面一行提示：三张卡并排时选项文案一长，
# 要么被裁（v0.2.2 那样），要么把整张卡顶出窗口。
DECODE_MODES = [
    ("自动（推荐）", "auto"),
    ("全部走显卡解码", "gpu"),
    ("只用 CPU 顺序解码", "cpu"),
    ("全部用 OpenCV 重扫", "cv"),
]
# 每条一行的长度上限：卡片只有 ~300px 宽，换行会把第三张卡撑得比另两张高出一截
DECODE_HINTS = {
    "auto": "中位数 ≥25MB 才走 ffmpeg；重码流交给显卡",
    "gpu": "最省 CPU；普通 H264 反而更慢",
    "cpu": "不用显卡，门槛降到 ≥4MB，最短墙钟",
    "cv": "强制 OpenCV 抽帧；与 ffmpeg 指纹不通用，会重新计算",
}


def ff_read_meta(cv2, path: str):
    """只用 cv2 打开容器读元信息（不解码画面，约十几毫秒），失败返回 None。

    额外读 FOURCC（编码名）：自动模式靠它判断这个文件值不值得交给显卡解码。"""
    cap = cv2.VideoCapture(path)
    if not cap.isOpened():
        cap.release()
        return None
    try:
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        duration = total / fps if (fps > 0 and total > 0) else 0.0
        if duration <= 0:
            return None
        try:
            fv = int(cap.get(cv2.CAP_PROP_FOURCC) or 0)
            codec = "".join(chr((fv >> (8 * i)) & 0x7F) for i in range(4)).strip().lower()
        except Exception:
            codec = ""
        return {"dur": round(duration, 3), "w": width, "h": height,
                "fps": round(fps, 2), "codec": codec}
    except Exception:
        return None
    finally:
        cap.release()


HEAVY_CODECS = {"hevc", "h265", "av01", "av1", "vp09", "vp9"}


def read_video_meta(path: str, cv2=None, cache: dict | None = None,
                    stop: threading.Event | None = None,
                    hits: set | None = None) -> dict | None:
    """功能一专用：只读视频容器的时长/分辨率/编码，**不解码任何画面**（约 15ms/个）。

    返回 {"dur","w","h","fps","codec"}；不是视频或容器读不出返回 None。
    结果写进独立的 meta: 缓存（见 _meta_hit）：同一批素材反复扫描时，功能一
    几乎不再产生打开容器的开销，只有第一次需要。
    hits：命中缓存时把键塞进来，供调用方如实统计「真的复用了缓存」。
    """
    if cv2 is None:
        cv2 = load_cv2()
    if cv2 is None:
        return None                              # 没有 OpenCV：时长未知，交给调用方降级处理
    key = video_cache_key(path, cache_tag("meta", 0, 0, 0))
    hit = _meta_hit(cache, key)
    if hit is not None:
        if hits is not None:
            hits.add(key)
        if stop is not None and stop.is_set():
            raise ScanAborted()
        return {k: hit.get(k) for k in ("dur", "w", "h", "fps", "codec")}
    meta = ff_read_meta(cv2, path)
    if meta is None:
        return None
    if cache is not None and key:
        entry = dict(meta)
        entry["mv"] = META_VERSION               # 元数据独立版本号，不与指纹缓存互相作废
        cache[key] = entry
    return meta


def wants_gpu(mode: str, meta: dict) -> bool:
    """决定 ffmpeg 是否加 -hwaccel cuda（显卡解码）。

    实测（RTX 4060 笔记本，每 2 秒抽 1 帧）真实 CPU 时间：
      HEVC 1080p 90s：CPU 解码 625~844ms → cuda 78~110ms（省 8 成，墙钟还快 30%）
      H264 1080p 90s：CPU 解码 62~469ms 已很低 → cuda 125~828ms、墙钟 2.6→7.0s，
                      起 GPU 上下文是净亏。
      H264 4K 60s   ：CPU 解码 6.2s 墙钟 / cuda 14.4s 墙钟 —— 4K 走显卡反而慢
                      （本机 GPU 还要伺候前台），所以自动模式不看分辨率。
    所以「自动」= 只在 CPU 软解确实吃不消的重码流（HEVC/AV1/VP9）用显卡；
    「更省 CPU：显卡解码」= 一律用（把解码 CPU 全部转给 GPU，代价是墙钟更慢）；
    「更快：小文件也顺序解码」= 一律不用显卡。
    """
    if mode == "cpu":
        return False
    if mode == "gpu":
        return True
    codec = (meta.get("codec") or "").lower()
    return any(codec.startswith(p) for p in HEAVY_CODECS)


def route_bytes_for(mode: str) -> int:
    """多大开始值得走 ffmpeg 顺序解码（整批按中位数路由，见 scan_similar_videos）。

    小文件起 ffmpeg 子进程的固定开销（约 150ms 墙钟）不划算，用 cv2 就地 seek 更快；
    大文件才轮到 ffmpeg——一次顺序解码省掉 cv2 逐帧 seek 反复解 GOP 的开销。
    「更快：只用 CPU 顺序解码」没有 GPU 上下文开销，阈值放低（≥4MB），
    让中小文件也提前进入低 CPU 的顺序解码管线；
    「更省 CPU：全部走显卡解码」= 0，一个不落全交给 GPU。"""
    if mode == "gpu":
        return 0
    if mode == "cpu":
        return FFMPEG_ANY_BYTES
    return FFMPEG_MIN_BYTES


def route_pipeline(sizes: list, mode: str) -> tuple[bool, str]:
    """整批抽帧管线路由：返回 (走 ffmpeg 顺序解码, 不走的原因)。

    中位数 ≥ route_bytes_for(mode) → 走 ffmpeg；否则本批多为小文件，cv2 就地
    seek 更快（少付每个文件约 150ms 的起进程开销）。

    唯一例外是「大合集 + 一堆小片段」的混批：中位数被小文件拉低，但那个 7 小时
    合集按 1 秒 1 帧要取 2.5 万帧，cv2 逐帧 seek 就是两万多次 seek、每次重解整个
    GOP，分钟级起步；ffmpeg 顺序解码的耗时与抽帧间隔无关（fps 滤镜先整片解码
    再丢帧），所以宁可给小文件多付起进程开销，也不能让长合集走 seek。
    """
    if mode == "cv":
        return False, "已指定全部用 OpenCV 重扫"
    sizes = sorted(sizes)
    if not sizes:
        return True, ""
    if sizes[len(sizes) // 2] >= route_bytes_for(mode):
        return True, ""
    if sizes[-1] >= LONG_VIDEO_BYTES:
        return True, ""
    return False, "本批多为小文件，OpenCV 就地取帧更快"


def interval_enlargement_note(entries: dict, dense_interval: float) -> str | None:
    """抽帧间隔被自动放大时的如实提示；没有视频被放大则返回 None。

    以前静默放大，用户只看到「漏检」却不知道长合集其实是按 12 秒 1 帧取的样——
    片段帧数少于 3 帧时基本判不出来，必须说出来（见 scan_similar_videos）。
    """
    enlarged = [(p, e["interval"]) for p, (_i, e) in entries.items()
                if (e.get("interval") or 0) > dense_interval * 1.01]
    if not enlarged:
        return None
    worst = max(enlarged, key=lambda x: x[1])
    return (f"有 {len(enlarged):,} 个视频过长，抽帧间隔被自动放大"
            f"（最粗 {worst[1]:g} 秒 1 帧：{os.path.basename(worst[0])}）；"
            f"短于该间隔 3 倍的片段帧数不足，可能漏检")


def _via_ffmpeg(cv2, ffexe, path, meta, mode, hash_size, stop,
                interval, max_frames=DENSE_MAX_FRAMES):
    """ffmpeg 顺序解码抽帧 → 密集指纹 entry；失败返回 None（调用方回退 cv2）。

    显卡解码失败（无独显/驱动忙/解码器不支持）→ 自动改用 CPU 解码重试一次，
    再失败才返回 None，保证不会因显卡问题漏扫。
    """
    hw = "cuda" if wants_gpu(mode, meta) else None
    dur = meta["dur"]
    # 与 cv2 管线一致的自适应间隔：把超长视频的帧数控制在 max_frames 以内
    eff = max(interval, dur / max_frames) if max_frames > 0 else interval
    for try_hw in ([hw, None] if hw else [None]):
        try:
            hashes, stamps = ff_extract_hashes(ffexe, path, eff, hash_size, try_hw,
                                               stop, max_frames=max_frames)
        except ScanAborted:
            raise
        except Exception:
            continue
        if len(hashes) >= 2:
            entry = dict(meta)
            entry.update({"hash": hashes, "ts": stamps,
                          "interval": round(eff, 3), "v": CACHE_VERSION,
                          "pipe": "ff"})
            return entry
    return None


def probe_video_dense(cv2, path: str, interval: float = 2.0,
                      cache: dict | None = None, max_frames: int = DENSE_MAX_FRAMES,
                      hash_size: int = HASH_SIZE, stop: threading.Event | None = None,
                      ffexe: str | None = None, mode: str = "auto",
                      hits: set | None = None):
    """按固定时间间隔（默认每 2 秒）抽帧并算 pHash，返回带时间戳的指纹序列。

    两条解码管线，由调用方整批选定（传入 ffexe 即走 ffmpeg）：
      ffmpeg 顺序解码：一次顺序解完整片、按 fps 滤镜取帧。大文件显著更省 CPU
                       （90s 1080p：ffmpeg ≈0.5s CPU vs cv2 逐帧 seek ≈1.6~3.1s，
                       因为每次 seek 都要重复解码整个 GOP——这正是 CPU 满载的根因）。
                       mode 决定要不要显卡解码（cuda，pHash 与 CPU 解码逐位一致）。
      cv2 seek：        小文件更快（不必起子进程），大文件 CPU 高。
    两条管线取帧位置/缩放不同 → cv2 与 ffmpeg 的 pHash 不通用，缓存键带管线标签 + 间隔；
    ffmpeg 内部显卡解码与 CPU 解码的差异只有 ≤1 bit（GPU 缩放器取整不同，阈值 10 远盖得住），
    共用 ff: 缓存不影响分组。

    stop：置位时抛 ScanAborted，让「停止」在长视频抽帧途中就能生效。
    返回 {"dur","w","h","fps","hash":[...],"ts":[...],"interval":...,"v":CACHE_VERSION}
    ts[i] 是 hash[i] 对应的片内秒数；失败返回 None。
    """
    if ffexe:
        key = video_cache_key(path, cache_tag("ff", interval, hash_size, max_frames))
        entry = _cache_hit(cache, key)
        if entry is not None:
            entry.setdefault("pipe", "ff")
            if hits is not None:
                hits.add(key)
            return entry
        meta = ff_read_meta(cv2, path)
        if meta is not None:
            entry = _via_ffmpeg(cv2, ffexe, path, meta, mode, hash_size, stop,
                                interval=interval, max_frames=max_frames)
            if entry is not None:
                if cache is not None and key:
                    cache[key] = entry
                return entry
        # ffmpeg 抽帧失败（解码器不支持/文件损坏/显卡忙）→ 回退 cv2，不中断整轮扫描

    key = video_cache_key(path, cache_tag("cv", interval, hash_size, max_frames))
    if key is None:
        return None
    entry = _cache_hit(cache, key)
    if entry is not None:
        entry.setdefault("pipe", "cv")
        if hits is not None:
            hits.add(key)
        return entry

    cap = cv2.VideoCapture(path)
    if not cap.isOpened():
        cap.release()
        return None
    try:
        if hasattr(cv2, "CAP_PROP_ORIENTATION_AUTO"):
            try:
                cap.set(cv2.CAP_PROP_ORIENTATION_AUTO, 1)
            except Exception:
                pass
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        duration = total / fps if (fps > 0 and total > 0) else 0.0
        if duration <= 0:
            return None

        # 间隔自适应：片太长时自动放大间隔，把帧数控制在 max_frames 以内，
        # 防止超长视频产生过多帧导致内存和比对时间失控。
        eff_interval = max(interval, duration / max_frames) if max_frames > 0 else interval
        if width > 0 and height > 0 and hash_size > 0:
            try:
                backend = cap.get(cv2.CAP_PROP_BACKEND) if hasattr(cv2, "CAP_PROP_BACKEND") else -1
                if backend in (-1, cv2.CAP_FFMPEG):
                    cap.set(cv2.CAP_PROP_FRAME_WIDTH, hash_size)
                    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, hash_size)
            except Exception:
                pass

        hasher = cv2.img_hash.PHash_create()
        hashes: list[int] = []
        stamps: list[float] = []
        t = 0.0
        while t < duration:
            if stop is not None and stop.is_set():
                raise ScanAborted()
            if gate_wait(stop):
                raise ScanAborted()
            if not cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000.0):
                break
            ok, frame = cap.read()
            if not ok or frame is None:
                t += eff_interval
                continue
            if not width or not height:
                height, width = frame.shape[:2]
            hashes.append(int.from_bytes(hasher.compute(frame).tobytes(), "big"))
            stamps.append(round(t, 3))
            t += eff_interval

        if len(hashes) < 2:
            return None
        entry = {
            "dur": round(duration, 3), "w": width, "h": height,
            "fps": round(fps, 2), "hash": [f"{h:016x}" for h in hashes],
            "ts": stamps, "interval": round(eff_interval, 3), "v": CACHE_VERSION,
            "pipe": "cv",
        }
        if cache is not None and key:
            cache[key] = entry
        return entry
    except ScanAborted:
        raise
    except Exception:
        return None
    finally:
        cap.release()


def _slide_best(a, b, threshold, min_match_ratio: float = 0.85, chunk=16):
    """滑动窗口比对：短视频指纹 b 在长视频指纹 a 上的最佳匹配起点。

    返回 (pos, mean) 或 None（没有任何起点同时满足「平均距离 ≤ threshold」与
    「单帧距离 ≤ threshold×2 的帧占比 ≥ min_match_ratio」）。

    两道关必须在**同一批候选窗口**上一起判定，而不是先按平均距离挑出唯一一个窗口
    再看覆盖率：后者会在「平均最小但覆盖率不达标」的窗口上直接放弃，漏掉旁边那个
    完全合格的窗口（构造用例见 tests/test_regression.py 的 ContainmentGateTest）。

    用 early-abandoning **无损**剪枝：把 n 帧切成小块累加距离，一旦某个起点的累计
    距离已经大到「即便剩下所有帧都完全匹配（距离 0）」，平均距离也超过 threshold，
    这个起点就不可能达标，立刻淘汰、后续块不再为它计算。

    无损的含义：被淘汰的窗口在完整计算下也一定不达标，所以**不会漏检任何本该命中的
    包含关系**。这是它和「抽稀比对」「限制候选对数」这类提速手段的根本区别——
    后者是用可能漏检换速度。实测不匹配的视频上可再省一半以上的计算。
    """
    n, m = int(len(b)), int(len(a))
    total = m - n + 1
    limit = threshold * n               # 存活条件：cum / n ≤ threshold
    per_frame = threshold * 2.0         # 单帧容差：比平均阈值宽松一倍
    cum = _np.zeros(total, dtype=_np.int64)
    good = _np.zeros(total, dtype=_np.int64)    # 每个起点「单帧达标」的帧数
    alive = _np.ones(total, dtype=bool)
    win = _sliding_window(a, n)
    start = 0
    while start < n:
        idx = _np.flatnonzero(alive)
        if idx.size == 0:
            return None
        stop = min(start + chunk, n)
        # dtype=int64 是必需的：bitwise_count 返回 uint8，直接 sum 得到 uint64，
        # 再累加进 int64 会被提升成 float64，整数距离就丢精度了。
        d = _popcounts(win[idx, start:stop] ^ b[start:stop])
        cum[idx] += d.sum(axis=1, dtype=_np.int64)
        # 顺手把「单帧达标」的帧数也累计下来：每帧只多一次比较 + 一次求和，
        # 换来的是覆盖率与平均距离看同一批窗口（见上面的说明）。
        good[idx] += (d <= per_frame).sum(axis=1, dtype=_np.int64)
        alive[idx] = cum[idx] <= limit
        start = stop
    idx = _np.flatnonzero(alive & (good >= min_match_ratio * n))
    if idx.size == 0:
        return None
    means = cum[idx] / n
    k = int(means.argmin())
    return int(idx[k]), float(means[k])


def _resample_to_grid(hashes: list, ts: list, interval: float):
    """把指纹序列按时间轴重采样到 interval 网格上（最近邻取帧，去掉连续重复帧）。

    为什么需要：probe_video_dense 对超长视频会自动放大间隔
    （eff_interval = max(请求间隔, 时长/DENSE_MAX_FRAMES)），于是「1 小时合集」
    可能是 3.6 秒 1 帧，而「5 分钟小片段」仍是 2 秒 1 帧。两条网格不对齐时
    滑窗比对按下标硬对齐，等于拿第 t 秒的帧去比第 t+0.8 秒的帧——位置算不准，
    严重时整段漏检。重采样到长片网格后再滑窗，下标才真的对应同一个时刻。

    等间隔（两条网格一致）时原样返回，不产生任何改动 → 不影响既有基线结果。
    """
    n = len(hashes)
    if n < 2 or not ts:
        return hashes, ts, False
    cur = float(ts[1] - ts[0])
    if interval <= 0 or abs(cur - interval) < 1e-6:
        return hashes, ts, False                 # 网格已一致：不动
    end = float(ts[-1])
    out_h, out_t = [], []
    t = 0.0
    src = 0
    while t <= end + 1e-9:
        # ts 递增：单指针前进到「与 t 最近」的下标即可，整趟线性
        while src + 1 < n and abs(ts[src + 1] - t) <= abs(ts[src] - t):
            src += 1
        if not out_t or (out_h[-1] != hashes[src] or t - out_t[-1] >= interval - 1e-9):
            out_h.append(hashes[src])
            out_t.append(round(float(ts[src]), 3))   # 保留真实取帧时刻，coverage 才算得对
        t += interval
    if len(out_h) < 2:
        return hashes, ts, False
    return out_h, out_t, True


def find_containment(short_entry: dict, long_entry: dict, threshold: float,
                     min_match_ratio: float = 0.85,
                     short_arr=None, long_arr=None):
    """把短视频的指纹序列在长视频上滑动比对，找「合集包含」的位置。

    short_entry / long_entry：probe_video_dense 的结果（带 ts 时间戳）。
    返回 {"pos": 起始帧下标, "start": 起始秒, "coverage": 片段占合集的时长比例,
          "mean": 平均距离, "matched": 单帧达标的帧占比} 或 None（不构成包含关系）。

    判定有两道关，都通过才算「长视频包含了短视频」：
      1. 存在一段连续窗口，其平均汉明距离 ≤ threshold；
      2. 该窗口内单帧距离 ≤ threshold×2 的帧占比 ≥ min_match_ratio（默认 85%）。
    第 2 关挡的是「少数极端帧被平均值抹平」这类误报。两道关在同一批候选窗口上
    一起判定，取「两道关都过」的窗口里平均距离最小的那个（见 _slide_best）。
    coverage = 短视频时长 / 长视频时长，仅供展示「片段占合集多大」，不参与判定。

    short_arr / long_arr：预先转好的 uint64 指纹数组。一个合集往往要跟多个片段比，
    传入缓存数组可省掉反复的 int(h,16) 解析（调用方见 scan_similar_videos）。
    不传则内部现场转换。

    网格对齐：两条指纹的实际抽帧间隔可以不同（超长合集会被自动放大间隔），
    先把短序列重采样到长片网格再滑窗，见 _resample_to_grid。重采样后数组变了，
    调用方预转换的 short_arr / long_arr 中 short_arr 也要跟着重算（long_arr 不变）。
    """
    sh, lh = short_entry.get("hash", []), long_entry.get("hash", [])
    st, lt = short_entry.get("ts", []), long_entry.get("ts", [])
    long_interval = float(long_entry.get("interval") or 0) or None
    if long_interval:
        sh, st, changed = _resample_to_grid(sh, st, long_interval)
        if changed:
            short_arr = None                     # 短指纹已被重采样，缓存数组作废
    n, m = len(sh), len(lh)
    if n < 2 or m < 2 or n > m:
        return None

    per_frame = threshold * 2.0

    # 逐起点滑动：短视频第 i 帧对齐长视频第 pos+i 帧。
    # 两道关（平均距离 ≤ threshold、单帧达标帧占比 ≥ min_match_ratio）必须在同一批
    # 候选窗口上一起判定：若先按「平均距离最小」挑出唯一一个窗口再看覆盖率，那个窗口
    # 恰好不达标时就会直接返回 None，而旁边明明有完全合格的窗口 → 漏检（构造用例见
    # tests/test_regression.py 的 ContainmentGateTest）。
    if _np is not None:
        # 向量化 + 无损剪枝（见 _slide_best）。实测比逐起点纯 Python 循环快 47~61 倍，
        # 剪枝再省一半以上，且不会漏检。
        # 在「两道关都过」的窗口里取平均距离最小的那个，比原来的「遇到足够好就提前退出」
        # 定位更准：原写法会停在第一处 ≤threshold×0.3 的起点，不一定是最佳位置。
        a = long_arr if long_arr is not None else _u64_array(lh)
        b = short_arr if short_arr is not None else _u64_array(sh)
        got = _slide_best(a, b, threshold, min_match_ratio)
        if got is None:
            return None
        pos, mean = got
        matched = float((_popcounts(a[pos:pos + n] ^ b) <= per_frame).mean())
    else:
        # 纯 Python 回退（没有 numpy）：同一套判据、同一套取舍，不再用
        # 「距离已经很好就提前退出」，免得两条路径给出不同的定位。
        best = None
        for pos in range(m - n + 1):
            dists = [popcount(int(sh[i], 16) ^ int(lh[pos + i], 16)) for i in range(n)]
            mean = sum(dists) / n
            if mean > threshold:
                continue
            matched = sum(1 for d in dists if d <= per_frame) / n
            if matched < min_match_ratio:
                continue
            if best is None or mean < best[1]:
                best = (pos, mean, matched)
        if best is None:
            return None
        pos, mean, matched = best

    # coverage 按「时长比」给，而不是帧数比：帧数比在两条网格不同（超长合集被自动
    # 放大间隔）时会算出误导性数字，时长比不受抽帧间隔影响。
    ldur = float(long_entry.get("dur") or 0)
    sdur = float(short_entry.get("dur") or 0) or (float(st[-1] - st[0]) if len(st) > 1 else 0.0)
    coverage = (sdur / ldur) if ldur > 0 else (n / m if m else 0.0)
    return {"pos": pos, "start": lt[pos] if pos < len(lt) else 0.0,
            "coverage": coverage, "mean": mean, "matched": matched}


def scan_similar_videos(
    files,
    frame_count: int = DEFAULT_FRAMES,
    threshold: float = DEFAULT_DIST,
    duration_tol: float = DEFAULT_DURATION_TOL,
    min_seconds: float = DEFAULT_MIN_SECONDS,
    contain: bool = False,
    dense_interval: float = 2.0,
    status=None,
    stop: threading.Event | None = None,
    cache_path: str | None = None,
    decode_mode: str = "auto",
    stats: dict | None = None,
):
    """返回分组列表（功能二：一次扫描同时给「相同视频」与「合集收录」两类结论）。

    contain=False（整片模式）：按片长比例均匀抽帧，整片对整片，
        抓「1080p/720p 换码率」这种同内容不同版本。
    contain=True（收录模式）：按固定间隔 dense_interval 抽帧得到时间轴指纹，
        整片比对**照旧全跑**，并额外做「短视频在长视频上滑动比对」的合集包含检测
        ——勾上它就一次拿到功能二的两类结论，代价是每个视频都要完整过一遍帧。

    decode_mode（仅收录模式生效）："auto" 大文件走 ffmpeg 顺序解码、
        HEVC/AV1/VP9 重码流交给显卡解码；"gpu" 一律显卡解码（最省 CPU、最慢）；
        "cpu" 一律不用显卡（中小文件也走顺序解码，综合最快）。
        没找到 ffmpeg.exe 时全部退回 OpenCV 逐帧 seek（大文件会明显更占 CPU）。

    每组 dict：{"items":[{path,size,name,w,h,dur,frames,sim,relation}...],
                "dur":..., "avg_sim":..., "kind":"same"|"contains"}
    relation（每个文件相对组内的关系）："same"=同内容 / "contained"=被包含 /
    "container"=包含别人。

    stats：可选的输出字典，填入本次抽帧的实况（"reused"=真命中缓存的视频数、
    "undecodable"=抽不出指纹的文件名列表），供调用方如实汇报，不影响判定结果。
    """
    emit = status if status is not None else (lambda _m: None)
    cv2 = load_cv2()
    if cv2 is None:
        raise RuntimeError("未检测到 OpenCV（cv2），无法进行相似视频比对。"
                           "可执行 pip install opencv-python 后重试。")

    def stopped() -> bool:
        return stop is not None and stop.is_set()

    videos = [f for f in files
              if os.path.splitext(f[2])[1].lower() in VIDEO_EXTS and f[1] >= 1024]
    if not videos:
        return []

    cache_path = cache_path or video_cache_path()
    cache = load_video_cache(cache_path)
    stat: dict = stats if stats is not None else {}
    vtimings = {"decode": 0.0, "decode_cold": 0.0, "decode_warm": 0.0,
                "compare": 0.0, "cache_write": 0.0}
    stat["timings"] = vtimings

    # 已知时长不够的（元数据缓存里已有 dur）在提交解码前直接跳过，省掉整段解码；
    # 这里只看已有的元数据缓存，不为了判断短片去额外打开容器。
    skipped_short = 0
    if min_seconds > 0:
        kept = []
        for f in videos:
            mkey = video_cache_key(f[0], cache_tag("meta", 0, 0, 0))
            meta_entry = _meta_hit(cache, mkey)
            if meta_entry is not None and meta_entry.get("dur", 0) < min_seconds:
                skipped_short += 1
                continue
            kept.append(f)
        videos = kept
    if skipped_short:
        stat["skipped_short"] = skipped_short
        emit(f"已跳过 {skipped_short:,} 个短于 {min_seconds:g} 秒的视频（不抽帧）")
    if not videos:
        return []

    # ffmpeg 只在收录模式参与（整片模式抽 12 帧用 cv2 seek 就够快）。
    # 关键约束：本批视频必须走同一条管线——两条管线取帧位置不同，pHash 不通用，
    # 混批会在严格阈值下漏检。所以整批一起路由，用「中位数大小」决定：
    #   中位数偏小 → 全部用 OpenCV 就地 seek（省掉每个文件 ~150ms 的起进程开销）；
    #   中位数够大 → 全部交给 ffmpeg 顺序解码（省掉逐帧 seek 反复解 GOP 的 CPU）。
    # 用中位数而不是平均值，避免「一个超大文件把一堆小文件也拖去起进程」。
    ffexe = find_ffmpeg() if contain else None
    ff_reason = ""
    if ffexe:
        use_ff, ff_reason = route_pipeline([f[1] for f in videos], decode_mode)
        if not use_ff:
            ffexe = None
    if contain:
        if ffexe:
            gpu_note = {"auto": "自动：HEVC/AV1/VP9 走显卡",
                        "gpu": "全部走显卡解码",
                        "cpu": "只用 CPU 解码"}[decode_mode]
            emit(f"正在逐帧抽帧分析 {len(videos):,} 个视频"
                 f"（每 {dense_interval:g} 秒 1 帧，ffmpeg 顺序解码 + {gpu_note}，"
                 f"低优先级不抢前台）…")
        else:
            why = ff_reason or "未找到 ffmpeg.exe，改用 OpenCV 逐帧定位"
            emit(f"正在逐帧抽帧分析 {len(videos):,} 个视频"
                 f"（每 {dense_interval:g} 秒 1 帧，{why}）…")
    else:
        emit(f"正在抽帧分析 {len(videos):,} 个视频（每个 {frame_count} 帧）…")
    entries: dict[str, tuple] = {}
    hits: set[str] = set()          # 本次真的命中了缓存的键（统计用，见文件末尾的 emit）
    undecodable: list[str] = []     # 抽不出指纹的视频：以前静默少一个，现在如实报出来
    done = 0
    total = len(videos)

    cpu = os.cpu_count() or 2
    if contain and ffexe:
        # 3 路并发 × 每路最多 8 个解码线程（按核数缩放）≈ 吃满 32 核机器的大部分
        # 空闲核心；再加路数只会让单个文件分到的核更少、切换开销更大（实测 3 路与
        # 6 路聚合吞吐相差不足 10%）。子进程全部 IDLE 优先级，不抢前台。
        workers = min(3, cpu)
    else:
        workers = min(4, cpu) if total <= 300 else 2

    def save_cache_snapshot():
        t = time.perf_counter()
        save_video_cache(cache_path, dict(cache))
        vtimings["cache_write"] += time.perf_counter() - t

    def cache_hit_now(path) -> bool:
        if contain:
            if ffexe:
                k = video_cache_key(path, cache_tag("ff", dense_interval, HASH_SIZE,
                                                    DENSE_MAX_FRAMES))
                if _cache_hit(cache, k) is not None:
                    return True
            k = video_cache_key(path, cache_tag("cv", dense_interval, HASH_SIZE,
                                                DENSE_MAX_FRAMES))
            return _cache_hit(cache, k) is not None
        k = video_cache_key(path, cache_tag("uni", frame_count, HASH_SIZE, 0))
        return _cache_hit(cache, k) is not None

    def probe(item):
        # 池线程入口守门：暂停时在这里排队等恢复，不取消未开始的 futures
        gate_wait(stop)
        warm = cache_hit_now(item[0])
        t = time.perf_counter()
        if contain:
            entry = probe_video_dense(cv2, item[0], interval=dense_interval,
                                      cache=cache, stop=stop, ffexe=ffexe,
                                      mode=decode_mode, hits=hits)
        else:
            entry = probe_video(cv2, item[0], frame_count, cache=cache, stop=stop,
                                hits=hits)
        return entry, time.perf_counter() - t, warm

    aborted = False
    with ThreadPoolExecutor(max_workers=workers,
                            initializer=lower_thread_priority) as pool:
        futures = {pool.submit(probe, item): item for item in videos}
        for fut in as_completed(futures):
            item = futures[fut]
            try:
                entry, dt, warm = fut.result()
            except ScanAborted:
                entry, aborted = None, True
                dt, warm = 0.0, False
            except Exception:
                entry = None
                dt, warm = 0.0, False
            vtimings["decode"] += dt
            if warm:
                vtimings["decode_warm"] += dt
            else:
                vtimings["decode_cold"] += dt
            done += 1
            if entry and len(entry.get("hash", [])) >= 2:
                if not entry["dur"] or entry["dur"] >= min_seconds:
                    entries[item[0]] = (item, entry)
            elif not aborted:
                # 抽不出指纹：文件损坏 / 编码不支持 / 解码失败。以前是完全静默的
                # 「总数少一个」，现在计数并在状态栏如实提示。
                undecodable.append(item[2])
            # 关键：用户点了「停止」就立刻收工——取消还没开始的解码任务，
            # 正在解码的会在下一帧自己抛 ScanAborted，几百毫秒内就能退出。
            # 暂停时在 gate_wait 里阻塞：池线程同步守门，恢复后无缝继续。
            if aborted or stopped() or gate_wait(stop):
                for f in futures:
                    f.cancel()
                aborted = True
                break
            if done % 5 == 0 or done == total:
                emit(f"正在抽帧分析… {done:,}/{total:,}")
            # 长合集批次动辄一小时以上：每完成 10 个就把已解码的指纹落盘一次
            # （先做 dict 快照拷贝，避免与并发写缓存的 worker 抢迭代），
            # 中途被杀/断电也不丢已完成的解码进度，下次扫描直接命中缓存。
            if done % 10 == 0:
                save_cache_snapshot()

    # 已解码的指纹照常写缓存：下次再扫同一批视频不用从头解码
    save_cache_snapshot()
    # 「命中缓存」必须按**本次实际用到的键**统计：本批走 ffmpeg 时用的是 ff: 键，
    # 而缓存里可能只有上一轮留下的 cv: 键 —— 按「这个文件可能用到的任一键」统计，
    # 会把「明明重新解码了」报成命中（实测虚拟报过 5/5）。
    reused_paths = {k.rsplit("|", 3)[0] for k in hits}
    reused = sum(1 for item in videos if item[0] in reused_paths)
    stat["reused"] = reused
    if undecodable:
        stat["undecodable"] = undecodable
    if aborted or stopped():
        emit(f"已停止抽帧（完成 {done:,}/{total:,}，已解码的指纹已存入缓存）")
        return []
    if reused:
        emit(f"抽帧完成（{reused:,} 个视频命中缓存，未重复解码）")
    if undecodable:
        emit(f"有 {len(undecodable):,} 个视频无法解码（已跳过）：{undecodable[0]}"
             + ("…" if len(undecodable) > 1 else ""))
    if len(entries) < 2:
        return []
    # 抽帧间隔被自动放大时要如实说出来：以前静默放大，用户只看到「漏检」却不知道
    # 长合集其实是按 12 秒 1 帧取的样。片段帧数少于 3 帧时基本判不出来。
    if contain:
        note = interval_enlargement_note(entries, dense_interval)
        if note:
            emit(note)

    cmp_t0 = time.perf_counter()
    items = sorted(entries.values(), key=lambda x: (x[1]["dur"] or 0, x[0][0]))
    known = [x for x in items if x[1]["dur"]]
    unknown = [x for x in items if not x[1]["dur"]]

    # 候选对分两类：
    #  same_pairs  时长接近（容差内）→ 整片对整片
    #  cont_pairs  一长一短（短 < 长 × (1-容差)）→ 仅收录模式做包含比对
    same_pairs, cont_pairs = [], []
    for i, a in enumerate(known):
        for b in known[i + 1:]:
            if b[1]["dur"] - a[1]["dur"] > max(duration_tol * b[1]["dur"], 1.0):
                break
            same_pairs.append((a, b))
    if contain:
        # 时长相差明显的一对，短的尝试在长的里面找位置
        for a in known:
            for b in known:
                if a is b:
                    continue
                da, db = a[1]["dur"], b[1]["dur"]
                if da >= db * (1.0 - duration_tol):   # a 不短于 b，跳过
                    continue
                # 长度差越大越可能是包含；限制上限避免无意义的全配对
                cont_pairs.append((a, b))
    for i, a in enumerate(unknown):
        same_pairs.extend((a, b) for b in known)
        same_pairs.extend((a, b) for b in unknown[i + 1:])

    def pipe_of(entry):
        # 旧缓存条目没有 pipe 字段时按「没有管线信息」处理（不阻断老数据）
        return entry.get("pipe")

    def comparable(a, b) -> bool:
        pa, pb = pipe_of(a[1]), pipe_of(b[1])
        return pa is None or pb is None or pa == pb

    raw_total = len(same_pairs) + len(cont_pairs)
    same_pairs = [p for p in same_pairs if comparable(*p)]
    cont_pairs = [p for p in cont_pairs if comparable(*p)]
    incomparable = raw_total - len(same_pairs) - len(cont_pairs)
    if incomparable:
        stat["incomparable"] = incomparable
        emit(f"有 {incomparable:,} 对候选因解码管线不同未能比较"
             "（OpenCV 与 ffmpeg 的指纹不通用，可改用「全部用 OpenCV 重扫」）")

    emit(f"正在比对 {len(same_pairs) + len(cont_pairs):,} 组候选"
         f"（整片 {len(same_pairs):,}，包含 {len(cont_pairs):,}）…")
    parent = {k: k for k in entries}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(x, y):
        rx, ry = find(x), find(y)
        if rx != ry:
            parent[ry] = rx

    scores: dict[tuple, float] = {}          # 整片相似度（距离）
    contains: dict[tuple, dict] = {}         # (short_path, long_path) -> 包含详情

    # 指纹统一预转 uint64 数组：整片比对与包含比对共用同一份解析结果，
    # 每个文件只解析一次十六进制字符串（原先每配对都重解析）。
    u64_cache: dict = {}

    def u64_of(path, entry):
        if _np is None:
            return None
        arr = u64_cache.get(path)
        if arr is None:
            arr = _u64_array(entry["hash"])
            u64_cache[path] = arr
        return arr

    for i, (a, b) in enumerate(same_pairs, 1):
        if stopped() or gate_wait(stop):
            vtimings["compare"] = time.perf_counter() - cmp_t0
            return []
        pa, pb = a[0][0], b[0][0]
        if _np is not None:
            dists = _u64_distances(u64_of(pa, a[1]), u64_of(pb, b[1]))
            if dists is None:
                continue
            total_pairs = len(dists)
            mean = int(dists.sum()) / total_pairs
            median = int(_np.partition(dists, total_pairs // 2)[total_pairs // 2])
        else:
            dists = hash_distances(a[1]["hash"], b[1]["hash"])
            if not dists:
                continue
            mean = sum(dists) / len(dists)
            median = sorted(dists)[len(dists) // 2]
        if mean <= threshold and median <= threshold + 4:
            scores[(pa, pb)] = mean
            union(pa, pb)
        if i % 2000 == 0:
            emit(f"正在比对… {i:,}/{len(same_pairs) + len(cont_pairs):,}")

    for j, (short, long) in enumerate(cont_pairs, 1):
        if stopped() or gate_wait(stop):
            vtimings["compare"] = time.perf_counter() - cmp_t0
            return []
        ps, pl = short[0][0], long[0][0]
        hit = find_containment(short[1], long[1], threshold,
                               short_arr=u64_of(ps, short[1]),
                               long_arr=u64_of(pl, long[1]))
        if hit:
            contains[(ps, pl)] = hit
            union(ps, pl)
        if j % 200 == 0:
            emit(f"正在比对包含… {j:,}/{len(cont_pairs):,}")

    vtimings["compare"] = time.perf_counter() - cmp_t0

    groups: dict[str, list[str]] = defaultdict(list)
    for path in entries:
        groups[find(path)].append(path)

    out = []
    for members in groups.values():
        if len(members) < 2:
            continue
        rows = []
        for path in members:
            item, entry = entries[path]
            sims = []
            relation = "same"
            for other in members:
                if other == path:
                    continue
                dist = scores.get((path, other), scores.get((other, path)))
                if dist is not None:
                    sims.append(1.0 - dist / 64.0)
                # 包含关系：我是短的（被别人包含）/ 我是长的（包含别人）
                if (path, other) in contains:
                    relation = "contained"
                    sims.append(1.0 - contains[(path, other)]["mean"] / 64.0)
                elif (other, path) in contains:
                    if relation != "contained":
                        relation = "container"
                    sims.append(1.0 - contains[(other, path)]["mean"] / 64.0)
            rows.append({
                "path": path, "size": item[1], "name": item[2],
                "w": entry["w"], "h": entry["h"], "dur": entry["dur"],
                "frames": len(entry["hash"]),
                "sim": (sum(sims) / len(sims) * 100.0) if sims else None,
                "relation": relation,
            })
        # 二级键用路径：体积完全相同的文件（例如逐字节副本）原先靠抽帧线程的
        # 完成顺序决定先后，每次运行结果都可能不同。加路径后组内顺序可复现。
        rows.sort(key=lambda r: (-r["size"], r["path"]))
        # 组内成对相似度保留为“边”列表：删除某个文件后重算组统计只需筛边，
        # 不必重新解码抽帧（这就是删一个文件不用再“读取很久”的关键）
        edges: list[list] = []
        for i, m1 in enumerate(members):
            for m2 in members[i + 1:]:
                dist = scores.get((m1, m2), scores.get((m2, m1)))
                if dist is not None:
                    edges.append([m1, m2, 1.0 - dist / 64.0])
                elif (m1, m2) in contains:
                    edges.append([m1, m2, 1.0 - contains[(m1, m2)]["mean"] / 64.0])
                elif (m2, m1) in contains:
                    edges.append([m1, m2, 1.0 - contains[(m2, m1)]["mean"] / 64.0])
        edge_sims = [e[2] for e in edges]
        has_contains = any(r["relation"] != "same" for r in rows)
        out.append({
            "items": rows,
            "dur": max(r["dur"] for r in rows),
            "avg_sim": (sum(edge_sims) / len(edge_sims) * 100.0) if edge_sims else None,
            "kind": "contains" if has_contains else "same",
            "contains": {k: v for k, v in contains.items()
                         if k[0] in members or k[1] in members},
            "edges": edges,
        })
    out.sort(key=lambda g: (-max(r["size"] for r in g["items"]),
                            min(r["path"] for r in g["items"])))
    return out


# --------------------------------------------------------------------------
# 扫描核心（与界面无关，方便单独测试）
# --------------------------------------------------------------------------
class ScanResult:
    def __init__(self) -> None:
        self.root = ""                                        # 扫描根目录（结果持久化用）
        self.options: dict = {}                               # 本次扫描的功能开关（离线摘要用）
        self.files: list[tuple[str, int, str]] = []          # (完整路径, 字节, 文件名)
        self.content_groups: list[list[tuple[str, int, str]]] = []
        self.name_groups: list[list[tuple[str, int, str]]] = []
        self.meta_groups: list[dict] = []      # 功能一：同名+同大小+同时长 三同分组
        self.video_groups: list[dict] = []                    # 相似视频分组
        self.video_note = ""                                  # 相似视频相关的提示/错误
        self.video_stats: dict = {}                           # 抽帧实况（命中缓存数、无法解码的文件）
        self.timings: dict = {}                               # 分段计时（秒）：哪一步最慢一眼可见
        self.hash_map: dict[str, str] = {}                    # 路径 -> 内容哈希
        self.inode_map: dict[str, tuple] = {}                 # 硬链接文件 -> (st_dev, st_ino)
        self.meta_map: dict[str, dict] = {}                   # 路径 -> 视频容器元信息（功能一）
        self.errors: list[str] = []
        self.scanned = 0
        self.seconds = 0.0
        self.stopped = False
        self.phase = ""                                       # 最后完成的阶段（分段显示用）

    @property
    def wasted_bytes(self) -> int:
        """内容重复文件里，除每组保留一份之外多出来的体积。

        硬链接（同一份数据好几个名字，NTFS 上常见）不计入：删掉其中一个名字并不释放
        空间，算进去就是虚高。宁可少算，也不要让用户以为能清出这么多。
        """
        total = 0
        for group in self.content_groups:
            sizes = sorted((sz for p, sz, _ in group if p not in self.inode_map),
                           reverse=True)
            total += sum(sizes[1:])
        return total


def snapshot_result(res: "ScanResult") -> "ScanResult":
    """给「功能一先显示」用的浅拷贝快照。

    必须是拷贝：后台线程接下来还会往 content_groups / video_groups 里原地 append，
    界面直接读同一批列表会在渲染途中看到半截数据（Tk 主线程与 worker 的数据竞争）。
    列表整体复制一次（元素是不可变的元组/字典引用，够用），字典同理。
    """
    snap = ScanResult()
    snap.root = res.root
    snap.options = dict(res.options)
    snap.files = list(res.files)
    snap.content_groups = [list(g) for g in res.content_groups]
    snap.name_groups = [list(g) for g in res.name_groups]
    snap.meta_groups = [dict(g) for g in res.meta_groups]
    snap.video_groups = [dict(g) for g in res.video_groups]
    snap.video_note = res.video_note
    snap.video_stats = dict(res.video_stats)
    snap.timings = dict(res.timings)
    snap.hash_map = dict(res.hash_map)
    snap.inode_map = dict(res.inode_map)
    snap.meta_map = dict(res.meta_map)
    snap.errors = list(res.errors)
    snap.scanned = res.scanned
    snap.seconds = res.seconds
    snap.stopped = res.stopped
    snap.phase = res.phase
    return snap


def prune_result(res: "ScanResult", removed: set) -> "ScanResult":
    """从已有结果里剔除指定文件，就地更新，不重新扫描。

    原理：删掉一个文件不会让剩下的文件之间产生任何新的重复/相似关系
    （任意一对的判定只取决于这一对自己），所以只需逐组筛掉成员，
    再用保留的「关系边」重算组统计即可——几十秒的抽帧完全不用重跑。
    """
    if res is None or not removed:
        return res

    res.files = [f for f in res.files if f[0] not in removed]
    res.scanned = len(res.files)
    for p in list(removed):
        res.hash_map.pop(p, None)
        res.inode_map.pop(p, None)

    # ---------- 内容重复 / 同名：按元组过滤，不足 2 个的组整组消失 ----------
    res.content_groups = [g for g in
                          ([f for f in g if f[0] not in removed] for g in res.content_groups)
                          if len(g) >= 2]
    res.name_groups = [g for g in
                       ([f for f in g if f[0] not in removed] for g in res.name_groups)
                       if len(g) >= 2]

    # ---------- 功能一（三同）：筛成员；剩余 ≥2 个时按剩余哈希重算结论（不足 2 个整组消失）----------
    new_meta = []
    for g in res.meta_groups:
        paths = [p for p in g["paths"] if p not in removed]
        if len(paths) < 2:
            continue
        g2 = dict(g)
        g2["paths"] = paths
        if g["verified"] != "unchecked":
            digs = {res.hash_map.get(p) for p in paths}
            if None in digs:
                # 哈希不在手（断点续扫装载的分组没带 hash_map，摘要只在内容缓存里）：
                # identical 是全同集合，删人后必然仍全同，结论可以保留；
                # different 删掉异类后剩下的可能恰好相同，无法证明 → 退回未校验
                g2["verified"] = ("identical" if g["verified"] == "identical"
                                  else "unchecked")
            else:
                # 按剩余成员如实重算：原来「全同」删一个仍全同；
                # 原来「不同」删掉唯一的异类后，剩下的可能恰好相同。
                g2["verified"] = "identical" if len(digs) == 1 else "different"
        if g.get("approx"):
            # 近似组删人后，「前缀」标签取剩余成员里最短的词干，保持与实际一致
            g2["approx"] = min(os.path.splitext(os.path.basename(p))[0].casefold()
                               for p in paths)
        new_meta.append(g2)
    res.meta_groups = new_meta
    for p in list(removed):
        res.meta_map.pop(p, None)

    # ---------- 相似视频：筛成员 + 筛边，必要时按剩余边重连子组 ----------
    # 删掉的文件可能是把两块粘在一起的唯一桥梁，所以要在剩余「边」上
    # 重新做连通；包含关系建边时就已计入 edges，只看边即可完整还原分组。
    new_groups = []
    for group in res.video_groups:
        items = [r for r in group["items"] if r["path"] not in removed]
        if len(items) < 2:
            continue
        paths = {r["path"] for r in items}
        edges = [e for e in group.get("edges", [])
                 if e[0] in paths and e[1] in paths]
        contains = {k: v for k, v in group.get("contains", {}).items()
                    if k[0] in paths and k[1] in paths}
        by_path = {r["path"]: r for r in items}

        parent = {p: p for p in paths}

        def find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        for m1, m2, _sim in edges:
            r1, r2 = find(m1), find(m2)
            if r1 != r2:
                parent[r2] = r1

        subs: dict = defaultdict(list)
        for p in paths:
            subs[find(p)].append(p)

        for members in subs.values():
            if len(members) < 2:
                continue                    # 彻底孤立：不再构成任何组
            ms = set(members)
            sub_edges = [e for e in edges if e[0] in ms and e[1] in ms]
            sub_contains = {k: v for k, v in contains.items()
                            if k[0] in ms and k[1] in ms}
            rows = []
            for p in members:               # 按剩余成员重算每行的关系与相似度
                r = dict(by_path[p])
                touched_edges = [e[2] for e in sub_edges if p in (e[0], e[1])]
                if any((p, other) in sub_contains for other in ms):
                    r["relation"] = "contained"
                elif any((other, p) in sub_contains for other in ms):
                    r["relation"] = "container"
                else:
                    r["relation"] = "same"
                r["sim"] = (sum(touched_edges) / len(touched_edges) * 100.0) \
                    if touched_edges else r.get("sim")
                rows.append(r)
            rows.sort(key=lambda x: (-x["size"], x["path"]))
            sims = [e[2] for e in sub_edges]
            new_groups.append({
                "items": rows,
                "dur": max(r["dur"] for r in rows),
                "avg_sim": (sum(sims) / len(sims) * 100.0) if sims else None,
                "kind": "contains" if sub_contains else "same",
                "contains": sub_contains,
                "edges": sub_edges,
            })
    new_groups.sort(key=lambda g: (-max(r["size"] for r in g["items"]),
                                   min(r["path"] for r in g["items"])))
    res.video_groups = new_groups
    return res


def scan_folder(
    root: str,
    include_sub: bool = True,
    min_size: int = 0,
    ignore_ext: bool = False,
    need_content: bool = True,
    need_name: bool = True,
    need_meta: bool = False,
    need_meta_fuzzy: bool = False,
    need_similar: bool = False,
    video_frames: int = DEFAULT_FRAMES,
    video_threshold: float = DEFAULT_DIST,
    video_duration_tol: float = DEFAULT_DURATION_TOL,
    video_min_seconds: float = DEFAULT_MIN_SECONDS,
    video_contain: bool = False,
    video_dense_interval: float = 2.0,
    video_decode_mode: str = "auto",
    status=None,
    partial=None,
    stop: threading.Event | None = None,
    resume: dict | None = None,
    save_result: bool = True,
) -> ScanResult:
    """遍历文件夹并分组，返回 ScanResult。status 是进度回调，stop 用于中途停止。

    partial：功能一（名字+大小+时长）做完就回调一次当前结果，让界面**先把三同
    分组显示出来**，不用等后面几十秒的内容级比对（功能二）。
    阶段顺序按成本排：遍历 → 功能一（只读容器）→ 逐字节查重 → 同名 → 功能二（抽帧）。

    resume：断点续扫存档（load_checkpoint 的返回值）。遍历永远重跑（磁盘是
    事实真相），存档只用于跳过「已完成阶段」的分组计算；清单摘要对不上
    （暂停期间文件有增删）就整体作废，缓存此时仍然兜底。
    """
    result = ScanResult()
    result.root = root
    # 功能开关随结果一起存：离线读上次结果时，摘要不能拿「当前界面上的勾选」来猜
    result.options = {
        "need_content": bool(need_content), "need_name": bool(need_name),
        "need_meta": bool(need_meta), "need_meta_fuzzy": bool(need_meta_fuzzy),
        "need_similar": bool(need_similar), "video_contain": bool(video_contain),
    }
    emit = status if status is not None else (lambda _msg: None)
    t0 = time.time()
    timings = result.timings

    def add_time(key: str, start: float) -> None:
        timings[key] = timings.get(key, 0.0) + (time.perf_counter() - start)

    # 内容哈希缓存：全文 BLAKE2b 是扫描里最贵的磁盘操作，跨会话/重扫都靠它复用
    ccache_path = content_cache_path()
    ccache = load_content_cache(ccache_path)

    def stopped() -> bool:
        return stop is not None and stop.is_set()

    def bail() -> ScanResult:
        """统一收尾：标记已停止 + 落盘内容哈希缓存后返回。
        缓存落盘放在这里而不是各 return 点重复写，漏一处就会丢一整段的哈希。"""
        result.stopped = True
        t = time.perf_counter()
        save_content_cache(ccache_path, ccache)
        add_time("cache_write", t)
        return result

    def write_ckpt(done: list) -> None:
        """阶段边界落检查点：参数 + 已完成阶段 + 分组 + 清单摘要。
        分组只含命中的组（小对象）；指纹与哈希在另外两个缓存里，不重复存。"""
        t = time.perf_counter()
        save_checkpoint({
            "args": dict(root=root, include_sub=include_sub, min_size=min_size,
                         ignore_ext=ignore_ext, need_content=need_content,
                         need_name=need_name, need_meta=need_meta,
                         need_meta_fuzzy=need_meta_fuzzy, need_similar=need_similar,
                         video_frames=video_frames, video_threshold=video_threshold,
                         video_duration_tol=video_duration_tol,
                         video_min_seconds=video_min_seconds,
                         video_contain=video_contain,
                         video_dense_interval=video_dense_interval,
                         video_decode_mode=video_decode_mode),
            "phases_done": done,
            "manifest": manifest_of(result.files),
            "groups": groups_to_checkpoint(result),
            "elapsed": time.time() - t0,
        })
        add_time("cache_write", t)

    # ---------- 第一步：遍历目录，收集文件 ----------
    # 用 os.scandir 而不是 os.walk + os.stat：目录项的类型和大小在枚举时
    # 就一并返回，每个文件少一次系统调用，遍历大量文件时磁盘压力明显更小。
    emit("正在遍历文件夹…")
    t_walk = time.perf_counter()
    dirs = 0
    seen = 0
    stack = [root]
    # 已扫描过的「真实目录」。Windows 的目录联接（junction，mklink /J）既不是符号链接
    # （is_symlink() 返回 False），用 is_dir(follow_symlinks=False) 也拦不住，指向祖先
    # 目录时会让同一批文件被枚举几十遍——直接表现为「同一个文件成了 N 个重复文件」，
    # 「可清理空间」随之虚高（实测：2 个真实文件 + 1 个自指 junction → 枚举出 44 个）。
    # 身份用文件系统给的 (st_dev, st_ino)：junction 的 stat 返回的是目标目录的身份，
    # 所以「成环 / 同一目录多种写法」一并解决；只跳过「内容已经扫过」的目录，
    # 指向扫描根之外的 junction 其真实目录从未扫过，照常下钻 —— 不会漏文件。
    # 实测单价比 realpath 便宜一倍多（本机 2000 目录基准：os.stat 28 µs/目录 vs
    # realpath 70 µs/目录），10 万个目录大约多 2.8 s，值得。
    seen_dirs: set = set()
    while stack:
        if stopped() or gate_wait(stop):
            return bail()
        dirpath = stack.pop()
        try:
            st_dir = os.stat(dirpath)
        except OSError:
            st_dir = None
        if st_dir is not None and st_dir.st_ino:
            dir_key = (st_dir.st_dev, st_dir.st_ino)
        else:
            # FAT/exFAT、部分网络盘不给文件索引：退回真实路径比对，慢一点也不能扫两遍
            try:
                dir_key = ("path", os.path.normcase(os.path.realpath(dirpath)))
            except OSError:
                dir_key = ("path", os.path.normcase(os.path.abspath(dirpath)))
        if dir_key in seen_dirs:
            continue
        seen_dirs.add(dir_key)
        dirs += 1
        try:
            with os.scandir(dirpath) as it:
                for entry in it:
                    seen += 1
                    # 单个目录里几十万个文件时也能中途停下
                    if seen % 2000 == 0 and (stopped() or gate_wait(stop)):
                        return bail()
                    try:
                        if entry.is_symlink():
                            # 与 os.walk 默认行为一致：不下钻目录符号链接；
                            # 文件符号链接照常统计（stat 跟随到真实文件）
                            if entry.is_dir(follow_symlinks=True):
                                continue
                        elif entry.is_dir(follow_symlinks=False):
                            if include_sub:
                                stack.append(entry.path)
                            continue
                        if not entry.is_file(follow_symlinks=True):
                            continue
                        st = entry.stat(follow_symlinks=True)
                        if st.st_size < min_size:
                            continue
                        result.files.append((entry.path, st.st_size, entry.name))
                    except OSError as exc:
                        result.errors.append(f"{entry.path}: {exc}")
        except OSError as exc:
            result.errors.append(f"{dirpath}: {exc}")
        if dirs % 10 == 0:
            emit(f"正在遍历文件夹… 已找到 {len(result.files):,} 个文件")
    result.scanned = len(result.files)
    add_time("walk", t_walk)

    # ---------- 断点续扫：校验存档，决定哪些阶段可以跳过 ----------
    skip: set = set()
    if resume:
        if manifest_of(result.files) == resume.get("manifest"):
            skip = {p for p in resume.get("phases_done") or [] if p in CKPT_PHASES}
            groups_from_checkpoint(resume.get("groups") or {}, result)
            if skip:
                emit("沿用扫描存档：跳过已完成阶段（"
                     + "、".join({"meta": "功能一", "content": "内容查重",
                                  "name": "同名分组", "similar": "功能二"}.get(p, p)
                                 for p in ("meta", "content", "name", "similar")
                                 if p in skip)
                     + "），继续未完成部分")
        else:
            emit("扫描存档与当前文件不一致，已丢弃存档重新计算（缓存仍有效）")
    done_phases: list = [p for p in CKPT_PHASES if p in skip]

    # ---------- 第二步：功能一 · 元数据「三同」（名字 + 大小 + 时长）----------
    # 只读视频容器信息（约 15ms/个，不解码画面），所以这一步几乎总是最先出结果。
    # 做完立刻通过 partial 交给界面显示：用户要的正是「先遍历一遍名字/大小/时长，
    # 先显示出来」，内容级比对（功能二）在下面慢慢跑。
    if "meta" in skip:
        # 续扫：分组直接来自存档。meta_map（文件行的分辨率/时长展示）不在存档里，
        # 从视频缓存按需捞回——捞不到的行显示留空，不影响分组结论
        mcache = load_video_cache(video_cache_path())
        for g in result.meta_groups:
            for p in g["paths"]:
                mk = video_cache_key(p, cache_tag("meta", 0, 0, 0))
                hit = _meta_hit(mcache, mk) if mk else None
                if hit:
                    result.meta_map[p] = {k: hit.get(k)
                                          for k in ("dur", "w", "h", "fps", "codec")}
        result.phase = "功能一完成（沿用存档）"
        if partial is not None:
            result.seconds = time.time() - t0
            partial(snapshot_result(result))
    elif need_meta and not stopped():
        videos = [f for f in result.files
                  if os.path.splitext(f[2])[1].lower() in VIDEO_EXTS and f[1] >= 1024]
        if not videos:
            result.phase = "功能一：没有找到视频文件"
        elif load_cv2() is None:
            result.phase = "功能一：未检测到 OpenCV，读不出时长"
        else:
            emit(f"功能一：正在读取 {len(videos):,} 个视频的容器信息（时长/分辨率，不解码画面）…")
            t_meta = time.perf_counter()
            cache_path = video_cache_path()
            mcache = load_video_cache(cache_path)
            m_hits: set[str] = set()
            done = 0
            cpu = os.cpu_count() or 2
            # 读容器属性主要是磁盘 IO，并发可以比解码线程多一些
            def meta_job(item):
                # 池线程入口守门：暂停时在这里排队等恢复，不取消未开始的任务
                gate_wait(stop)
                return read_video_meta(item[0], None, mcache, stop, m_hits)

            with ThreadPoolExecutor(max_workers=min(6, cpu),
                                    initializer=lower_thread_priority) as pool:
                futs = {pool.submit(meta_job, item): item[0] for item in videos}
                aborted = False
                for fut in as_completed(futs):
                    p = futs[fut]
                    try:
                        meta = fut.result()
                    except ScanAborted:
                        meta, aborted = None, True
                    except Exception:
                        meta = None
                    done += 1
                    if meta:
                        result.meta_map[p] = meta
                    if aborted or stopped() or gate_wait(stop):
                        for f in futs:
                            f.cancel()
                        aborted = True
                        break
                    if done % 50 == 0 or done == len(videos):
                        emit(f"功能一：读取容器信息… {done:,}/{len(videos):,}")
            add_time("meta_read", t_meta)
            t = time.perf_counter()
            save_video_cache(cache_path, mcache)
            add_time("cache_write", t)
            if aborted:
                result.stopped = True
            else:
                # 三同分组：名字键 + 字节大小 + 时长（整秒）。
                # 时长取整秒比较，是因为容器报告的时长会因起始时间戳差几十毫秒而不同，
                # 严格相等会漏掉真重复；取整后「同名同大小差 30ms」仍算三同。
                by_key: dict[tuple, list[str]] = defaultdict(list)
                for item in videos:
                    meta = result.meta_map.get(item[0])
                    if not meta or not meta.get("dur"):
                        continue               # 时长读不出的不参与，交给通用查重/功能二
                    by_key[(name_key(item[2], ignore_ext), item[1],
                            int(round(meta["dur"])))].append(item[0])

                # 「名字近似」档（need_meta_fuzzy）：名字差了一点（尾部被加工具追加了字符，
                # 如 cumkey.mp4 / cumkeysfm.mp4）时，只要**字节大小和整秒时长仍相同**，
                # 且一方词干是另一方词干的前缀，就并进同一组。
                # 已经在精确同名组里的人不再参与：一个文件只进一个三同组，剪枝才简单。
                # 词干 = 原始文件名去扩展名 + casefold（不看扩展名：改名常连扩展名一起换）。
                approx_groups: list[dict] = []
                if need_meta_fuzzy:
                    pool: dict[tuple, list] = defaultdict(list)   # (大小,时长) -> [(词干, 路径)]
                    for (nk, size, dur), paths in by_key.items():
                        if len(paths) >= 2:
                            continue
                        stem = os.path.splitext(os.path.basename(paths[0]))[0].casefold()
                        pool[(size, dur)].append((stem, paths[0]))
                    for (size, dur), entries in pool.items():
                        if len(entries) < 2:
                            continue
                        stems = [e[0] for e in entries]
                        for idx in fuzzy_name_clusters(stems):
                            paths = sorted(entries[j][1] for j in idx)
                            prefix = min((stems[j] for j in idx), key=len)
                            approx_groups.append({"name": os.path.basename(paths[0]),
                                                  "size": size, "dur": float(dur),
                                                  "paths": paths, "verified": "unchecked",
                                                  "pending": True,
                                                  "approx": prefix})

                # 精确三同组 + 名字近似组（勾选了才有）一起走同一套内容校验
                pending_groups = [
                    {"name": os.path.basename(min(paths)), "size": size, "dur": float(dur),
                     "paths": sorted(paths), "verified": "unchecked", "pending": True}
                    for (nk, size, dur), paths in by_key.items() if len(paths) >= 2
                ]
                pending_groups.extend(approx_groups)
                # 先把「三同候选」整批亮出来（内容校验还没做，标为未校验），
                # 大目录校验成千个文件时用户不用干等；校验完原地改写 verified。
                result.meta_groups = pending_groups
                result.meta_groups.sort(key=lambda g: (-g["size"], g["paths"][0]))
                if pending_groups:
                    result.phase = "功能一：正在校验内容…"
                    emit(f"功能一：已找到 {len(pending_groups)} 组三同候选，正在校验内容…")
                    if partial is not None:
                        result.seconds = time.time() - t0
                        partial(snapshot_result(result))
                t_verify = time.perf_counter()
                for group in pending_groups:
                    if stopped() or gate_wait(stop):
                        result.stopped = True
                        break
                    paths = group["paths"]
                    size = group["size"]
                    # ≤NAME_HASH_LIMIT 才自动校验内容：宁可如实标注「未校验」，
                    # 也不为了几行标注把整套大素材重读一遍。
                    if size <= NAME_HASH_LIMIT and not result.stopped:
                        digests, failed = set(), False
                        for p in paths:
                            if p not in result.hash_map:
                                try:
                                    result.hash_map[p] = read_hash(p, stop=stop,
                                                                  cache=ccache)
                                except ScanAborted:
                                    result.stopped = True
                                    break
                                except OSError:
                                    failed = True
                                    break
                            digests.add(result.hash_map[p])
                        if not failed and not result.stopped and digests:
                            group["verified"] = ("identical" if len(digests) == 1
                                                 else "different")
                    group["pending"] = False
                add_time("meta_verify", t_verify)
                result.meta_groups.sort(key=lambda g: (-g["size"], g["paths"][0]))
                if result.stopped:
                    result.phase = "功能一：已手动停止，结果不完整"
                else:
                    reused_m = len({k.rsplit("|", 3)[0] for k in m_hits})
                    n_ident = sum(1 for g in result.meta_groups
                                  if g["verified"] == "identical")
                    n_diff = sum(1 for g in result.meta_groups
                                 if g["verified"] == "different")
                    result.phase = "功能一完成"
                    n_apx = sum(1 for g in result.meta_groups if g.get("approx"))
                    emit(f"功能一：三同 {len(result.meta_groups)} 组"
                         + (f"（其中名字近似 {n_apx} 组）" if n_apx else "")
                         + f"（内容确认相同 {n_ident} 组、内容不同→建议功能二进一步比对 {n_diff} 组"
                         + (f"，{reused_m:,} 个视频复用缓存元数据" if reused_m else "") + "）")
                    if partial is not None:
                        result.seconds = time.time() - t0
                        partial(snapshot_result(result))
                    if "meta" not in done_phases:
                        done_phases.append("meta")
                    write_ckpt(done_phases)

    # ---------- 第三步：内容完全相同的重复文件（逐字节，所有类型）----------
    if "content" in skip:
        pass                       # 分组已来自存档（inode_map 一并装载）
    elif need_content and not stopped():
        t_content = time.perf_counter()
        size_count = Counter(sz for _, sz, _ in result.files)
        candidates = [f for f in result.files if size_count[f[1]] > 1]  # 只有大小相同的才可能重复
        if candidates:
            emit(f"正在比对 {len(candidates):,} 个大小相同的候选文件…")
            head_groups: dict[tuple[int, str], list[str]] = defaultdict(list)
            for i, (path, size, _n) in enumerate(candidates, 1):
                if stopped() or gate_wait(stop):
                    return bail()
                # 功能一已算过完整哈希的小文件（size ≤ HEAD_LIMIT 时「读头」=「读全文」，
                # 两种哈希相等）直接复用，省一次打开文件。
                digest = result.hash_map.get(path) if size <= HEAD_LIMIT else None
                if digest is None:
                    try:
                        digest = read_hash(path, HEAD_LIMIT, stop)
                    except ScanAborted:
                        return bail()
                    except OSError as exc:
                        result.errors.append(f"{path}: {exc}")
                        continue
                head_groups[(size, digest)].append(path)
                if i % 200 == 0:
                    emit(f"正在比对内容… {i:,}/{len(candidates):,}")

            # 文件头相同的再算完整哈希（更慢，但只对真正可能的重复做）
            final: dict[tuple[int, str], list[str]] = defaultdict(list)
            need_full = sum(len(v) for v in head_groups.values() if len(v) > 1)
            done = 0
            for (size, head), paths in head_groups.items():
                if len(paths) == 1:
                    continue
                if size <= HEAD_LIMIT:           # 小文件读头就等于读全文
                    for p in paths:
                        result.hash_map[p] = head
                        final[(size, head)].append(p)
                    continue
                for p in paths:
                    if stopped() or gate_wait(stop):
                        return bail()
                    # 功能一（三同 ≤50MB）已经算过完整哈希的直接复用，不再重读一遍磁盘。
                    # 走到这里 hash_map 里只可能是「完整哈希」：比文件头还小的文件在上面的
                    # size <= HEAD_LIMIT 分支就处理完了，不会带着头哈希混进这一轮。
                    digest = result.hash_map.get(p)
                    if digest is None:
                        try:
                            digest = read_hash(p, stop=stop, cache=ccache)
                        except ScanAborted:
                            return bail()
                        except OSError as exc:
                            result.errors.append(f"{p}: {exc}")
                            continue
                        result.hash_map[p] = digest
                    final[(size, digest)].append(p)
                    done += 1
                    if done % 50 == 0 and need_full:
                        emit(f"正在校验完整内容… {done:,}/{need_full:,}")

            for (size, _digest), paths in final.items():
                if len(paths) > 1:
                    result.content_groups.append(
                        [(p, size, os.path.basename(p)) for p in paths]
                    )
            # 硬链接检测放在这里、且只对真重复组的成员做：
            #   - DirEntry.stat() 在 Windows 上把 st_nlink / st_ino 一律填 0（Python 的
            #     已知行为），要真值得用 os.stat()；而给每个文件都补一次 os.stat() 会
            #     拖慢大目录遍历（枚举阶段刻意避开了它）。
            #   - 「删了能不能省空间」只对内容重复组有意义，组的成员通常很少。
            for group in result.content_groups:
                for p, _sz, _n in group:
                    try:
                        st = os.stat(p)
                    except OSError:
                        continue
                    if st.st_nlink > 1:          # 同一份数据有多个名字：删一个不释放空间
                        result.inode_map[p] = (st.st_dev, st.st_ino)
            # 顺手记下同名组里可能用到的小文件哈希
            for (size, head), paths in head_groups.items():
                if len(paths) == 1 and size <= HEAD_LIMIT:
                    result.hash_map[paths[0]] = head
        add_time("content", t_content)
        if "content" not in done_phases:
            done_phases.append("content")
        write_ckpt(done_phases)

    # ---------- 第四步：找文件名相同的文件（通用，所有类型）----------
    if "name" in skip:
        pass                       # 分组已来自存档
    elif need_name and not stopped():
        t_name = time.perf_counter()
        emit("正在按文件名分组…")
        by_name: dict[str, list[tuple[str, int, str]]] = defaultdict(list)
        for item in result.files:
            by_name[name_key(item[2], ignore_ext)].append(item)
        for items in by_name.values():
            if len(items) > 1:
                result.name_groups.append(items)

        # 同名组里大小完全一致的，补算内容哈希，用来标注「内容也完全相同」。
        # 但只为几行标注就把整套大文件重读一遍不划算（只查同名的模式下尤其亏），
        # 所以加体积门槛：超限的组不补算，界面上如实标注「未校验内容」——
        # 宁可说清「没查」，也不要让人误以为「没标就是不相等」。
        todo = [p for items in result.name_groups
                if len({sz for _, sz, _ in items}) == 1
                and max(sz for _, sz, _ in items) <= NAME_HASH_LIMIT
                for p, _sz, _n in items if p not in result.hash_map]
        if todo:
            emit(f"正在校验同名文件的内容… 0/{len(todo)}")
            for i, path in enumerate(todo, 1):
                if stopped() or gate_wait(stop):
                    return bail()
                try:
                    result.hash_map[path] = read_hash(path, stop=stop, cache=ccache)
                except ScanAborted:
                    return bail()
                except OSError as exc:
                    result.errors.append(f"{path}: {exc}")
                if i % 50 == 0:
                    emit(f"正在校验同名文件的内容… {i:,}/{len(todo):,}")
        add_time("name", t_name)
        if "name" not in done_phases:
            done_phases.append("name")
        write_ckpt(done_phases)

    # ---------- 第五步：功能二 · 视频内容对比（抽帧 + 感知哈希）----------
    # 「相同视频」始终比对；勾选 contain（合集收录）时同一次扫描顺带滑窗定位
    # 「长合集里收录了哪些小视频」，两类结论一起给出。
    if "similar" in skip:
        result.phase = "功能二完成（沿用存档）"
    elif need_similar and not stopped():
        t_video = time.perf_counter()
        result.phase = "功能二：抽帧比对中…"
        try:
            has_video = any(os.path.splitext(f[2])[1].lower() in VIDEO_EXTS and f[1] >= 1024
                            for f in result.files)
            if not has_video:
                result.video_note = "没有找到视频文件"
            else:
                result.video_groups = scan_similar_videos(
                    result.files,
                    frame_count=video_frames,
                    threshold=video_threshold,
                    duration_tol=video_duration_tol,
                    min_seconds=video_min_seconds,
                    contain=video_contain,
                    dense_interval=video_dense_interval,
                    decode_mode=video_decode_mode,
                    status=emit,
                    stop=stop,
                    stats=result.video_stats,
                )
                if stop is not None and stop.is_set():
                    # 视频阶段被「停止」打断：如实标注结果不完整，
                    # 不要再报「没有发现相似视频」这种误导性的结论
                    result.stopped = True
                elif not result.video_groups:
                    result.video_note = ("没有发现相同视频或合集收录" if video_contain
                                         else "没有发现相似视频")
                else:
                    result.phase = "功能二完成"
        except RuntimeError as exc:
            result.video_note = str(exc)
        except Exception as exc:
            result.video_note = f"相似视频检测失败：{type(exc).__name__}: {exc}"
        add_time("video", t_video)

    result.seconds = time.time() - t0
    # 收尾：没有设置过阶段（只跑通用查重的老路径）、或阶段停在功能二进行中的，
    # 统一落到「扫描完成」；有意义的阶段（功能一完成/功能二完成）保留原值。
    if not result.stopped and (not result.phase
                               or result.phase.startswith("功能二：抽帧")):
        result.phase = "扫描完成"
    t = time.perf_counter()
    save_content_cache(ccache_path, ccache)
    add_time("cache_write", t)
    if not result.stopped:
        # 正常跑完：检查点使命完成，删掉——下次启动不再弹「继续上次扫描」。
        # 被停止的扫描保留检查点（阶段边界写的那几份），供下次断点续扫
        clear_checkpoint()
        # 结果存档：只有正常跑完才覆盖，避免一次中途停止把上一次完整结果顶掉。
        # 写失败只影响「读取缓存」，扫描结果本身照常返回。
        # save_result=False 给 --selftest 用：自检不是用户扫描，不该顶掉上次结果。
        if save_result:
            save_last_result(result)
    return result


# --------------------------------------------------------------------------
# 主题：设计 token、clam 扁平主题装配、结果表列定义
#
# 三条在本机（Tk 8.6.15 / Win11）实测出的约束决定了这套外观的形状，
# 改配色或加控件前先读一遍，否则纸面好看、实现端必然失真：
#   1. 只有 clam/alt/default 吃自定义配色，vista 一律忽略 —— 所以基底换成 clam；
#   2. Treeview 的 tag 不支持逐单元格颜色（-foreground 传按列列表会报 unknown color
#      name），所以「结论」只能整行上色 + 符号/文字双编码；
#   3. 没有圆角/阴影/渐变，也没有 font-feature-settings —— 层级只能靠描边、留白、
#      字重，等宽数字必须换字体族（Cascadia Mono），图标只能用 UI 字体里就有的
#      Unicode 符号（✓ ★ ◇ ? ≡ ⊂），不能用 Segoe Fluent Icons 的私用区字形。
# 每个前景/背景配对的对比度都按 WCAG 实算过，数值标在注释里，改值请复核。
# --------------------------------------------------------------------------
LIGHT = {
    "name": "light",
    "window": "#F4F5F7",        # 应用底色（所有分区卡片所在的场）
    "surface": "#FFFFFF",       # 表格 / 摘要条
    "surface_alt": "#FAFBFC",   # 表头 / 进度槽
    "field": "#FFFFFF",         # 输入框
    "border": "#E2E5EA",        # 装饰性描边、分隔线
    "border_strong": "#8A94A3",  # 控件描边：对白底 3.07:1，满足 WCAG 1.4.11
    "text1": "#111827",         # 17.74:1 AAA
    "text2": "#4B5563",         #  7.56:1 AAA
    "text3": "#5F6B7C",         #  5.41:1（旧值 #6B7280 在 window 底色上只有 4.43，不达标）
    "disabled": "#9AA3AF",
    "accent": "#2563EB",        # 主按钮底：白字 5.17:1
    "accent_hover": "#1D4ED8",
    "link": "#1D4ED8",
    "sel_bg": "#DBEAFE", "sel_text": "#111827",   # 14.54:1
    "hit_bg": "#FEF3C7", "hit_text": "#111827",   # 15.93:1
    "ok": "#15803D", "ok_bg": "#ECFDF5",          #  5.02:1
    "info": "#1D4ED8", "info_bg": "#EFF6FF",
    "warn": "#B45309", "warn_bg": "#FFFBEB",      #  5.02:1
    "danger": "#DC2626", "danger_bg": "#FEF2F2",  #  4.83:1
    "thumb": "#C3CAD4", "thumb_hover": "#A5AEBB",
    "titlebar_dark": False,
}
DARK = {
    "name": "dark",
    "window": "#0F1115",
    "surface": "#171A21",
    "surface_alt": "#1C2028",
    "field": "#12151B",         # 输入框下陷：用明度台阶分担描边的表达任务
    "border": "#2A2F3A",
    "border_strong": "#6B7482",  # 对 surface 3.69:1（合规值，比多数暗色主题偏亮）
    "text1": "#E6EAF2",         # 14.44:1
    "text2": "#A7B0C0",         #  7.97:1
    "text3": "#8A94A6",         #  5.69:1
    "disabled": "#5C6572",
    "accent": "#2563EB",        # 与亮色同值，保持品牌一致；白字 5.17:1
    "accent_hover": "#3B82F6",
    "link": "#7FA9F5",
    "sel_bg": "#1E3A5F", "sel_text": "#E6EAF2",   #  9.54:1
    "hit_bg": "#4A3A0F", "hit_text": "#E6EAF2",   #  9.15:1
    "ok": "#4ADE80", "ok_bg": "#10231A",          #  9.99:1
    "info": "#7FA9F5", "info_bg": "#101A2E",
    "warn": "#FBBF24", "warn_bg": "#2A2109",      # 10.43:1
    "danger": "#F87171", "danger_bg": "#2A1416",  #  6.29:1
    "thumb": "#3D4451", "thumb_hover": "#4F5867",
    "titlebar_dark": True,
}
THEMES = {"light": LIGHT, "dark": DARK}
THEME_MODES = (("跟随系统", "system"), ("亮色", "light"), ("暗色", "dark"))
DENSITY = (("紧凑", 22), ("标准", 26), ("宽松", 30))
DEFAULT_DENSITY = 26
UI_PREFS_FILE = "ui_prefs.json"

# 结果表列模型：显示顺序 == values 元组顺序（Treeview 按位置映射，中途不可重排）。
# 测试用 COL_IDX 取列，不要再写死下标。
COLUMNS = ("verdict", "size", "bytes", "meta", "path")
COL_IDX = {c: i for i, c in enumerate(COLUMNS)}
BLANK_ROW = ("",) * len(COLUMNS)

# 「结论」列的取值：符号 + 文字双编码，颜色只是第三重冗余（TK 不能逐单元格上色，
# 而且色觉障碍用户必须也能读懂）。
V_IDENTICAL = "✓ 逐字节相同"
V_ALSO_SAME = "✓ 内容也完全相同"
V_DIFFERENT = "◇ 内容不同"
V_UNCHECKED = "? 未校验内容"
V_HARDLINK = "≡ 硬链接"
V_KEEP = "★ 建议保留"
V_SAFE = "✓ 可安全删除"
V_JUDGE = "◇ 需人工判断"
V_PERCEPTUAL = "≈ 同内容·不同版本"      # 功能二：感知同一内容，只是分辨率/码率/名字不同
V_CONTAIN = "⊂ 合集收录"
V_CONTAINER = "⊃ 合集"
V_PART = "⊂ 被收录"

# 组行 tag → 行首 3px 色条的图片键（见 ensure_bar_images）
BAR_BY_TAG = {"section": "section", "v_ok": "ok", "v_warn": "warn",
              "v_info": "info", "v_plain": "plain"}

COLUMN_DEFS = {
    "verdict": ("结论", "w"), "size": ("大小", "e"), "bytes": ("字节数", "e"),
    "meta": ("分辨率 · 时长 · 相似度", "w"), "path": ("完整路径", "w"),
}
# 1338px 窗口下不产生横向滚动的分配；只有「完整路径」吸收富余宽度
COLUMN_WIDTHS = {"verdict": 172, "size": 88, "bytes": 104, "meta": 224, "path": 340}
TREE_ROOT_WIDTH = 360
# Treeview 没有单元格内边距：右对齐列的文本会贴着列边界，和下一列的左对齐文本贴死。
# 所以左对齐的三列在显示值前面补一个 gutter —— 只影响显示，复制/导出走的是原始数据。
CELL_INSET = "  "


def row_values(verdict: str = "", size: str = "", bytes_: str = "",
               meta: str = "", path: str = "") -> tuple:
    """按 COLUMNS 顺序拼一行的显示值（顺带补 gutter）。集中一处，免得漏掉。"""
    return (CELL_INSET + verdict if verdict else "", size, bytes_,
            CELL_INSET + meta if meta else "", CELL_INSET + path if path else "")


def heading_label(cid: str, arrow: str = "") -> str:
    """表头要和单元格对齐：左对齐列补同样的左内缩（否则表头比内容靠左 8px，看着就是错位），
    右对齐列在尾部留 gutter（否则「字节数」和下一列表头贴死）。Treeview 没有单元格内边距，
    只能把间隙画进文字里。"""
    text, anchor = COLUMN_DEFS[cid]
    return text + arrow + " " if anchor == "e" else CELL_INSET + text + arrow


def ui_prefs_path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), UI_PREFS_FILE)


def load_ui_prefs() -> dict:
    """读界面偏好（主题模式 / 密度）。读不到或坏了就用默认值，绝不因此启动失败。"""
    try:
        with open(ui_prefs_path(), "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def save_ui_prefs(prefs: dict) -> None:
    try:
        with open(ui_prefs_path(), "w", encoding="utf-8") as fh:
            json.dump(prefs, fh, ensure_ascii=False, indent=1)
    except OSError:
        pass          # 只影响下次启动的默认值，本次照常运行


def system_wants_dark() -> bool:
    """读 Windows 的 AppsUseLightTheme。非 Windows 或读不到一律按亮色。"""
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as key:
            return winreg.QueryValueEx(key, "AppsUseLightTheme")[0] == 0
    except Exception:
        return False


def resolve_dark(mode: str) -> bool:
    return system_wants_dark() if mode == "system" else mode == "dark"


def apply_titlebar(widget, dark: bool) -> None:
    """把系统标题栏染成深色（Tk 管不到标题栏，只能走 DWM）。失败无副作用。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        hwnd = ctypes.windll.user32.GetParent(widget.winfo_id())
        if not hwnd:
            return
        value = ctypes.c_int(1 if dark else 0)
        dwm = ctypes.windll.dwmapi
        # 20 = DWMWA_USE_IMMERSIVE_DARK_MODE（Win10 1809+；更早的 17763 是 19）
        for attr in (20, 19):
            if dwm.DwmSetWindowAttribute(ctypes.c_void_p(hwnd), ctypes.c_int(attr),
                                         ctypes.byref(value), ctypes.sizeof(value)) == 0:
                break
    except Exception:
        pass


def build_fonts(root) -> dict:
    """字族按存在与否回退；Tk 没有 font-feature-settings，等宽数字只能换字体族。"""
    try:
        families = set(tkfont.families(root))
    except tk.TclError:
        families = set()

    def pick(candidates: tuple, size: int, weight="normal"):
        fam = next((c for c in candidates if not families or c in families),
                   candidates[-1])
        return tkfont.Font(root=root, family=fam, size=size, weight=weight)

    ui = ("Microsoft YaHei UI", "Segoe UI", "TkDefaultFont")
    mono = ("Cascadia Mono", "Consolas", "TkFixedFont")
    return {
        "ui": pick(ui, 10), "ui_b": pick(ui, 10, "bold"),
        "sm": pick(ui, 9), "sm_b": pick(ui, 9, "bold"),
        "head": pick(ui, 9, "bold"), "sec": pick(ui, 11, "bold"),
        "h1": pick(ui, 15, "bold"), "sub": pick(ui, 9),
        "mono": pick(mono, 9), "mono_b": pick(mono, 9, "bold"),
        "stat": pick(mono, 17, "bold"),
    }


def paint_check_images(imgs: dict, t: dict, size: int = 16, gap: int = 8) -> None:
    """现画勾选框三帧。clam 自带的对勾在 16px 下看着像个 ✗（「否」的形状），语义正好反了，
    而它是这个界面出现次数最多的控件。未选 = 描边空框；选中 = accent 实底 + 白色对勾；
    禁用 = 灰底灰边，和灰掉的文字配成一套。

    图标与文字之间的间隙**画进图里**（右侧留 gap 像素底色）：element 的 -padding 实测
    撑不出这段距离，框和文字还是会贴死。"""
    wide = size + gap

    def paint(img, fill, edge, mark=None):
        img.put(t["window"], to=(0, 0, wide, size))     # 整条先铺窗口色，右侧就是间隙
        img.put(fill, to=(0, 0, size, size))
        for x in range(size):
            img.put(edge, to=(x, 0, x + 1, 1))
            img.put(edge, to=(x, size - 1, x + 1, size))
        for y in range(size):
            img.put(edge, to=(0, y, 1, y + 1))
            img.put(edge, to=(size - 1, y, size, y + 1))
        if mark:
            for (x0, y0), (x1, y1) in zip([(4, 8), (7, 11), (13, 4)], [(7, 11), (13, 4)]):
                steps = max(abs(x1 - x0), abs(y1 - y0), 1)
                for i in range(steps + 1):
                    x = x0 + (x1 - x0) * i // steps
                    y = y0 + (y1 - y0) * i // steps
                    img.put(mark, to=(max(0, x - 1), max(0, y - 1),
                                      min(size, x + 1), min(size, y + 1)))

    paint(imgs["off"], t["field"], t["border_strong"])
    paint(imgs["on"], t["accent"], t["accent"], "#FFFFFF")
    paint(imgs["dis"], t["surface_alt"], t["border"], t["disabled"])


def ensure_check_element(style, root, t: dict, size: int = 16, gap: int = 8) -> None:
    """把上面几帧挂成一个自定义 indicator element（每个 root 只建一次）。
    缓存挂在 root 上而不是 Style 上：ttk.Style 无参构造会沿用上一个解释器的样式表，
    图片却建在当前解释器里，跨过去就是死图。"""
    wide = size + gap                   # 图标与文字的间隙画进图里（element 的 -padding 撑不出来）
    imgs = getattr(root, "_uix_check", None)
    if imgs is None:
        # 图片和 Style 必须绑同一个解释器：Style 无参构造会沿用上一个 root 的
        # ttk::style，图片却建在当前 root 里，element_create 就报 image doesn't exist。
        imgs = {k: tk.PhotoImage(master=root, width=wide, height=size)
                for k in ("off", "on", "dis")}
        root._uix_check = imgs          # 必须持有引用，否则被 GC 掉图标就空了
        style.element_create("Uix.Check.indicator", "image", imgs["off"].name,
                             ("disabled", imgs["dis"].name),
                             ("selected", imgs["on"].name),
                             border=0, sticky="w", width=wide, height=size)
        # 两处 sticky 都不能带 n/s：image element 被拉高后会把图**纵向平铺成两瓣**。
        # 实测只有 element 与 layout item 都收着（sticky="w"）时才画一份并垂直居中。
        # indicator 也必须是 focus/label 的「兄弟」而不是父节点：当容器时图会铺满整块，
        # 实测结果是一条蓝底把整行文字糊掉。
        style.layout("TCheckbutton", [("Checkbutton.padding", {
            "side": "left", "sticky": "nswe", "children": [
                ("Uix.Check.indicator", {"side": "left", "sticky": "w"}),
                ("Checkbutton.focus", {"side": "left", "sticky": "nswe", "children": [
                    ("Checkbutton.label", {"side": "left", "sticky": "nswe"})]})]})])
    paint_check_images(imgs, t, size, gap)


def ensure_bar_images(root, t: dict) -> dict:
    """v0.4.0：组行 / 分区行左侧 3px 语义色条。

    Treeview 不能逐单元格着色，但行首 image 是合法的：用一张 6×16 的透明图，
    只在左 3px 上色。文字不动、tag 不动、测试钩子一个不碰。
    图片跟勾选框一样挂在 root 上，换主题时原地重画（不能换对象，否则旧行会拿到死图）。
    """
    imgs = getattr(root, "_uix_bars", None)
    if imgs is None:
        imgs = {k: tk.PhotoImage(master=root, width=6, height=16)
                for k in ("section", "ok", "warn", "info", "plain")}
        root._uix_bars = imgs
    colors = {"section": t["accent"], "ok": t["ok"], "warn": t["warn"],
              "info": t["info"], "plain": t["border"]}
    for key, img in imgs.items():
        img.blank()
        img.put(colors[key], to=(0, 0, 3, 16))
    return imgs


def _flat_layouts(style) -> None:
    """重排 element 链，去掉 clam 默认的 3D 凹凸层（border / 双 arrow）。
    配色靠 lightcolor/darkcolor/bordercolor 三色同值来压平成 1px 描边。"""
    style.layout("TButton", [("Button.button", {"sticky": "nswe", "children": [
        ("Button.focus", {"sticky": "nswe", "children": [
            ("Button.padding", {"sticky": "nswe", "children": [
                ("Button.label", {"sticky": "nswe"})]})]})]})])
    style.layout("TEntry", [("Entry.field", {"sticky": "nswe", "children": [
        ("Entry.padding", {"sticky": "nswe", "children": [
            ("Entry.textarea", {"sticky": "nswe"})]})]})])
    # TCombobox 的 layout 也**不改**：把 downarrow 挪进 field 内部后，箭头会画到
    # 边框外面（实测），默认结构才是箭头贴着输入框右侧连成一体。只换色。
    # TSpinbox 保留 clam 的**结构**（一个 null 容器把上下箭头包成右侧一列），只改 sticky：
    # 默认 null 是 sticky=""、箭头是 sticky="e"，于是箭头列又小又缩在中间，不贴边框。
    # 改成 null 撑满高度、两个箭头各占一半并 nswe，才和输入框上下边齐平。
    # （把两个箭头拆成 field 的直接子元素是错的：它们会被各自钉到对角，中间空一大截。）
    style.layout("TSpinbox", [("Spinbox.field", {"side": "top", "sticky": "nswe", "children": [
        ("null", {"side": "right", "sticky": "ns", "children": [
            ("Spinbox.uparrow", {"side": "top", "sticky": "nswe"}),
            ("Spinbox.downarrow", {"side": "bottom", "sticky": "nswe"})]}),
        ("Spinbox.padding", {"sticky": "nswe", "children": [
            ("Spinbox.textarea", {"sticky": "nswe"})]})]})])
    style.layout("Treeview", [("Treeview.field", {"children": [
        ("Treeview.border", {"children": [
            ("Treeview.treearea", {"sticky": "nswe"})]})]})])
    # 滚动条去掉上下箭头，只留一条可拖的 thumb
    style.layout("Vertical.TScrollbar", [("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [
        ("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]})])
    style.layout("Horizontal.TScrollbar", [("Horizontal.Scrollbar.trough", {"sticky": "we", "children": [
        ("Horizontal.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]})])
    style.layout("Horizontal.TProgressbar", [("Horizontal.Progressbar.trough", {"sticky": "we", "children": [
        ("Horizontal.Progressbar.pbar", {"sticky": "we"})]})])


def apply_theme(style, root, t: dict, fnt: dict, rowheight: int) -> None:
    """把 token 灌进 ttk。基底必须是 clam：vista 下这些自定义色一律不生效。"""
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass
    _flat_layouts(style)

    edge, fill = t["border_strong"], t["window"]
    style.configure(".", font=fnt["ui"], background=fill, foreground=t["text1"],
                    fieldbackground=t["field"], bordercolor=edge, lightcolor=edge,
                    darkcolor=edge, troughcolor=t["surface_alt"], focuscolor=t["accent"],
                    relief="flat", borderwidth=1)
    style.configure("TFrame", background=fill)
    style.configure("TLabel", background=fill, foreground=t["text1"])
    style.configure("Muted.TLabel", background=fill, foreground=t["text3"], font=fnt["sm"])
    style.configure("Warn.TLabel", background=fill, foreground=t["warn"], font=fnt["sm"])
    style.configure("Ok.TLabel", background=fill, foreground=t["ok"], font=fnt["sm"])
    style.configure("Head.TLabel", background=fill, foreground=t["text1"], font=fnt["ui_b"])
    style.configure("Pct.TLabel", background=fill, foreground=t["text2"], font=fnt["mono_b"])
    # v0.4.0：选项卡标题（层级只靠字重，Tk 没有圆角与阴影）。
    # 页头 H1 / 副标题用经典 tk.Label 并在 _repaint 里显式刷色，避免换主题残留亮底。
    style.configure("Card.TLabelframe", background=fill, bordercolor=t["border"],
                    lightcolor=t["border"], darkcolor=t["border"], borderwidth=1)
    style.configure("Card.TLabelframe.Label", background=fill, foreground=t["text1"],
                    font=fnt["sec"])

    # —— 按钮三层：主（accent 实底）/ 次（描边）/ 危险（红实底）——
    style.configure("TButton", font=fnt["ui"], padding=(12, 5), borderwidth=1,
                    background=t["surface"], foreground=t["text1"],
                    bordercolor=edge, lightcolor=edge, darkcolor=edge)
    style.map("TButton",
              background=[("disabled", t["surface_alt"]), ("pressed", t["sel_bg"]),
                          ("active", t["surface_alt"])],
              foreground=[("disabled", t["disabled"])],
              bordercolor=[("disabled", t["border"])],
              lightcolor=[("disabled", t["border"])],
              darkcolor=[("disabled", t["border"])])

    def solid(suffix: str, bg: str, hover: str, fg: str = "#FFFFFF"):
        name = f"{suffix}.TButton"
        style.configure(name, background=bg, foreground=fg, bordercolor=bg,
                        lightcolor=bg, darkcolor=bg, padding=(14, 5), font=fnt["ui_b"])
        style.map(name,
                  background=[("disabled", t["surface_alt"]), ("pressed", hover),
                              ("active", hover)],
                  foreground=[("disabled", t["disabled"])],
                  bordercolor=[("disabled", t["border"])],
                  lightcolor=[("disabled", t["border"])],
                  darkcolor=[("disabled", t["border"])])

    solid("Accent", t["accent"], t["accent_hover"])
    solid("Danger", t["danger"], t["danger"])
    # v0.4.0：破坏性动作降为「红描边 + 红字」，页面唯一的高饱和填充留给主按钮
    style.configure("DangerOutline.TButton", font=fnt["ui_b"], padding=(14, 5),
                    background=t["surface"], foreground=t["danger"],
                    bordercolor=t["danger"], lightcolor=t["danger"], darkcolor=t["danger"],
                    borderwidth=1)
    style.map("DangerOutline.TButton",
              background=[("disabled", t["surface_alt"]), ("active", t["danger_bg"]),
                          ("pressed", t["danger_bg"])],
              foreground=[("disabled", t["disabled"])],
              bordercolor=[("disabled", t["border"])],
              lightcolor=[("disabled", t["border"])],
              darkcolor=[("disabled", t["border"])])
    # 工具条 5 个按钮要全部常驻且不把窗口撑破：小一号的字与内距，层级仍是次按钮
    style.configure("Tool.TButton", font=fnt["sm"], padding=(8, 4),
                    background=t["surface"], foreground=t["text1"],
                    bordercolor=edge, lightcolor=edge, darkcolor=edge)
    style.map("Tool.TButton",
              background=[("disabled", t["surface_alt"]), ("pressed", t["sel_bg"]),
                          ("active", t["surface_alt"])],
              foreground=[("disabled", t["disabled"])])
    style.configure("Ghost.TButton", background=fill, foreground=t["text2"],
                    bordercolor=fill, lightcolor=fill, darkcolor=fill, borderwidth=0)
    style.map("Ghost.TButton", background=[("active", t["surface_alt"]), ("pressed", t["sel_bg"])],
              bordercolor=[("active", t["surface_alt"])],
              lightcolor=[("active", t["surface_alt"])],
              darkcolor=[("active", t["surface_alt"])],
              foreground=[("disabled", t["disabled"])])

    ensure_check_element(style, root, t)
    style.configure("TCheckbutton", background=fill, foreground=t["text1"], font=fnt["ui"],
                    padding=(2, 3))
    style.map("TCheckbutton", background=[("active", fill)],
              foreground=[("disabled", t["disabled"])])
    style.configure("Sub.TCheckbutton", indent=24)

    style.configure("TRadiobutton", background=fill, foreground=t["text1"], font=fnt["ui"])
    style.configure("TLabelframe", background=fill, bordercolor=t["border"],
                    lightcolor=t["border"], darkcolor=t["border"], borderwidth=1)
    style.configure("TLabelframe.Label", background=fill, foreground=t["text2"],
                    font=fnt["sm_b"])
    style.configure("TSeparator", background=t["border"])
    style.configure("TSizegrip", background=fill)

    style.configure("TNotebook", background=fill, bordercolor=t["border"], borderwidth=1)
    style.configure("TNotebook.Tab", font=fnt["ui"], padding=(14, 6), borderwidth=1,
                    background=t["surface_alt"], foreground=t["text2"],
                    bordercolor=t["border"], lightcolor=t["surface_alt"],
                    darkcolor=t["border"])
    style.map("TNotebook.Tab",
              background=[("selected", t["surface"])],
              foreground=[("selected", t["text1"])],
              lightcolor=[("selected", t["surface"])],
              expand=[("selected", (1, 1, 1, 0))])

    style.configure("TEntry", font=fnt["ui"], padding=(6, 4), borderwidth=1,
                    fieldbackground=t["field"], background=t["field"], foreground=t["text1"],
                    insertcolor=t["text1"], bordercolor=edge, lightcolor=edge,
                    darkcolor=edge, focuscolor=t["accent"])
    style.map("TEntry",
              bordercolor=[("focus", t["accent"])], lightcolor=[("focus", t["accent"])],
              darkcolor=[("focus", t["accent"])], fieldbackground=[("disabled", t["surface_alt"])],
              foreground=[("disabled", t["disabled"])])

    style.configure("TCombobox", font=fnt["ui"], padding=(6, 4), arrowsize=16,
                    fieldbackground=t["field"], background=t["field"], foreground=t["text1"],
                    arrowcolor=t["text2"], bordercolor=edge, lightcolor=edge, darkcolor=edge)
    style.map("TCombobox",
              fieldbackground=[("readonly", t["field"]), ("disabled", t["surface_alt"])],
              selectbackground=[("readonly", t["field"])],
              selectforeground=[("readonly", t["text1"])],
              arrowcolor=[("disabled", t["disabled"]), ("active", t["link"])])

    style.configure("TSpinbox", font=fnt["mono"], padding=(4, 3), arrowsize=16,
                    fieldbackground=t["field"], background=t["field"], foreground=t["text1"],
                    arrowcolor=t["text2"], bordercolor=edge, lightcolor=edge, darkcolor=edge)
    style.map("TSpinbox",
              arrowcolor=[("active", t["link"])],
              fieldbackground=[("readonly", t["field"])])

    style.configure("Horizontal.TProgressbar", thickness=8, borderwidth=1,
                    troughcolor=t["surface_alt"], background=t["accent"],
                    bordercolor=t["border"], lightcolor=t["accent"], darkcolor=t["accent"],
                    troughrelief="flat")
    style.configure("Vertical.TScrollbar", width=12, borderwidth=0,
                    troughcolor=fill, background=t["thumb"], bordercolor=fill,
                    lightcolor=t["thumb"], darkcolor=t["thumb"], arrowsize=0)
    style.configure("Horizontal.TScrollbar", height=12, borderwidth=0,
                    troughcolor=fill, background=t["thumb"], bordercolor=fill,
                    lightcolor=t["thumb"], darkcolor=t["thumb"], arrowsize=0)
    for orient in ("Vertical", "Horizontal"):
        style.map(f"{orient}.TScrollbar",
                  background=[("active", t["thumb_hover"]), ("disabled", fill)],
                  lightcolor=[("active", t["thumb_hover"]), ("disabled", fill)],
                  darkcolor=[("active", t["thumb_hover"]), ("disabled", fill)])

    # —— 结果表：行分隔线取代斑马纹（Tk 8.6.10+ 才有 rowseparators）——
    style.configure("Treeview", font=fnt["ui"], rowheight=rowheight, indent=22,
                    background=t["surface"], fieldbackground=t["surface"],
                    foreground=t["text1"], bordercolor=t["border"],
                    lightcolor=t["border"], darkcolor=t["border"],
                    rowseparators=t["border"], borderwidth=1)
    style.map("Treeview",
              background=[("selected", t["sel_bg"])],
              foreground=[("selected", t["sel_text"])])
    style.configure("Treeview.Heading", font=fnt["head"], padding=(8, 8), borderwidth=1,
                    relief="flat", background=t["surface_alt"], foreground=t["text2"],
                    bordercolor=t["border_strong"], lightcolor=t["border_strong"],
                    darkcolor=t["border_strong"])
    style.map("Treeview.Heading",
              background=[("active", t["sel_bg"])],
              foreground=[("active", t["link"])],
              lightcolor=[("active", t["sel_bg"])], darkcolor=[("active", t["sel_bg"])])

    root.configure(bg=fill)
    try:
        root.option_add("*TCombobox*Listbox*Background", t["surface"])
        root.option_add("*TCombobox*Listbox*Foreground", t["text1"])
        root.option_add("*TCombobox*Listbox*selectBackground", t["sel_bg"])
        root.option_add("*TCombobox*Listbox*selectForeground", t["sel_text"])
    except tk.TclError:
        pass


def style_popdown(combobox, t: dict) -> None:
    """Combobox 的下拉是首次点开才建的 tk.Listbox，option_add 够不到，只能事后染色。"""
    try:
        path = f"{combobox._w}.popdown"
        combo = combobox.tk.call("winfo", "children", path)
        if not combo:
            return
        for child in str(combo).split():
            try:
                lb = combobox.tk.call("winfo", "children", f"{path}.{child}")
            except tk.TclError:
                continue
            for name in str(lb).split():
                try:
                    combobox.tk.call(f"{path}.{child}.{name}", "configure",
                                     "-background", t["surface"], "-foreground", t["text1"],
                                     "-selectbackground", t["sel_bg"],
                                     "-selectforeground", t["sel_text"],
                                     "-highlightbackground", t["border_strong"])
                except tk.TclError:
                    pass
    except tk.TclError:
        pass


# --------------------------------------------------------------------------
# 结果表：路径中段省略
# --------------------------------------------------------------------------
def middle_ellipsis(text: str, font, max_px: int, tail_ratio: float = 0.55) -> str:
    """按像素把中间裁掉，保头保尾（尾部是文件名，最该看清）。
    二分查找保留字符数，一次 measure 都不浪费在长路径的逐字符试探上。"""
    if not text or max_px <= 8 or font.measure(text) <= max_px:
        return text
    n = len(text)
    lo, hi = 1, n - 1
    best = "…"
    while lo <= hi:
        mid = (lo + hi) // 2
        keep_tail = max(1, int(mid * tail_ratio))
        keep_head = max(1, mid - keep_tail)
        cand = text[:keep_head] + "…" + text[n - keep_tail:]
        if font.measure(cand) <= max_px:
            best = cand
            lo = mid + 1
        else:
            hi = mid - 1
    return best


# --------------------------------------------------------------------------
# 图形界面
# --------------------------------------------------------------------------
class App:
    def __init__(self, master: tk.Tk | None = None) -> None:
        self.root = master or tk.Tk()
        self.root.title(APP_TITLE)
        self.root.geometry("1320x990")   # v0.4.0：页头 + KPI 概览卡各占一行
        self.root.minsize(980, 720)

        self.queue: queue.Queue = queue.Queue()
        self.gate = ScanGate()          # 停止 + 暂停的统一闸门（duck-type 兼容 Event）
        self.worker: threading.Thread | None = None
        self.menu_item = None
        self.result: ScanResult | None = None
        self.lazy_note = ""                                # 结果集折叠时的提示（拼进摘要）
        self.group_meta: dict[str, tuple[str, int]] = {}   # tree item -> (类型, 组号)
        self._lazy_nodes: dict = {}      # tree item -> 「插入该组文件行」的函数
        self._lazy_paths: dict = {}      # tree item -> 该组路径集合（重绘后恢复选中用）
        self._full_path: dict = {}       # tree item -> 未省略的完整路径（只显示时裁）
        self._group_safe: dict = {}      # 组节点 -> 该组「可安全删除」的副本路径
        self._note: dict = {}            # 行节点 -> 补充说明（悬停提示用，如合集收录位置）
        self._zebra = 0                  # 斑马纹按全表文件行序号取模（组内取模会跨组错乱）
        self._tip = None                 # 悬停提示的 Toplevel
        self._tip_node = ""
        self._tip_job = None
        self._cache_win = None           # 「读取缓存」弹窗（刷新时关旧开新）
        self._cache_paths: tuple = (None, None)   # 弹窗当前看哪对缓存文件（刷新用）
        self._ellipsize_job = None       # 列宽变化后重算省略的去抖句柄

        # 界面偏好：主题模式与密度存 ui_prefs.json，坏了/没有就走默认
        prefs = load_ui_prefs()
        self.theme_mode = prefs.get("theme") if prefs.get("theme") in ("system", "light",
                                                                       "dark") else "system"
        try:
            self.rowheight = int(prefs.get("density", DEFAULT_DENSITY))
        except (TypeError, ValueError):
            self.rowheight = DEFAULT_DENSITY
        self.style = ttk.Style(self.root)   # 必须显式传 root：无参的 Style() 会绑到上一个解释器

        self.fnt = build_fonts(self.root)
        self.t = DARK if resolve_dark(self.theme_mode) else LIGHT

        self.folder_var = tk.StringVar()
        self.sub_var = tk.BooleanVar(value=True)
        self.skip_empty_var = tk.BooleanVar(value=True)
        self.ignore_ext_var = tk.BooleanVar(value=False)
        self.min_kb_var = tk.StringVar(value="0")
        self.sort_var = tk.StringVar(value="大小降序（大 → 小）")
        self.status_var = tk.StringVar(value="请选择要扫描的文件夹")
        # 通用查重（所有文件类型）：内容相同 / 文件名相同
        self.dup_var = tk.BooleanVar(value=True)
        self.name_var = tk.BooleanVar(value=True)
        # 功能一 / 功能二：默认全开，勾选「合集收录」后功能二顺带做包含定位
        self.meta_var = tk.BooleanVar(value=True)
        # 「名字近似」放宽档默认关：精确同名才是三同的口径，这一档按需求可选
        self.meta_fuzzy_var = tk.BooleanVar(value=False)
        self.similar_var = tk.BooleanVar(value=True)
        self.frames_var = tk.StringVar(value=str(DEFAULT_FRAMES))
        self.dist_var = tk.StringVar(value=str(int(DEFAULT_DIST)))
        self.dtol_var = tk.StringVar(value=str(int(DEFAULT_DURATION_TOL * 100)))
        self.vmin_var = tk.StringVar(value=str(int(DEFAULT_MIN_SECONDS)))
        self.dense_var = tk.BooleanVar(value=False)
        self.dense_interval_var = tk.StringVar(value="2")
        # 解码方式：auto / gpu / cpu（见 wants_gpu、route_bytes_for）
        self.decode_var = tk.StringVar(value=DECODE_MODES[0][0])
        # 外观：主题模式与表格密度（存进 ui_prefs.json，见 save_ui_prefs）
        self.theme_var = tk.StringVar(
            value=next(text for text, code in THEME_MODES if code == self.theme_mode))
        self.density_var = tk.StringVar(
            value=next((text for text, px in DENSITY if px == self.rowheight), "标准"))

        self._build_ui()

        # 没有 OpenCV 就禁用功能一/功能二（它们都要读视频容器），通用查重照常
        self.cv2_available = load_cv2() is not None
        if not self.cv2_available:
            for chk in (self.meta_chk, self.meta_fuzzy_chk, self.similar_chk, self.dense_chk):
                chk.configure(state="disabled")
            self.meta_var.set(False)
            self.meta_fuzzy_var.set(False)
            self.similar_var.set(False)
            self.dense_var.set(False)
            self.status_var.set("提示：未检测到 OpenCV（cv2），功能一「名字+大小+时长 三同」与"
                                "功能二「视频内容对比」已禁用；内容查重与同名分组不受影响。"
                                "装上后重启即可启用：pip install opencv-python")

        self._closing = False                  # 关窗收尾中：等 worker 落盘后再退
        self._close_deadline = 0.0
        self._resume_ckpt: dict | None = None  # 当前可用的断点续扫存档
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(100, self._poll_queue)
        self._offer_resume()          # 有未完成的扫描存档就显示继续/丢弃横幅

    # ---------------- 界面搭建 ----------------
    def _build_ui(self) -> None:
        """外观：clam 扁平主题 + 分区卡片式布局。只动表现层，
        所有被测钩子（tree / status_var / group_meta / _lazy_nodes / 各 *_chk、*_var、
        btn_start / btn_stop / progress / decode_box / ffmpeg_hint）保持原名不变。"""
        self._theme_now(repaint=False)
        style = self.style
        base, small = self.fnt["ui"], self.fnt["sm"]

        # 卡片分区靠 Labelframe 的描边与标题；卡片内部与窗口同色，
        # 这样里面的 Label/Checkbutton 不必逐个指定 background 也不会花屏。
        style.configure("TLabelframe", padding=(14, 10))

        # v0.4.0：页面左右安全边距 24px = wrap(16) + 各区(8)，统一 8px 栅格
        wrap = ttk.Frame(self.root)
        wrap.pack(fill="both", expand=True, padx=16, pady=(0, 0))

        # ===== 页头：H1 + 副标题 + 全局外观（与扫描动作彻底分离） =====
        head = ttk.Frame(wrap)
        head.pack(fill="x", padx=8, pady=(10, 8))
        hleft = ttk.Frame(head)
        hleft.pack(side="left")
        self.head_title = tk.Label(hleft, text="重复文件查找", font=self.fnt["h1"],
                                   bg=self.t["window"], fg=self.t["text1"], anchor="w")
        self.head_title.pack(fill="x")
        self.head_sub = tk.Label(
            hleft,
            text="比对视频与文件，标出可安全清理的副本 · 未校验的结论会如实标注",
            font=self.fnt["sub"], bg=self.t["window"], fg=self.t["text3"], anchor="w")
        self.head_sub.pack(fill="x", pady=(2, 0))
        # 右侧用一个 side=left 的子 Frame，保证「密度 · 主题 · 帮助」顺序可控
        hright = ttk.Frame(head)
        hright.pack(side="right")
        ttk.Label(hright, text="密度", style="Muted.TLabel").pack(side="left", padx=(0, 5))
        self.density_box = ttk.Combobox(hright, textvariable=self.density_var, width=6,
                                        state="readonly", values=[x for x, _ in DENSITY])
        self.density_box.pack(side="left", padx=(0, 12))
        self.density_box.bind("<<ComboboxSelected>>", self._on_density)
        ttk.Label(hright, text="主题", style="Muted.TLabel").pack(side="left", padx=(0, 5))
        self.theme_box = ttk.Combobox(hright, textvariable=self.theme_var, width=10,
                                      state="readonly", values=[x for x, _ in THEME_MODES])
        self.theme_box.pack(side="left", padx=(0, 12))
        self.theme_box.bind("<<ComboboxSelected>>", self._on_theme_mode)
        ttk.Separator(hright, orient="vertical").pack(side="left", fill="y", padx=(0, 8))
        ttk.Button(hright, text="? 使用帮助", style="Ghost.TButton",
                   command=self._show_help).pack(side="left")
        ttk.Separator(wrap, orient="horizontal").pack(fill="x", padx=8)

        # ===== 扫描操作条：只放扫描动作，路径框吃掉全部剩余宽度 =====
        top = ttk.Frame(wrap)
        top.pack(fill="x", padx=8, pady=(8, 6))
        ttk.Label(top, text="扫描目录", style="Muted.TLabel").pack(side="left", padx=(0, 8))
        entry = ttk.Entry(top, textvariable=self.folder_var, font=base)
        entry.pack(side="left", fill="x", expand=True, padx=(0, 10))
        ttk.Button(top, text="选择文件夹…", command=self.choose_folder).pack(side="left", padx=(0, 6))
        ttk.Separator(top, orient="vertical").pack(side="left", fill="y", padx=(0, 12))
        self.btn_start = ttk.Button(top, text="开始扫描", command=self.start_scan,
                                    style="Accent.TButton")
        self.btn_start.pack(side="left", padx=(0, 6))
        self.btn_pause = ttk.Button(top, text="暂停", command=self.toggle_pause,
                                    state="disabled")
        self.btn_pause.pack(side="left", padx=(0, 6))
        self.btn_stop = ttk.Button(top, text="停止", command=self.stop_scan, state="disabled")
        self.btn_stop.pack(side="left")

        # ===== 断点续扫横幅：启动时检测到未完成扫描才显示（默认不 pack） =====
        self.resume_bar = ttk.Frame(wrap)
        self.resume_label = ttk.Label(self.resume_bar, text="", style="Muted.TLabel")
        self.resume_label.pack(side="left", fill="x", expand=True)
        ttk.Button(self.resume_bar, text="继续上次扫描",
                   command=self._resume_scan).pack(side="right")
        ttk.Button(self.resume_bar, text="丢弃",
                   command=self._discard_checkpoint).pack(side="right", padx=(0, 6))

        # ===== 选项区：三个功能块各一张卡片，横向排布 =====
        opts = ttk.Frame(wrap)
        self.opts_frame = opts
        opts.pack(fill="x", padx=8, pady=(0, 10))
        opts.columnconfigure(1, weight=1)
        opts.columnconfigure(2, weight=2)

        # —— 卡片 1：扫描范围 ——
        scope = ttk.LabelFrame(opts, text="扫描范围", style="Card.TLabelframe")
        scope.grid(row=0, column=0, sticky="n", padx=(0, 16), pady=0)
        self.dup_chk = ttk.Checkbutton(scope, text="内容相同（重复文件，所有类型）",
                                       variable=self.dup_var)
        self.dup_chk.grid(row=0, column=0, sticky="w", padx=8, pady=(4, 1))
        self.name_chk = ttk.Checkbutton(scope, text="文件名相同（所有类型）",
                                        variable=self.name_var)
        self.name_chk.grid(row=1, column=0, sticky="w", padx=8, pady=1)
        ttk.Checkbutton(scope, text="包含子文件夹", variable=self.sub_var).grid(
            row=2, column=0, sticky="w", padx=8, pady=1)
        ttk.Checkbutton(scope, text="忽略空文件", variable=self.skip_empty_var).grid(
            row=3, column=0, sticky="w", padx=8, pady=1)
        ttk.Checkbutton(scope, text="同名比较忽略扩展名", variable=self.ignore_ext_var).grid(
            row=4, column=0, sticky="w", padx=8, pady=(1, 2))
        mkf = ttk.Frame(scope)
        mkf.grid(row=5, column=0, sticky="w", padx=8, pady=(1, 4))
        ttk.Label(mkf, text="最小文件(KB)", style="Muted.TLabel").pack(side="left", padx=(0, 6))
        ttk.Entry(mkf, textvariable=self.min_kb_var, width=8, justify="center").pack(side="left")

        # —— 卡片 2：功能一 + 功能二 开关 ——
        feats = ttk.LabelFrame(opts, text="视频比对", style="Card.TLabelframe")
        feats.grid(row=0, column=1, sticky="new", padx=(0, 16))
        self.meta_chk = ttk.Checkbutton(
            feats, variable=self.meta_var,
            text="功能一：名字+大小+时长 三同（只读容器，秒级先显示）",
        )
        self.meta_chk.grid(row=0, column=0, sticky="w", padx=8, pady=(4, 1))
        self.meta_fuzzy_chk = ttk.Checkbutton(
            feats, variable=self.meta_fuzzy_var,
            text="允许名字差一点（前缀相同，如 cumkey / cumkeysfm）",
        )
        self.meta_fuzzy_chk.grid(row=1, column=0, sticky="w", padx=(28, 8), pady=1)
        ttk.Label(feats, text="仍要求同大小 + 同时长；\n组内 ≤50MB 自动校验内容，超限标注「未校验」",
                  style="Muted.TLabel", justify="left").grid(
            row=2, column=0, sticky="w", padx=(28, 8), pady=(0, 4))
        ttk.Separator(feats, orient="horizontal").grid(row=3, column=0, sticky="ew", padx=8, pady=4)
        self.similar_chk = ttk.Checkbutton(
            feats, variable=self.similar_var,
            text="功能二：视频内容对比（揪出相同视频 / 不同版本）",
        )
        self.similar_chk.grid(row=4, column=0, sticky="w", padx=8, pady=(1, 1))
        self.dense_chk = ttk.Checkbutton(
            feats, variable=self.dense_var,
            text="含合集收录（从长合集里揪小视频，较慢）",
        )
        self.dense_chk.grid(row=5, column=0, sticky="w", padx=(28, 8), pady=1)

        # —— 卡片 3：比对参数。6 项全部常驻、分两组双列，不折叠不隐藏 ——
        params = ttk.LabelFrame(opts, text="比对参数（功能二）", style="Card.TLabelframe")
        params.grid(row=0, column=2, sticky="new")
        ttk.Label(params,
                  text="整片比对　范围：抽帧 4~48 · 距离 0~32 · 容差 1~50%",
                  style="Muted.TLabel").grid(row=0, column=0, sticky="w",
                                            padx=8, pady=(2, 6))
        basic = ttk.Frame(params)
        basic.grid(row=1, column=0, sticky="w", padx=8)
        basic_specs = (
            ("抽帧数", self.frames_var, 4, 48),
            ("汉明距离 ≤", self.dist_var, 0, 32),
            ("时长容差 %", self.dtol_var, 1, 50),
            ("跳过短于(秒)", self.vmin_var, 0, 600),
        )
        for i, (text, var, lo, hi) in enumerate(basic_specs):
            r, c = divmod(i, 2)
            ttk.Label(basic, text=text, style="Muted.TLabel").grid(
                row=r, column=c * 2, sticky="w", padx=(0, 6), pady=3)
            ttk.Spinbox(basic, from_=lo, to=hi, width=5, textvariable=var,
                        justify="center").grid(row=r, column=c * 2 + 1,
                                              sticky="w", padx=(0, 16), pady=3)
        ttk.Separator(params, orient="horizontal").grid(
            row=2, column=0, sticky="ew", padx=8, pady=(8, 6))
        ttk.Label(params, text="合集收录　勾选「含合集收录」后生效",
                  style="Muted.TLabel").grid(row=3, column=0, sticky="w",
                                            padx=8, pady=(0, 6))
        dense = ttk.Frame(params)
        dense.grid(row=4, column=0, sticky="w", padx=8)
        ttk.Label(dense, text="抽帧间隔(秒)", style="Muted.TLabel").grid(
            row=0, column=0, sticky="w", padx=(0, 6))
        ttk.Spinbox(dense, from_=1, to=10, width=5,
                    textvariable=self.dense_interval_var,
                    justify="center").grid(row=0, column=1, sticky="w", padx=(0, 16))
        ttk.Label(dense, text="逐帧解码", style="Muted.TLabel").grid(
            row=0, column=2, sticky="w", padx=(0, 6))
        self.decode_box = ttk.Combobox(dense, textvariable=self.decode_var,
                                       width=self._fit_combo_width(
                                           [label for label, _ in DECODE_MODES]),
                                       state="readonly",
                                       values=[label for label, _ in DECODE_MODES])
        self.decode_box.grid(row=0, column=3, sticky="w")
        self.decode_box.bind("<<ComboboxSelected>>", lambda _e: self._update_decode_hint())
        self.decode_hint = ttk.Label(params, text="", style="Muted.TLabel", justify="left")
        self.decode_hint.grid(row=5, column=0, sticky="w", padx=8, pady=(8, 0))
        self._update_decode_hint()
        self.ffmpeg_hint = ttk.Label(params, text="", style="Muted.TLabel", justify="left",
                                     wraplength=460)
        self.ffmpeg_hint.grid(row=6, column=0, sticky="w", padx=8, pady=(0, 2))
        ff = find_ffmpeg()
        self.ffmpeg_ok = bool(ff)
        self._update_ffmpeg_hint()

        # ===== 结果区：KPI 概览卡 + 工具条 + 表格 =====
        mid = ttk.Frame(wrap)
        mid.pack(fill="both", expand=True, padx=8, pady=(0, 6))
        mid.columnconfigure(0, weight=1)
        mid.rowconfigure(2, weight=1)

        # —— 三张概览卡：「可释放」是全页唯一视觉焦点，口径直接写在卡内 ——
        self.summary_bar = tk.Frame(mid, highlightthickness=0)
        self.summary_bar.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        for col, weight in enumerate((1, 1, 1, 2)):
            self.summary_bar.columnconfigure(col, weight=weight, uniform="kpi")
        t0 = self.t
        self.kpi_frames, self.kpi_notes = [], []
        self.stat_widgets = []
        kpi_specs = (
            ("free", "可释放", "仅逐字节相同组多出的体积",
             "只统计「内容完全相同」的重复文件里，每组保留一份之后多出来的体积；"
             "功能一与功能二的组不计入"),
            ("groups", "结果组", "四个功能合计", "四个功能加起来的分组总数"),
            ("pending", "待确认组（功能一）", "未校验 / 内容不同，需人工看",
             "功能一里结论是「未校验内容」或「内容不同」的组数 —— 这些不能只留一个，"
             "得人工看"),
        )
        for col, (key, caption, short, tip) in enumerate(kpi_specs):
            card = tk.Frame(self.summary_bar, highlightthickness=1,
                            highlightbackground=t0["border"], bg=t0["surface"])
            card.grid(row=0, column=col, sticky="nsew", padx=(0, 8))
            cap = tk.Label(card, text=caption, font=self.fnt["sm"], anchor="w",
                           bg=t0["surface"], fg=t0["text3"])
            cap.pack(fill="x", padx=12, pady=(6, 0))
            lab = tk.Label(card, text="—", font=self.fnt["stat"], anchor="w",
                           bg=t0["surface"], fg=t0["text1"])
            lab.pack(fill="x", padx=12)
            note = tk.Label(card, text=short, font=self.fnt["sm"], anchor="w",
                            bg=t0["surface"], fg=t0["text3"], justify="left",
                            wraplength=180)
            note.pack(fill="x", padx=12, pady=(0, 6))
            for w in (lab, cap, note):   # 完整口径仍可悬停查看
                w.bind("<Enter>", lambda e, txt=tip: self._show_text_tip(
                    txt, e.x_root, e.y_root))
                w.bind("<Leave>", self._hide_tip)
            self.kpi_frames.append(card)
            self.kpi_notes.append(note)
            self.stat_widgets.append((key, lab, cap, tip))
        self.stat_free, self.stat_groups, self.stat_pending = (
            (w[1], w[2]) for w in self.stat_widgets)

        # —— 操作面板：选中情况 + 两个动作，危险按钮改红描边 ——
        act = tk.Frame(self.summary_bar, highlightthickness=1,
                       highlightbackground=t0["border"], bg=t0["surface"])
        act.grid(row=0, column=3, sticky="nsew")
        self.kpi_frames.append(act)
        self.sel_var = tk.StringVar(value="")
        self.sel_label = tk.Label(act, textvariable=self.sel_var,
                                  font=self.fnt["sm"], anchor="w",
                                  bg=t0["surface"], fg=t0["text3"])
        self.sel_label.pack(fill="x", padx=12, pady=(10, 6))
        self.act_btns = tk.Frame(act, bg=t0["surface"])
        self.act_btns.pack(fill="x", padx=12, pady=(0, 10))
        self.btn_keep = ttk.Button(self.act_btns, text="选中可安全删除的副本",
                                   command=self.select_deletable_copies)
        self.btn_keep.pack(side="left")
        self.btn_del = ttk.Button(self.act_btns, text="移入回收站",
                                  style="DangerOutline.TButton", command=self.menu_delete)
        self.btn_del.pack(side="right")

        toolbar = ttk.Frame(mid)
        toolbar.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(0, 6))
        ttk.Label(toolbar, text="结果内查找", style="Muted.TLabel").pack(side="left", padx=(0, 6))
        self.filter_var = tk.StringVar()
        self.filter_entry = ttk.Entry(toolbar, textvariable=self.filter_var, width=20)
        self.filter_entry.pack(side="left")
        self.filter_entry.bind("<KeyRelease>", lambda _e: self.apply_filter())
        self.filter_entry.bind("<Escape>", lambda _e: (self.filter_var.set(""),
                                                        self.apply_filter()))
        ttk.Label(toolbar, text="排序", style="Muted.TLabel").pack(side="left", padx=(16, 6))
        sort_box = ttk.Combobox(toolbar, textvariable=self.sort_var, width=17, state="readonly",
                                values=["大小降序（大 → 小）", "大小升序（小 → 大）"])
        sort_box.pack(side="left")
        sort_box.bind("<<ComboboxSelected>>", lambda _e: self.render())
        self.filter_hint = ttk.Label(toolbar, text="（表头可排序）",
                                     style="Muted.TLabel")
        self.filter_hint.pack(side="left", padx=(8, 0))
        # 5 个按钮全部常驻；只按语义分两组 + 一条竖线，不收进「更多」
        right = ttk.Frame(toolbar)
        right.pack(side="right")
        for text, cmd in (("导出报告(CSV)", self.export_csv),
                          ("复制结果", self.copy_report)):
            ttk.Button(right, text=text, command=cmd, style="Tool.TButton").pack(
                side="left", padx=(0, 4))
        ttk.Separator(right, orient="vertical").pack(side="left", fill="y", padx=4)
        for text, cmd in (("读取缓存", self.load_cached_result),
                          ("缓存清单", self.show_cache),
                          ("清空缓存", self.clear_cache)):
            ttk.Button(right, text=text, command=cmd, style="Tool.TButton").pack(
                side="left", padx=(0, 4))

        self.tree = ttk.Treeview(mid, columns=COLUMNS, show="tree headings",
                                 selectmode="extended")
        self.tree.heading("#0", text="文件 / 分组", anchor="w")
        self._column_defs = COLUMN_DEFS
        for cid in COLUMNS:
            text, anchor = COLUMN_DEFS[cid]
            self.tree.heading(cid, text=heading_label(cid), anchor=anchor,
                              command=lambda c=cid: self.sort_by_column(c))
            self.tree.column(cid, width=COLUMN_WIDTHS[cid], anchor=anchor,
                             stretch=(cid == "path"),
                             minwidth=120 if cid == "path" else 60)
        self.tree.column("#0", width=TREE_ROOT_WIDTH, minwidth=200, stretch=False)

        vsb = ttk.Scrollbar(mid, orient="vertical", command=self.tree.yview)
        hsb = ttk.Scrollbar(mid, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.tree.grid(row=2, column=0, sticky="nsew")
        vsb.grid(row=2, column=1, sticky="ns")
        hsb.grid(row=3, column=0, sticky="ew")
        mid.rowconfigure(2, weight=1)
        mid.columnconfigure(0, weight=1)

        # 行的 tag 配色全部由 _repaint() 按当前主题下发（换主题时要整批重下）

        self.tree.bind("<Double-1>", self.on_double_click)
        self.tree.bind("<Button-3>", self.on_right_click)
        self.tree.bind("<<TreeviewOpen>>", self._on_tree_open)   # 懒加载的触发点
        self.tree.bind("<Prior>", self._key_expand)
        self.tree.bind("<Next>", self._key_expand)
        self.tree.bind("<Delete>", lambda _e: self.menu_delete())
        self.tree.bind("<Return>", lambda _e: self.menu_open())
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self._update_del_count())
        self.tree.bind("<Motion>", self._on_tree_motion)
        self.tree.bind("<Leave>", self._hide_tip)
        self.tree.bind("<Button-1>", lambda _e: self._hide_tip(), add="+")
        self.tree.bind("<MouseWheel>", lambda _e: self._hide_tip(), add="+")
        self.tree.bind("<Configure>", self._on_tree_configure)

        self._sort_col = None
        self._sort_desc = True
        self._base_tags: dict[str, tuple] = {}     # 节点 -> 原始 tag（过滤/排序后恢复用）

        self.menu = tk.Menu(self.root, tearoff=0)
        self.menu.add_command(label="打开文件", command=self.menu_open)
        self.menu.add_command(label="打开所在文件夹", command=self.menu_reveal)
        self.menu.add_separator()
        self.menu.add_command(label="复制路径（可多选 / 选中整组，Ctrl+C）", command=self.menu_copy_path)
        self.menu.add_separator()
        self.menu.add_command(label="删除所选（移到回收站，可多选 / 整组）",
                              command=self.menu_delete)
        self.tree.bind("<Control-c>", self._key_copy)
        self.tree.bind("<Control-C>", self._key_copy)

        # ===== 底部：一行状态栏（语义点 + 状态文字 + 进度），帮助移到页头 =====
        bottom = ttk.Frame(wrap)
        bottom.pack(fill="x", padx=8, pady=(0, 8))
        self.progress = ttk.Progressbar(bottom, mode="determinate", length=200, maximum=100,
                                        value=0)
        self.progress.pack(side="right", padx=(8, 0))
        self.pct_var = tk.StringVar(value="")
        self.pct_label = ttk.Label(bottom, textvariable=self.pct_var, style="Pct.TLabel",
                                   width=5, anchor="e")
        self.pct_label.pack(side="right", padx=(0, 8))
        self.rescan_btn = ttk.Button(bottom, text="全部用 OpenCV 重扫",
                                     style="Tool.TButton",
                                     command=self._rescan_with_opencv)
        self.rescan_btn.pack(side="right", padx=(0, 8))
        self.rescan_btn.pack_forget()
        self.status_dot = tk.Label(bottom, text="●", font=self.fnt["sm"],
                                   bg=self.t["window"], fg=self.t["text3"])
        self.status_dot.pack(side="left", padx=(0, 6))
        ttk.Label(bottom, textvariable=self.status_var, anchor="w", justify="left",
                  style="Muted.TLabel", wraplength=1000).pack(side="left", fill="x",
                                                              expand=True)

        # 帮助内容一条不删，改成页头「? 使用帮助」按需查看；不再常驻占一行
        self.tip_label = ttk.Label(
            wrap,
            text="提示：双击打开文件 · 右键打开所在文件夹 / 复制 / 删除 · 点表头排序 · "
                 "「结果内查找」过滤 · Ctrl+C 复制 · Delete 删除 · "
                 "PageUp/PageDown 整组展开 · 悬停 0.4 秒看完整路径",
            style="Muted.TLabel", justify="left", wraplength=1290,
        )
        self.status_var.trace_add("write", self._sync_status_dot)
        self._repaint()

    # ---------------- 主题 ----------------
    def _theme_now(self, repaint: bool = True) -> None:
        self.t = DARK if resolve_dark(self.theme_mode) else LIGHT
        apply_theme(self.style, self.root, self.t, self.fnt, self.rowheight)
        apply_titlebar(self.root, self.t["titlebar_dark"])
        if repaint:
            self._repaint()

    def _repaint(self) -> None:
        """样式表覆盖不到的部分：经典 tk 控件（摘要条、右键菜单）与 Treeview tag。
        换主题时整段重跑一遍，所以颜色不能写死在别处。"""
        t, fnt = self.t, self.fnt
        if not hasattr(self, "tree"):
            return                       # _build_ui 还没搭完，搭完会再调一次
        self.menu.configure(bg=t["surface"], fg=t["text1"], activebackground=t["sel_bg"],
                            activeforeground=t["sel_text"], selectcolor=t["surface"],
                            borderwidth=0, relief="flat", font=fnt["ui"])
        self.summary_bar.configure(bg=t["window"])
        self.head_title.configure(bg=t["window"], fg=t["text1"])
        self.head_sub.configure(bg=t["window"], fg=t["text3"])
        for frame in getattr(self, "kpi_frames", ()):
            frame.configure(bg=t["surface"], highlightbackground=t["border"])
        for note in getattr(self, "kpi_notes", ()):
            note.configure(bg=t["surface"], fg=t["text3"])
        if hasattr(self, "act_btns"):
            self.act_btns.configure(bg=t["surface"])
        for _key, lab, cap, _tip in self.stat_widgets:
            lab.configure(bg=t["surface"], fg=t["text1"], font=fnt["stat"])
            cap.configure(bg=t["surface"], fg=t["text3"], font=fnt["sm"])
        self.sel_label.configure(bg=t["surface"], fg=t["text3"], font=fnt["sm"])
        # 0 项待确认是「正常」，不该挂警告色；>0 才提示需要人工判断
        pv = self.stat_pending[0].cget("text")
        self.stat_pending[0].configure(fg=t["warn"] if pv not in ("0", "—") else t["text1"])
        # 行首语义色条：原地重画，不能换 PhotoImage 对象（旧行会拿到死图）
        self._bar_imgs = ensure_bar_images(self.root, t)
        self._sync_status_dot()
        self._update_ffmpeg_hint()
        self.tree.tag_configure("section", font=fnt["sec"], background=t["surface_alt"],
                                foreground=t["text1"])
        for tag in ("file", "file_alt"):
            self.tree.tag_configure(tag, font=fnt["ui"], foreground=t["text1"])
        self.tree.tag_configure("file_alt", font=fnt["ui"], foreground=t["text1"],
                                background=t["surface_alt"])
        self.tree.tag_configure("matched", font=fnt["ui"], background=t["hit_bg"],
                                foreground=t["hit_text"])
        self.tree.tag_configure("dim", font=fnt["ui"], foreground=t["disabled"])
        # v0.4.0 状态色收敛：组行只留「极浅语义底 + 行首 3px 色条 + 结论列符号」，
        # 整行文字一律用主文本色。此前整行染绿/染蓝会把每一行的决策权重都拉平，
        # 而且 Treeview 本来就不能逐单元格着色，整行彩色是拿可读性换装饰。
        for tag, bg in (("v_ok", "ok_bg"), ("v_warn", "warn_bg"),
                        ("v_info", "info_bg"), ("v_plain", "surface")):
            self.tree.tag_configure(tag, font=fnt["ui_b"], background=t[bg],
                                    foreground=t["text1"])
        self.tree.tag_configure("v_hit", font=fnt["ui_b"], background=t["hit_bg"],
                                foreground=t["hit_text"])
        for box in (self.theme_box, self.density_box, self.decode_box):
            style_popdown(box, t)

    def _on_theme_mode(self, _event=None) -> None:
        code = dict(THEME_MODES).get(self.theme_var.get(), "system")
        self.theme_mode = code
        save_ui_prefs({"theme": code, "density": self.rowheight})
        self._theme_now()

    def _on_density(self, _event=None) -> None:
        px = dict(DENSITY).get(self.density_var.get(), DEFAULT_DENSITY)
        self.rowheight = px
        save_ui_prefs({"theme": self.theme_mode, "density": px})
        self.style.configure("Treeview", rowheight=px)

    def _update_ffmpeg_hint(self) -> None:
        if not hasattr(self, "ffmpeg_hint"):
            return
        if self.ffmpeg_ok:
            self.ffmpeg_hint.configure(
                style="Ok.TLabel",
                text="✓ 已找到 ffmpeg.exe：顺序解码提速、低优先级不抢前台")
        else:
            self.ffmpeg_hint.configure(
                style="Warn.TLabel",
                text="⚠ 未找到 ffmpeg.exe：把它放到本工具同目录，可大幅提速并降低 CPU 占用")

    def _update_decode_hint(self) -> None:
        if hasattr(self, "decode_hint"):
            self.decode_hint.configure(
                text="· " + DECODE_HINTS.get(self._decode_code(), ""))

    def _show_help(self) -> None:
        """v0.4.0：底部那行快捷键提示内容一条没删，改成页头按需查看。"""
        messagebox.showinfo("使用帮助", self.tip_label.cget("text"), parent=self.root)

    def _sync_status_dot(self, *_args) -> None:
        """状态栏语义点：按状态文字里的关键词上色，纯表现层，不碰状态机。"""
        if not hasattr(self, "status_dot"):
            return
        s, t = self.status_var.get(), self.t
        color = (t["danger"] if any(k in s for k in ("失败", "错误", "无法")) else
                 t["ok"] if any(k in s for k in ("完成", "已选中", "已选")) else
                 t["accent"] if any(k in s for k in ("扫描", "正在", "继续", "暂停")) else
                 t["text3"])
        self.status_dot.configure(foreground=color, background=t["window"])

    # ---------------- 结果表：路径省略与悬停提示 ----------------
    def _fit_combo_width(self, texts, extra: int = 4) -> int:
        """ttk 的 width 单位是「字体里 0 的宽度」，中文选项按它算必然不够宽（v0.2.2 起
        「逐帧解码」的长选项一直被裁）。用真实像素量一遍再换算，多留箭头和余量。"""
        f = self.fnt["ui"]
        unit = max(1, f.measure("0"))
        widest = max((f.measure(x) for x in texts), default=0)
        return max(6, (widest + 8) // unit + extra)

    def _path_cell(self, path: str, width: int | None = None) -> str:
        return middle_ellipsis(path, self.fnt["ui"],
                               (width or self.tree.column("path", "width")) - 16)

    def _set_path_cell(self, node: str, width: int | None = None) -> None:
        full = self._full_path.get(node)
        if not full or not self.tree.exists(node):
            return
        vals = list(self.tree.item(node, "values"))
        vals[COL_IDX["path"]] = self._path_cell(full, width)
        self.tree.item(node, values=vals)

    def _on_tree_configure(self, _event=None) -> None:
        """拖动列宽时只在停下后重算一次，且只重算视口里看得见的行。"""
        if self._ellipsize_job:
            self.root.after_cancel(self._ellipsize_job)
        self._ellipsize_job = self.root.after(200, self._reellipsize_visible)

    def _reellipsize_visible(self) -> None:
        self._ellipsize_job = None
        if not hasattr(self, "tree"):
            return
        width = self.tree.column("path", "width")
        nodes = list(self._full_path)
        # bbox 全拿不到 = 窗口还没映射，此时「看得见」这件事无从判断，就全部重算；
        # 真正在用的时候窗口必然已映射，走下面的只算视口内行的快路径。
        visible = [n for n in nodes if self.tree.bbox(n) is not None]
        for node in (visible or nodes):
            self._set_path_cell(node, width)

    def _hide_tip(self, _event=None) -> None:
        if self._tip_job:
            self.root.after_cancel(self._tip_job)
            self._tip_job = None
        if self._tip is not None:
            try:
                self._tip.destroy()
            except tk.TclError:
                pass
            self._tip = None

    def _on_tree_motion(self, event) -> None:
        node = self.tree.identify_row(event.y)
        if self._tip_job:
            self.root.after_cancel(self._tip_job)
            self._tip_job = None
        if not node or (self._tip is not None and self._tip_node == node):
            return
        self._tip_node = node
        self._tip_job = self.root.after(400, lambda: self._show_tip(node, event))

    def _tip_text(self, node: str) -> str:
        """文件行给完整路径（外加收录位置等补充说明）；组行给被拆出去的那句解释；
        分区行不提示。"""
        vals = self.tree.item(node, "values")
        parts = []
        full = self._full_path.get(node)
        if full:
            parts.append(full)
        elif vals and vals[COL_IDX["path"]]:
            parts.append(str(vals[COL_IDX["path"]]).strip())
        if self._note.get(node):
            parts.append(self._note[node])
        return "\n".join(parts)

    def _show_tip(self, node: str, event) -> None:
        self._tip_job = None
        if not self.tree.exists(node):
            return
        text = self._tip_text(node)
        if not text:
            return
        self._show_text_tip(text, event.x_root, event.y_root)

    def _show_text_tip(self, text: str, x_root: int, y_root: int) -> None:
        self._hide_tip()
        top = tk.Toplevel(self.root)
        top.wm_overrideredirect(True)
        top.wm_geometry(f"+{x_root + 14}+{y_root + 18}")
        t = self.t
        tk.Label(top, text=text, justify="left", background=t["surface_alt"],
                 foreground=t["text1"], font=self.fnt["sm"], padx=8, pady=4,
                 borderwidth=1, relief="solid", highlightbackground=t["border_strong"],
                 wraplength=460).pack()
        self._tip = top

    # ---------------- 摘要条与批量选择 ----------------
    def _update_summary(self) -> None:
        res = self.result
        if res is None:
            free, groups, pending = "—", "—", "—"
        else:
            free = human_size(res.wasted_bytes)
            groups = str(len(res.meta_groups) + len(res.content_groups)
                         + len(res.name_groups) + len(res.video_groups))
            pending = str(sum(1 for g in res.meta_groups if g["verified"] != "identical"))
        self.stat_free[0].configure(text=free)
        self.stat_groups[0].configure(text=groups)
        self.stat_pending[0].configure(text=pending)
        self._sync_rescan_button()
        self._update_del_count()

    def _sync_rescan_button(self) -> None:
        if not hasattr(self, "rescan_btn"):
            return
        stats = (self.result.video_stats if self.result else None) or {}
        show = bool(stats.get("incomparable"))
        if show and not self.rescan_btn.winfo_manager():
            self.rescan_btn.pack(side="right", padx=(0, 8))
        elif not show and self.rescan_btn.winfo_manager():
            self.rescan_btn.pack_forget()

    def _rescan_with_opencv(self) -> None:
        for text, code in DECODE_MODES:
            if code == "cv":
                self.decode_var.set(text)
                break
        self._update_decode_hint()
        self.start_scan()

    def _update_del_count(self) -> None:
        """右侧红色按钮上的 N，和中间那句「Delete 现在会作用于什么」——两处必须同一个口径。"""
        if not hasattr(self, "tree"):
            return
        paths = self._selected_paths()
        sizes = {}
        for item, meta in self.group_meta.items():
            if len(meta) == 3 and self.tree.exists(item):
                raw = str(self.tree.item(item, "values")[COL_IDX["bytes"]]).replace(",", "")
                try:
                    sizes[meta[2]] = int(raw)
                except ValueError:
                    pass
        total = sum(sizes.get(p, 0) for p in paths)
        self.btn_del.configure(text=f"移入回收站 ({len(paths)})" if paths else "移入回收站")
        if not paths:
            self.sel_var.set("未选中任何行")
        else:
            self.sel_var.set(f"已选 {len(paths)} 个文件 · {human_size(total)}"
                             "　Delete 或右侧按钮即作用于这些（移入回收站，会先弹确认）")

    def select_deletable_copies(self) -> None:
        """每组只保留体积最大的一份，选中其余 —— 且只对「逐字节相同」的组动手。
        内容不同或未校验的组一律不碰，那种判断得由人来做。

        同一个文件经常同时出现在功能一组和内容重复组里（同一份数据的两种说法），
        所以必须按**路径**去重：不然一个文件被算成两个副本，摘要里的可释放体积直接翻倍。"""
        nodes: list[str] = []
        seen: set[str] = set()
        for group, paths in list(self._group_safe.items()):
            if not paths or not self.tree.exists(group):
                continue
            self._paths_of(group)          # 懒加载：先把这一组的文件行补插出来
            want = set(paths)
            for child in self.tree.get_children(group):
                meta = self.group_meta.get(child)
                if not meta or len(meta) != 3 or meta[2] not in want or meta[2] in seen:
                    continue
                seen.add(meta[2])
                nodes.append(child)
        if not nodes:
            self.status_var.set("没有「逐字节相同」的多余副本可以自动选中；"
                                "内容不同或未校验的组需要人工判断")
            return
        self.tree.selection_set(nodes)
        self._update_del_count()
        total = sum(int(str(self.tree.item(n, "values")[COL_IDX["bytes"]]).replace(",", "") or 0)
                    for n in nodes)
        self.status_var.set(f"已选中 {len(nodes)} 个可安全删除的副本"
                            f"（每组保留最大者，共 {human_size(total)}）；"
                            "确认无误后按 Delete 或点「移入回收站」")

    # ---------------- 表现层小工具（列排序 / 过滤 / 键盘展开） ----------------

    def sort_by_column(self, col: str) -> None:
        """点表头按该列给「文件行」排序。组/分区节点留在原位，只有其中没有孩子的文件行按列重排——
        既给了「哪个该留」最需要的排序视角（大小/字节/路径），又不动树形层级。"""
        self._reset_headings()
        if self._sort_col == col:
            self._sort_desc = not self._sort_desc
        else:
            self._sort_col, self._sort_desc = col, True
        key = "bytes" if col in ("size", "bytes") else col   # 大小列按字节数排（数值序）

        def sortval(node):
            if key == "path":
                # 显示用的是中段省略后的串，排序必须按原始完整路径，否则顺序会漂
                return (1, self._full_path.get(node, "").casefold())
            vals = self.tree.item(node, "values")
            idx = COL_IDX[key]
            raw = vals[idx] if len(vals) > idx else ""
            if key == "bytes":
                try:
                    return (0, int(str(raw).replace(",", "")))
                except ValueError:
                    return (0, 0)
            return (1, str(raw).casefold())

        def walk(node):
            kids = list(self.tree.get_children(node))
            for k in kids:
                walk(k)
            if len(kids) < 2:
                return
            leaves = [c for c in kids if not self.tree.get_children(c)]
            if len(leaves) > 1:
                leaves.sort(key=sortval, reverse=self._sort_desc)
                groups = [c for c in kids if self.tree.get_children(c)]
                for pos, child in enumerate(groups + leaves):
                    self.tree.move(child, node, pos)

        walk("")
        arrow = " ▼" if self._sort_desc else " ▲"
        anchor = self._column_defs[col][1]
        self.tree.heading(col, text=heading_label(col, arrow), anchor=anchor)

    def _reset_headings(self) -> None:
        for cid, (_text, anchor) in self._column_defs.items():
            self.tree.heading(cid, text=heading_label(cid), anchor=anchor)

    def apply_filter(self) -> None:
        """「结果内查找」：文件行的文件名或完整路径含关键字 → 标黄并展开父链，
        不含 → 变灰（保留，上下文不丢）；组/分区标题行原样。清空输入框全部恢复。"""
        needle = self.filter_var.get().strip().casefold()
        hits = []
        for node, meta in list(self.group_meta.items()):
            if len(meta) != 3:                        # 只看文件行
                continue
            if not self.tree.exists(node):
                continue
            if not needle:
                self.tree.item(node, tags=self._base_tags.get(node, ("file",)))
                continue
            vals = self.tree.item(node, "values")
            hay = (self.tree.item(node, "text") + " "
                   + self._full_path.get(node, str(vals[-1] if vals else ""))).casefold()
            if needle in hay:
                self.tree.item(node, tags=("file", "matched"))
                hits.append(node)
                p = self.tree.parent(node)
                while p:
                    self.tree.item(p, open=True)
                    p = self.tree.parent(p)
            else:
                self.tree.item(node, tags=("file", "dim"))
        if hits:
            self.tree.see(hits[0])

    def _record_children(self, node: str) -> None:
        """懒加载补插文件行后，把这些行的原始 tag 记下来（过滤清空时要能恢复斑马纹）。"""
        for child in self.tree.get_children(node):
            self._base_tags[child] = tuple(self.tree.item(child, "tags"))

    def _snapshot_tree(self) -> None:
        """render 填完树之后调用：记下每个节点的原始 tag，供列排序 / 过滤清空时恢复。"""
        self._base_tags = {}

        def walk(node):
            for child in self.tree.get_children(node):
                self._base_tags[child] = tuple(self.tree.item(child, "tags"))
                walk(child)

        walk("")

    def _key_expand(self, _event=None) -> str:
        """PageUp/PageDown 到某个折叠的组时，补载并真正展开它的文件行
        （懒加载的键盘入口；只补插不展开的话，用户看不到刚加载的行）。"""
        node = self.tree.focus()
        if node and node in self._lazy_nodes:
            fill = self._lazy_nodes.pop(node)
            fill()
            self._record_children(node)
            self.tree.item(node, open=True)
        return ""

    def _key_copy(self, _event=None) -> str:
        """Ctrl+C：复制选中行（文件或整组）的全部路径到剪贴板。"""
        self.menu_copy_path()
        return "break"

    # ---------------- 扫描流程 ----------------
    _STAGES = (                       # (阶段名, 权重)：按典型耗时分配整段扫描的比重，合计 100
        ("遍历", 8), ("功能一", 10), ("内容", 20), ("同名", 5), ("抽帧", 40), ("比对", 17),
    )
    # 进度消息 → 阶段：越具体越靠前，命中即停（"正在比对内容" 属内容哈希，不是最后的候选比对）
    _ROUTES = (
        ("功能一：读取容器信息", "功能一"),
        ("正在校验同名文件的内容", "同名"),
        ("正在校验完整内容", "内容"),
        ("正在比对内容", "内容"),
        ("正在抽帧分析", "抽帧"),
        ("正在逐帧抽帧分析", "抽帧"),
        ("已停止抽帧", "抽帧"),
        ("正在比对包含", "比对"),
        ("正在比对", "比对"),
    )

    def _track_progress(self, msg: str) -> None:
        """把「正在抽帧分析… 12/150」这类阶段计数换算成整段扫描的百分比。
        识别不出「done/total」或归属不到阶段就退回跑马灯——绝不显示假百分比。"""
        found = re.search(r"(\d[\d,]*)\s*/\s*(\d[\d,]*)", msg)
        stage = None
        if found:
            for prefix_text, key in self._ROUTES:
                if prefix_text in msg:
                    stage = key
                    break
        if stage is None:
            self.progress.config(mode="indeterminate")
            self.pct_var.set("")
            return
        done, total = (int(x.replace(",", "")) for x in found.groups())
        if total <= 0 or done > total:
            self.progress.config(mode="indeterminate")
            self.pct_var.set("")
            return
        stage_idx = next(i for i, (k, _w) in enumerate(self._STAGES) if k == stage)
        before = sum(w for i, (_k, w) in enumerate(self._STAGES) if i < stage_idx)
        weight = self._STAGES[stage_idx][1]
        pct = int(before + weight * done / total)
        self.progress.config(mode="determinate")
        self.progress["value"] = max(0.0, min(100.0, pct))
        self.pct_var.set(f"{pct}%")

    def choose_folder(self) -> None:
        folder = filedialog.askdirectory(title="选择要扫描的文件夹")
        if folder:
            self.folder_var.set(os.path.normpath(folder))

    def _min_size_bytes(self) -> int:
        raw = self.min_kb_var.get().strip()
        try:
            kb = max(0.0, float(raw))
        except ValueError:
            kb = 0.0
        size = int(kb * 1024)
        if self.skip_empty_var.get():
            size = max(size, 1)
        return size

    @staticmethod
    def _num(var, default: float, lo: float, hi: float, cast=int):
        """安全读取数字输入框，超范围或非法就回落到默认值"""
        try:
            value = cast(float(var.get()))
        except (ValueError, TypeError):
            value = cast(default)
        return max(cast(lo), min(cast(hi), value))

    def _decode_code(self) -> str:
        """把界面上的「逐帧解码」标签换成内部代码（auto/gpu/cpu/cv）。"""
        label = self.decode_var.get()
        for text, code in DECODE_MODES:
            if text == label:
                return code
        return "auto"

    def start_scan(self, resume: dict | None = None) -> None:
        if self.worker and self.worker.is_alive():
            return

        if resume is not None:
            # 继续上次扫描：先把存档参数回填到界面控件，再按控件建参数——
            # 否则界面上显示的选项会和实际扫描口径不一致，用户会被误导。
            # （校验放在回填之后：续扫的文件夹来自存档，不是当前输入框）
            self._apply_resume_args(resume.get("args") or {})

        folder = self.folder_var.get().strip().strip('"')
        if not folder or not os.path.isdir(folder):
            if resume is not None:
                messagebox.showwarning(APP_TITLE, "存档指向的文件夹已不存在，无法继续扫描。")
                self._discard_checkpoint()
            else:
                messagebox.showwarning(APP_TITLE, "请先选择一个存在的文件夹。")
            return

        opts = dict(
            root=folder,
            include_sub=self.sub_var.get(),
            min_size=self._min_size_bytes(),
            ignore_ext=self.ignore_ext_var.get(),
            need_content=self.dup_var.get(),
            need_name=self.name_var.get(),
            need_meta=self.meta_var.get() and self.cv2_available,
            need_meta_fuzzy=(self.meta_fuzzy_var.get() and self.meta_var.get()
                             and self.cv2_available),
            need_similar=(self.similar_var.get() or self.dense_var.get()) and self.cv2_available,
            video_frames=self._num(self.frames_var, DEFAULT_FRAMES, 4, 48),
            video_threshold=float(self._num(self.dist_var, DEFAULT_DIST, 0, 32)),
            video_duration_tol=self._num(self.dtol_var, DEFAULT_DURATION_TOL * 100, 1, 50) / 100.0,
            video_min_seconds=float(self._num(self.vmin_var, DEFAULT_MIN_SECONDS, 0, 600)),
            video_contain=self.dense_var.get(),
            video_dense_interval=float(self._num(self.dense_interval_var, 2.0, 1, 10, cast=float)),
            video_decode_mode=self._decode_code(),
        )

        note = ""
        if resume is not None:
            if opts != (resume.get("args") or {}):
                # 选项与存档不一致：分组是在旧选项下算的，不能沿用（缓存仍有效）
                resume = None
                note = "（选项已与存档不同，按当前选项重扫）"
            else:
                self._hide_resume_bar()

        self.result = None
        self.filter_var.set("")
        self.render()          # 清空树 + 各登记表 + 摘要条，一次做完
        # clear() 只清停止位；暂停位必须一起复位——「暂停中点停止」后闸门
        # 停留在暂停态，下次扫描会在第一个检查点被永久闸住（且按钮文字
        # 已被 finish_controls 重置成「暂停」，状态不一致）
        self.gate.clear()
        self.gate.resume()
        self.btn_start.configure(state="disabled")
        self.btn_stop.configure(state="normal")
        self.btn_pause.configure(state="normal", text="暂停")
        self.progress.config(mode="indeterminate")
        self.progress.start(25)
        self.pct_var.set("")
        self.status_var.set("正在扫描…" + note)

        args = dict(opts,
                    status=lambda msg: self.queue.put(("status", msg)),
                    # 功能一出结果就推一份快照：先显示三同分组，不等后面的抽帧比对
                    partial=lambda snap: self.queue.put(("partial", snap)),
                    stop=self.gate)
        if resume is not None:
            args["resume"] = resume

        def job() -> None:
            try:
                lower_thread_priority()       # 扫描线程让路，不跟前台程序抢 CPU
                res = scan_folder(**args)
                self.queue.put(("result", res))
            except Exception as exc:  # 兜底，避免线程静默死掉
                self.queue.put(("error", f"{type(exc).__name__}: {exc}"))

        self.worker = threading.Thread(target=job, daemon=True)
        self.worker.start()

    def stop_scan(self) -> None:
        self.gate.set()
        self.btn_stop.configure(state="disabled")   # 防止重复点击
        self.btn_pause.configure(state="disabled")
        self.status_var.set("正在停止…（当前这一步收尾，通常一两秒内）")

    def toggle_pause(self) -> None:
        """暂停/继续共用同一个按钮：暂停只是把扫描线程闸在检查点上
        （见 ScanGate.wait_if_paused），不取消任何任务，恢复后原样继续。"""
        if self.gate.paused:
            self.gate.resume()
            self.btn_pause.configure(text="暂停")
            if self.worker and self.worker.is_alive():
                self.progress.start(25)
            self.status_var.set("正在扫描…")
        else:
            self.gate.pause()
            self.btn_pause.configure(text="继续")
            self.progress.stop()      # 停跑马灯；保持 indeterminate，恢复时再 start
            self.status_var.set("已暂停（点击「继续」恢复扫描）")

    # ---------------- 断点续扫 ----------------
    def _apply_resume_args(self, a: dict) -> None:
        """把存档参数回填到界面控件。不回填的话，界面上显示的选项会和实际
        扫描口径不一致（比如阈值变了却显示旧值），用户会被误导。"""
        self.folder_var.set(a.get("root", ""))
        self.sub_var.set(bool(a.get("include_sub", True)))
        # min_size 存的是字节；min_kb_var 收 KB（支持小数，_min_size_bytes 会乘 1024）
        self.min_kb_var.set(f"{a.get('min_size', 0) / 1024:g}")
        self.ignore_ext_var.set(bool(a.get("ignore_ext", False)))
        self.dup_var.set(bool(a.get("need_content", True)))
        self.name_var.set(bool(a.get("need_name", True)))
        self.meta_var.set(bool(a.get("need_meta", False)))
        self.meta_fuzzy_var.set(bool(a.get("need_meta_fuzzy", False)))
        self.similar_var.set(bool(a.get("need_similar", False)))
        self.frames_var.set(str(a.get("video_frames", DEFAULT_FRAMES)))
        self.dist_var.set(str(int(a.get("video_threshold", DEFAULT_DIST))))
        self.dtol_var.set(str(int(a.get("video_duration_tol",
                                        DEFAULT_DURATION_TOL) * 100)))
        self.vmin_var.set(str(int(a.get("video_min_seconds", DEFAULT_MIN_SECONDS))))
        self.dense_var.set(bool(a.get("video_contain", False)))
        self.dense_interval_var.set(f"{a.get('video_dense_interval', 2.0):g}")
        code = a.get("video_decode_mode", "auto")
        for text, c in DECODE_MODES:
            if c == code:
                self.decode_var.set(text)
                break

    def _offer_resume(self) -> None:
        """启动时检测未完成的扫描存档，显示「继续/丢弃」横幅。"""
        ckpt = load_checkpoint()
        if not ckpt or not ckpt.get("phases_done"):
            return
        root = (ckpt.get("args") or {}).get("root", "")
        if not root or not os.path.isdir(root):
            clear_checkpoint()      # 存档指向的文件夹没了，留着只会误导
            return
        self._resume_ckpt = ckpt
        names = {"meta": "功能一", "content": "内容查重",
                 "name": "同名分组", "similar": "功能二"}
        phases = "、".join(names.get(p, p) for p in ckpt["phases_done"] if p in names)
        self.resume_label.configure(
            text=f"发现未完成的扫描：{root}（已完成：{phases}，"
                 f"保存于 {ckpt.get('saved_at', '未知时间')}）")
        self.resume_bar.pack(fill="x", padx=8, pady=(0, 6), before=self.opts_frame)

    def _hide_resume_bar(self) -> None:
        self._resume_ckpt = None
        self.resume_bar.pack_forget()

    def _resume_scan(self) -> None:
        ckpt = getattr(self, "_resume_ckpt", None)
        if ckpt:
            self.start_scan(resume=ckpt)

    def _discard_checkpoint(self) -> None:
        clear_checkpoint()
        self._resume_ckpt = None
        self.resume_bar.pack_forget()
        self.status_var.set("已丢弃扫描存档")

    def _on_close(self) -> None:
        """扫描中关窗：先走停止收尾（缓存/检查点落盘）再退，不裸退——
        裸退会让本轮已算出的指纹/哈希/分组白干。"""
        if self.worker and self.worker.is_alive():
            self.stop_scan()
            self._closing = True
            self._close_deadline = time.time() + 20
            self.status_var.set("正在收尾并退出…")
        else:
            self.root.destroy()

    def _poll_queue(self) -> None:
        try:
            while True:
                kind, payload = self.queue.get_nowait()
                try:
                    if kind == "status":
                        # 已请求停止：不再刷新进度数字，否则看起来像“没停下来还在继续”
                        if self.gate.is_set():
                            continue
                        self.status_var.set(payload)
                        self._track_progress(payload)
                    elif kind == "partial":
                        # 功能一的阶段结果：先把三同分组画出来，进度条继续跑功能二
                        self.result = payload
                        self.render()
                        self.status_var.set("；".join(self._summary_parts(payload))
                                            + "；功能二仍在进行…")
                    elif kind == "result":
                        self.on_result(payload)
                        if getattr(self, "_closing", False):
                            self.root.destroy()   # 收尾完成：缓存/检查点已落盘，退出
                    elif kind == "error":
                        self.finish_controls()
                        messagebox.showerror(APP_TITLE, f"扫描出错：\n{payload}")
                        if getattr(self, "_closing", False):
                            self.root.destroy()
                except Exception as exc:      # 单个消息出错不能拖垮轮询
                    self.finish_controls()
                    self.status_var.set(f"处理结果时出错：{type(exc).__name__}: {exc}")
        except queue.Empty:
            pass
        finally:                              # 无论如何都要继续轮询
            if (getattr(self, "_closing", False)
                    and time.time() > getattr(self, "_close_deadline", 0.0)):
                self.root.destroy()           # 收尾超时：不无限等，直接退
            else:
                try:
                    alive = self.root.winfo_exists()
                except tk.TclError:           # 刚被 destroy（关窗收尾路径）
                    alive = False
                if alive:
                    try:
                        self.root.after(100, self._poll_queue)
                    except tk.TclError:
                        # 解释器刚被销毁（关窗收尾路径）：winfo_exists 与
                        # after 之间不会被打断，但 destroy 从回调内部发起时
                        # 窗口路径已失效——安静退出轮询，不刷错误噪音
                        pass

    def finish_controls(self) -> None:
        self.progress.stop()
        # 切回确定模式并归零：跑马灯 stop() 会残留一格绿色，归零后干净
        self.progress.config(mode="determinate", value=0)
        self.pct_var.set("")
        self.btn_start.configure(state="normal")
        self.btn_stop.configure(state="disabled")
        self.btn_pause.configure(state="disabled", text="暂停")
        # 不变式：没有扫描在跑时，闸门不处于暂停态。stop_while_paused 之后
        # _paused 仍是置位的，不在这里清掉，「暂停中点停止 → 再开一次扫描」
        # 会被自己的闸门闸死（start_scan 里也有一道，双保险）
        self.gate.resume()

    def on_result(self, res: ScanResult) -> None:
        self.result = res
        self.render()
        self.finish_controls()
        self.status_var.set("；".join(self._summary_parts(res)))

    def _summary_parts(self, res: ScanResult) -> list:
        parts = [f"共扫描 {res.scanned:,} 个文件，用时 {res.seconds:.1f} 秒"]
        # 读上次结果时界面勾选可能已经改过：优先用结果自带的开关，
        # 否则会把「上次没勾同名」说成「没有发现同名文件」。
        opts = res.options or {}
        need_meta = opts.get("need_meta", self.meta_var.get())
        need_content = opts.get("need_content", self.dup_var.get())
        need_name = opts.get("need_name", self.name_var.get())
        need_similar = (opts.get("need_similar", self.similar_var.get())
                        or opts.get("video_contain", self.dense_var.get()))
        if res.meta_groups:
            n_pending = sum(1 for g in res.meta_groups if g.get("pending"))
            n_id = sum(1 for g in res.meta_groups if g["verified"] == "identical")
            n_df = sum(1 for g in res.meta_groups if g["verified"] == "different")
            n_uc = sum(1 for g in res.meta_groups
                       if g["verified"] == "unchecked" and not g.get("pending"))
            desc = [f"确认相同 {n_id}" if n_id else "",
                    f"不同版本 {n_df}" if n_df else "",
                    f"未校验 {n_uc}" if n_uc else "",
                    (f"{n_pending} 组内容未校验" if res.stopped
                     else f"正在校验 {n_pending} 组内容…") if n_pending else ""]
            desc = " / ".join(x for x in desc if x)
            n_apx = sum(1 for g in res.meta_groups if g.get("approx"))
            parts.append(f"功能一（名字+大小+时长三同）{len(res.meta_groups)} 组"
                         + (f"（含名字近似 {n_apx} 组）" if n_apx else "")
                         + f"（{desc}）")
        elif need_meta and res.phase.startswith("功能一"):
            parts.append(res.phase)
        if res.content_groups:
            dup_files = sum(len(g) for g in res.content_groups)
            parts.append(f"内容重复 {len(res.content_groups)} 组（{dup_files} 个文件）")
            parts.append(f"可清理空间约 {human_size(res.wasted_bytes)}")
        elif need_content:
            parts.append("没有发现内容重复的文件")
        if res.name_groups:
            parts.append(f"同名 {len(res.name_groups)} 组")
        elif need_name:
            parts.append("没有发现同名文件")
        if need_similar:
            if res.video_groups:
                video_count = sum(len(g["items"]) for g in res.video_groups)
                # 有合集包含组就按实际结果标注，不看勾选状态（partial 快照也可能是老配置跑的）
                has_contain = any(g.get("kind") == "contains" for g in res.video_groups)
                label = "功能二（相同视频/合集收录）" if has_contain else "功能二（相同视频）"
                parts.append(f"{label} {len(res.video_groups)} 组（{video_count} 个文件）")
            elif res.video_note:
                parts.append(res.video_note)
            bad = (res.video_stats or {}).get("undecodable") or []
            if bad:
                parts.append(f"{len(bad)} 个视频无法解码（已跳过）")
            incomparable = (res.video_stats or {}).get("incomparable") or 0
            if incomparable:
                parts.append(f"有 {incomparable:,} 对候选因解码管线不同未能比较"
                             "（可用「全部用 OpenCV 重扫」）")
        timings = res.timings or {}
        tparts = []
        for key, label in (("walk", "遍历"), ("meta_read", "读容器信息"),
                           ("meta_verify", "三同校验"), ("content", "内容查重"),
                           ("name", "同名"), ("video", "视频检测"),
                           ("cache_write", "写缓存")):
            value = timings.get(key)
            if value:
                tparts.append(f"{label} {value:.1f}s")
        vt = (res.video_stats or {}).get("timings") or {}
        if vt.get("decode"):
            tparts.append(f"抽帧 {vt['decode']:.1f}s"
                          f"（冷 {vt.get('decode_cold', 0.0):.1f}s"
                          f" / 热 {vt.get('decode_warm', 0.0):.1f}s）")
        if vt.get("compare"):
            tparts.append(f"视频比对 {vt['compare']:.1f}s")
        if tparts:
            parts.append("耗时：" + "，".join(tparts))
        if res.errors:
            parts.append(f"跳过 {len(res.errors)} 个无法读取的项")
        if res.stopped:
            parts.append("（已手动停止，结果不完整）")
        if self.lazy_note:
            # 折叠提示必须活到这里：on_result() 拿到摘要后不会再有别的写入机会
            parts.append(self.lazy_note)
        if (not res.meta_groups and not res.content_groups
                and not res.name_groups and not res.video_groups):
            parts.append("未发现三同、重复、同名或相似的视频")
        return parts

    # ---------------- 结果展示 ----------------
    def _sorted_groups(self, groups):
        desc = self.sort_var.get().startswith("大小降序")
        sign = -1 if desc else 1      # 二级键用组内最小路径，让等大组之间也可复现
        return sorted(groups, key=lambda g: (sign * max(sz for _, sz, _ in g),
                                             min(f[0] for f in g)))

    def render(self) -> None:
        self._hide_tip()
        sel_paths, sel_groups = self._selection_identity()
        self.tree.delete(*self.tree.get_children())
        self.group_meta.clear()
        self._lazy_nodes.clear()
        self._lazy_paths.clear()
        self._full_path.clear()
        self._group_safe.clear()
        self._note.clear()
        self._zebra = 0
        res = self.result
        if res is None:
            self._update_summary()
            return
        desc = self.sort_var.get().startswith("大小降序")
        sgn = -1 if desc else 1
        # 组数不多时照旧全展开（好看）；组数多则改为折叠 + 展开才加载文件行，
        # 否则一次性插上万行会卡住主线程好几秒。
        lazy = (len(res.meta_groups) + len(res.content_groups) + len(res.name_groups)
                + len(res.video_groups)) > LAZY_GROUP_LIMIT
        show_all = not lazy

        if res.meta_groups:
            secs = sum(len(g["paths"]) for g in res.meta_groups)
            n_apx = sum(1 for g in res.meta_groups if g.get("approx"))
            total = sum(g["size"] * len(g["paths"]) for g in res.meta_groups)
            sec = self._add_section(
                show_all, "功能一 · 名字+大小+时长 三同", len(res.meta_groups), secs, total,
                "；".join(x for x in (f"名字近似 {n_apx} 组" if n_apx else "",
                                      "≤50MB 自动校验内容") if x))
            groups = sorted(res.meta_groups, key=lambda g: (sgn * g["size"], g["paths"][0]))
            for i, group in enumerate(groups, 1):
                self._insert_meta_group(sec, i, group, lazy=lazy)

        if res.content_groups:
            total = sum(sz for g in res.content_groups for _, sz, _ in g)
            files = sum(len(g) for g in res.content_groups)
            sec = self._add_section(
                show_all, "内容完全相同的重复文件", len(res.content_groups), files, total,
                "BLAKE2b 逐字节校验，每组留一份即可")
            for i, group in enumerate(self._sorted_groups(res.content_groups), 1):
                self._insert_group(sec, "内容重复", i, group, desc, lazy=lazy)

        if res.name_groups:
            files = sum(len(g) for g in res.name_groups)
            total = sum(sz for g in res.name_groups for _, sz, _ in g)
            sec = self._add_section(
                show_all, "文件名相同的文件", len(res.name_groups), files, total,
                "同名文件分散在不同子目录，内容不一定相同")
            for i, group in enumerate(self._sorted_groups(res.name_groups), 1):
                self._insert_group(sec, "同名", i, group, desc, check_identical=True, lazy=lazy)

        if res.video_groups:
            videos = sum(len(g["items"]) for g in res.video_groups)
            total = sum(r["size"] for g in res.video_groups for r in g["items"])
            n_cont = sum(1 for g in res.video_groups if g.get("kind") == "contains")
            head = "功能二 · 视频内容对比" if n_cont else "功能二 · 相同视频 / 不同版本"
            sec = self._add_section(
                show_all, head, len(res.video_groups), videos, total,
                "；".join(x for x in (f"其中合集包含 {n_cont} 组" if n_cont else "",
                                      "感知哈希比对，非逐字节相同") if x))
            groups = sorted(res.video_groups, key=lambda g: max(r["size"] for r in g["items"]),
                            reverse=desc)
            for i, group in enumerate(groups, 1):
                self._insert_video_group(sec, i, group, lazy=lazy)
        if lazy:
            # 提示不能写状态栏：on_result() 紧接着就会用摘要把它盖掉（实测从未被用户看到），
            # 存下来由 _summary_parts 拼进摘要。
            self.lazy_note = ("结果组数较多，已折叠显示；点开某组才会加载其中的文件行"
                              "（导出报告不受影响，始终完整）")
        else:
            self.lazy_note = ""
        self._snapshot_tree()
        self._restore_selection(sel_paths, sel_groups)
        self._update_summary()
        if self.filter_var.get().strip():
            self.apply_filter()

    def _bar(self, tag: str):
        """行首语义色条。_bar_imgs 由 _repaint() 建，取不到就返回 None（不带图）。"""
        imgs = getattr(self, "_bar_imgs", None)
        return imgs[BAR_BY_TAG.get(tag, "plain")] if imgs else None

    def _add_section(self, show_all, title, groups, files, total, note) -> str:
        """分区行也落进列网格：组数进「结论」列、体积进大小/字节数列、
        说明进路径列 —— 分区标题不再是一句会被裁切的长文本。"""
        return self.tree.insert(
            "", "end", text=title, image=self._bar("section"),
            values=row_values(verdict=f"{groups} 组", size=human_size(total),
                              bytes_=f"{total:,}", meta=f"{files} 个文件", path=note),
            open=show_all, tags=("section",))

    def _add_file(self, parent, name, *, verdict, size, meta, path, kind, index) -> str:
        """文件行统一入口：斑马纹按全表序号取模（组内取模会跨组错乱成视觉噪声），
        路径只在这里省略一次，完整路径另存 _full_path 供过滤/排序/提示/复制使用。"""
        n = self._zebra
        self._zebra += 1
        child = self.tree.insert(
            parent, "end", text=name,
            values=row_values(verdict=verdict, size=human_size(size), bytes_=f"{size:,}",
                              meta=meta, path=self._path_cell(path)),
            tags=("file" if n % 2 == 0 else "file_alt",),
        )
        self.group_meta[child] = (kind, index, path)
        self._full_path[child] = path
        return child

    def _keeper(self, sized: list) -> str:
        """一组里「该保留的那一个」= 体积最大者，并列时取路径序第一（可复现）。"""
        return sorted(sized, key=lambda ps: (-ps[1], ps[0]))[0][0]

    def _hardlink_paths(self, group) -> set:
        """组内「互为硬链接」的路径：同一份数据的多个名字，删一个不释放空间。"""
        inode_map = self.result.inode_map if self.result else {}
        counts = Counter(inode_map[p] for p, _s, _n in group
                         if inode_map.get(p) is not None)
        return {p for p, _s, _n in group
                if inode_map.get(p) is not None and counts[inode_map[p]] > 1}

    def _insert_group(self, parent, kind, index, group, desc, check_identical=False,
                      lazy=False):
        sign = -1 if desc else 1      # 二级键用路径，保证等大文件的顺序可复现
        items = sorted(group, key=lambda f: (sign * f[1], f[0]))
        total = sum(sz for _, sz, _ in items)
        # 结论进「结论」列、长解释进路径列（组行的路径本来就是空的）：
        # 原来这些拼在组标题里，60 多个字符塞进 #0 列，尾部（恰恰是最关键的结论）必被裁掉。
        if kind == "内容重复":
            verdict, vtag, note = V_IDENTICAL, "v_ok", "逐字节校验通过，每组留一份即可"
        elif check_identical:
            sizes = {sz for _, sz, _ in items}
            hashes = {self.result.hash_map.get(p) for p, _, _ in items} if self.result else set()
            if len(sizes) == 1 and None not in hashes and len(hashes) == 1:
                verdict, vtag, note = V_ALSO_SAME, "v_ok", "同名同大小，内容也逐字节相同"
            elif len(sizes) == 1 and any(sz > NAME_HASH_LIMIT for _, sz, _ in items):
                # 只查同名的模式下也走这里：如实说明「没查」，不要让人以为内容不同
                verdict, vtag = V_UNCHECKED, "v_warn"
                note = (f"有文件超过 {human_size(NAME_HASH_LIMIT)}，没做全文比对 —— "
                        "这里只说了同名同大小，没说内容相同")
            else:
                verdict, vtag = V_DIFFERENT, "v_info"
                note = "同名但字节数或内容不同，留哪个得自己看"
        else:
            verdict, vtag, note = "", "v_plain", ""
        node = self.tree.insert(
            parent, "end", text=f"第 {index} 组 · {len(items)} 个文件 · 合计",
            values=row_values(verdict=verdict, size=human_size(total), bytes_=f"{total:,}",
                              meta="大的在前" if desc else "小的在前", path=note),
            image=self._bar(vtag), open=not lazy, tags=(vtag,),
        )
        self.group_meta[node] = (kind, index)
        hardlinks = self._hardlink_paths(items)
        safe = vtag == "v_ok"
        keep = self._keeper([(p, sz) for p, sz, _ in items]) if safe else None
        by_size = sorted(((sz, p) for p, sz, _ in items), key=lambda x: (-x[0], x[1]))
        # 「建议保留」只在最大者严格大于次大者时才标：等大时标谁都是路径序说了算，会误导
        strict_biggest = keep is not None and (len(by_size) < 2 or by_size[0][0] > by_size[1][0])
        self._group_safe[node] = ([p for p, _s, _n in items if p != keep] if safe else [])

        def fill():
            for path, size, name in items:
                if path in hardlinks:
                    mark, extra = V_HARDLINK, "未额外占用空间"
                elif path == keep:
                    mark, extra = (V_KEEP if strict_biggest else ""), ""
                else:
                    mark, extra = (V_SAFE if safe else ""), ""
                self._add_file(node, name, verdict=mark, size=size, meta=extra,
                               path=path, kind=kind, index=index)

        if lazy:
            self._lazy_nodes[node] = fill      # 等用户展开这一组时再插
            self._lazy_paths[node] = {p for p, _s, _n in items}
        else:
            fill()

    def _insert_meta_group(self, parent, index, group, lazy=False):
        """功能一分组：同名 + 同大小 + 同时长；结论与解释拆进各自的列。"""
        paths = group["paths"]
        size, dur = group["size"], group["dur"]
        verdict = {"identical": (V_IDENTICAL, "v_ok", "校验通过，可放心只留一个"),
                   "different": (V_DIFFERENT, "v_info",
                                 "重编码 / 不同版本，需人工取舍"),
                   "unchecked": (V_UNCHECKED, "v_warn",
                                 f"超过 {human_size(NAME_HASH_LIMIT)}，没做全文比对")}[group["verified"]]
        if group["verified"] == "unchecked":
            if group.get("pending"):
                phase = self.result.phase if self.result else ""
                verdict = (V_UNCHECKED, "v_warn",
                           "扫描被停止，内容尚未校验" if "停止" in phase
                           else "正在校验内容…（还没比对完）")
            elif size <= NAME_HASH_LIMIT:
                verdict = (V_UNCHECKED, "v_warn", "内容校验失败，未能确认")
        apx = group.get("approx")
        node = self.tree.insert(
            parent, "end",
            text=f"第 {index} 组 · {len(paths)} 个文件 · 各 {human_size(size)}",
            values=row_values(verdict=verdict[0], size=human_size(size), bytes_=f"{size:,}",
                              meta=f"时长 {mmss(dur)}",
                              path=(f"名字近似（前缀「{apx}」）；" if apx else "")
                                   + verdict[2]),
            image=self._bar(verdict[1]), open=not lazy, tags=(verdict[1],),
        )
        self.group_meta[node] = ("三同", index)
        safe = verdict[1] == "v_ok"
        keep = self._keeper([(p, size) for p in paths]) if safe else None
        self._group_safe[node] = ([p for p in paths if p != keep] if safe else [])

        def fill():
            for path in paths:
                meta = self.result.meta_map.get(path) if self.result else None
                info = f"{meta['w']}×{meta['h']}" if meta and meta.get("w") else ""
                if meta and meta.get("dur"):
                    info += f"　{mmss(meta['dur'])}"
                self._add_file(node, os.path.basename(path),
                               verdict=V_SAFE if (safe and path != keep) else "",
                               size=size, meta=info, path=path, kind="三同", index=index)

        if lazy:
            self._lazy_nodes[node] = fill
            self._lazy_paths[node] = set(paths)
        else:
            fill()

    def _insert_video_group(self, parent, index, group, lazy=False):
        """相似视频分组：组标题给时长/相似度/类型，文件行给分辨率/时长/相似度/关系/包含位置"""
        items = group["items"]
        # items 已按 (-size, path) 排序，items[0] 是最大者；但若有逐字节副本与之等大，
        # items[0] 只是路径序排第一，并非「唯一体积最大」——此时不标「体积最大」，免得误导。
        biggest = (items[0] if len(items) >= 2 and items[0]["size"] > items[1]["size"]
                   else None)
        kind = group.get("kind", "same")
        contains = group.get("contains", {})

        kind_label = "合集包含" if kind == "contains" else "同内容"
        # 结论必须跟「同内容」这个判断一致：功能二的组就是感知上的同一份内容，
        # 只是分辨率/码率/名字不同。写「内容不同」会和左边的「同内容」自相矛盾。
        verdict = V_CONTAIN if kind == "contains" else V_PERCEPTUAL
        note = ("长合集里收录了这些片段，位置见各行「结论」列；感知比对，不是逐字节相同"
                if kind == "contains" else
                "感知哈希判定为同一内容，只是分辨率 / 码率 / 名字不同，不是逐字节相同；"
                "留哪个取决于你要哪个版本")
        total = sum(r["size"] for r in items)
        node = self.tree.insert(
            parent, "end", text=f"第 {index} 组 · {len(items)} 个视频 · {kind_label}",
            values=row_values(verdict=verdict, size=human_size(total),
                              bytes_=f"{total:,}",
                              meta=f"时长约 {mmss(group['dur'])}"
                                   + (f" · 平均相似度 {group['avg_sim']:.1f}%"
                                      if group.get("avg_sim") is not None else ""),
                              path=note),
            image=self._bar("v_info"), open=not lazy, tags=("v_info",),
        )
        self.group_meta[node] = ("相似视频", index)
        # 功能二的组一律不进「一键选中」：同内容 ≠ 可随便删
        self._group_safe[node] = []

        # 反查：某个文件被哪个合集包含、在什么位置
        def location_of(path):
            for (ps, pl), hit in contains.items():
                if ps == path:
                    host = None
                    for r in items:
                        if r["path"] == pl:
                            host = r["name"]
                            break
                    return (f"⊂ 第 {mmss(hit['start'])} 处",
                            f"被「{host or pl}」收录，起于 {mmss(hit['start'])}") if host else (None, None)
            return None, None

        def fill():
            for row in items:
                sim = f"{row['sim']:.1f}%" if row["sim"] is not None else "—"
                relation = row.get("relation", "same")
                loc, loc_note = location_of(row["path"])
                if relation == "container":
                    mark = V_CONTAINER
                elif loc:
                    mark = loc
                elif relation == "contained":
                    mark = V_PART
                elif row is biggest:
                    mark = V_KEEP
                else:
                    mark = ""
                node_id = self._add_file(
                    node, row["name"], verdict=mark, size=row["size"],
                    meta=f"{row['w']}×{row['h']}　{mmss(row['dur'])}　{sim}",
                    path=row["path"], kind="相似视频", index=index)
                if loc_note:
                    self._note[node_id] = loc_note

        if lazy:
            self._lazy_nodes[node] = fill      # 等用户展开这一组时再插
            self._lazy_paths[node] = {row["path"] for row in items}
        else:
            fill()

    # ---------------- 交互 ----------------
    def _on_tree_open(self, _event=None) -> None:
        """懒加载：用户展开某一组时，才把这一组的文件行插进去"""
        node = self.tree.focus()
        if not node:
            return
        fill = self._lazy_nodes.pop(node, None)
        if fill is not None:
            fill()
            self._record_children(node)

    def _paths_of(self, item) -> list[str]:
        meta = self.group_meta.get(item)
        if meta is None:
            return []
        if len(meta) == 3:
            return [meta[2]]
        # 组节点：懒加载时子行还没插进来，这里先补插再遍历——
        # 右键「复制整组路径」/「删除整组」必须拿到完整列表，
        # 不能因为用户没展开过就拿不到路径。
        fill = self._lazy_nodes.pop(item, None)
        if fill is not None:
            fill()
            self._record_children(item)
        paths = []
        for child in self.tree.get_children(item):
            paths.extend(self._paths_of(child))
        return paths

    def on_double_click(self, _event) -> None:
        item = self.tree.focus()
        meta = self.group_meta.get(item) if item else None
        # 只有文件行响应：双击 = 用默认播放器打开这个文件。
        # 组/分区行的展开折叠交给 Treeview 自带的双击行为，不重复处理。
        if meta is not None and len(meta) == 3:
            open_file(meta[2])

    def on_right_click(self, event) -> None:
        item = self.tree.identify_row(event.y)
        if item:
            if item not in self.tree.selection():
                self.tree.selection_set(item)
            self.tree.focus(item)
            self.menu_item = item          # 记住右键点中的行：菜单动作以它为准
            self.menu.tk_popup(event.x_root, event.y_root)

    def _menu_paths(self) -> list[str]:
        """右键/菜单作用的行。优先用鼠标点中的那一行，
        否则多选时 selection() 的第一项可能是别的行（显示对、打开错就出在这）"""
        item = getattr(self, "menu_item", None)
        if item and item in self.tree.selection():
            paths = self._paths_of(item)
            if paths:
                return paths
        return self._selected_paths()

    def _selection_identity(self) -> tuple[set, set]:
        """重绘会清空整棵树：先记下选中的文件路径与组身份，重建后再找回。"""
        paths: set = set()
        groups: set = set()
        for item in self.tree.selection():
            meta = self.group_meta.get(item)
            if meta is None:
                continue
            if len(meta) == 3:
                paths.add(meta[2])
            else:
                groups.add(meta)
        return paths, groups

    def _restore_selection(self, paths: set, groups: set) -> None:
        if not paths and not groups:
            return
        wanted = set(paths)
        for node, fill in list(self._lazy_nodes.items()):
            known = self._lazy_paths.get(node)
            if known and wanted & known:
                self._lazy_nodes.pop(node, None)
                fill()
                self._record_children(node)
                self.tree.item(node, open=True)
        restore = []
        for item, meta in self.group_meta.items():
            if len(meta) == 3:
                if meta[2] in wanted:
                    restore.append(item)
                    wanted.discard(meta[2])
            elif meta in groups:
                restore.append(item)
        if restore:
            self.tree.selection_set(tuple(restore))
            self.tree.see(restore[0])
        self._update_del_count()

    def _selected_paths(self) -> list[str]:
        paths: list[str] = []
        for item in self.tree.selection():
            for p in self._paths_of(item):
                if p not in paths:
                    paths.append(p)
        return paths

    def menu_open(self) -> None:
        paths = self._menu_paths()
        if paths:
            open_file(paths[0])

    def menu_reveal(self) -> None:
        paths = self._menu_paths()
        if paths:
            reveal_in_explorer(paths[0])

    def menu_copy_path(self) -> None:
        paths = self._selected_paths()
        if paths:
            self.root.clipboard_clear()
            self.root.clipboard_append("\n".join(paths))
            self.status_var.set(f"已复制 {len(paths)} 条路径")

    def menu_delete(self) -> None:
        paths = self._selected_paths()
        if not paths:
            return
        preview = "\n".join(paths[:6])
        if len(paths) > 6:
            preview += f"\n… 以及另外 {len(paths) - 6} 个文件"
        if not messagebox.askyesno(APP_TITLE, f"确定要删除下面 {len(paths)} 个文件吗？\n\n{preview}"):
            return
        failed = []
        for p in paths:
            try:
                if sys.platform == "win32":
                    # 成败不看返回码（见 recycle_delete 的说明），统一由下面的
                    # os.path.exists 复核——文件还在才算没删掉。
                    recycle_delete(p)
                else:
                    os.remove(p)
            except Exception:
                failed.append(p)
        remaining = [p for p in paths if os.path.exists(p)]
        if remaining or failed:
            detail = []
            if remaining:
                detail.append(f"{len(remaining)} 个文件删除后仍存在")
            if failed:
                detail.append(f"{len(failed)} 个文件在删除时出错")
            messagebox.showwarning(APP_TITLE, "、".join(detail) + "。")
        deleted = set(paths) - set(remaining)
        if not deleted:
            return
        if self.result is not None and (self.worker is None or not self.worker.is_alive()):
            # 关键：删一个文件不可能让剩下文件之间冒出新关系，
            # 所以直接在内存结果里剔除即可，不必重新遍历/抽帧（原来那一下最慢）
            total = self.result.scanned
            prune_result(self.result, deleted)
            # scanned 是「上次扫描遍历了多少个」的历史值，删文件不该把它抹成剩余数
            # （离线读上次结果时尤其明显：file 清单没存，prune 会把它算成 0）
            self.result.scanned = total
            self.render()
            # 同步结果存档：下次「读取缓存」不必再对已删文件做一次剔除
            save_last_result(self.result)
            parts = self._summary_parts(self.result)
            parts.insert(0, f"已删除 {len(deleted)} 个文件（结果已就地更新）")
            self.status_var.set("；".join(parts))
        else:
            self.start_scan()   # 扫描还没跑过 / 正在跑：退回重扫

    def copy_report(self) -> None:
        if not self.result:
            return
        lines = self.report_lines()
        self.root.clipboard_clear()
        self.root.clipboard_append("\n".join(lines))
        self.status_var.set("结果已复制到剪贴板")

    def clear_cache(self) -> None:
        """删掉全部「只影响速度」的缓存：视频指纹 + 内容哈希。

        扫描存档（断点续扫的 scan_checkpoint.json）**不是**缓存，不在这里动——
        它是「未完成扫描」的状态，该走横幅上的「丢弃」，语义不同。
        上次扫描结果（last_scan_result.json）也不是缓存，同样保留：
        它回答「上次扫出了什么」，删缓存只影响下次扫描速度。
        """
        paths = [(video_cache_path(), "视频指纹"), (content_cache_path(), "内容哈希")]
        existing: list = []
        total = 0
        for path, _name in paths:
            if os.path.exists(path):
                try:
                    total += os.path.getsize(path)
                except OSError:
                    pass
                existing.append(path)
        if not existing:
            messagebox.showinfo(APP_TITLE, "还没有生成缓存。")
            return
        if not messagebox.askyesno(
                APP_TITLE,
                f"删除缓存（视频指纹 + 内容哈希，共 {human_size(total)}）？\n\n"
                "缓存只用来避免重复抽帧和重复算哈希，删掉不影响任何判定结果，"
                "只是下次扫描要重新解码、重新校验。\n"
                "「上次扫描结果」存档不受影响，仍可点「读取缓存」查看。"):
            return
        failed = []
        for path in existing:
            try:
                os.remove(path)
            except OSError as exc:
                failed.append(f"{os.path.basename(path)}: {exc}")
        if failed:
            messagebox.showerror(APP_TITLE, "部分缓存清空失败：\n" + "\n".join(failed))
            return
        self.status_var.set(f"已清空缓存（释放 {human_size(total)}），"
                            "下次扫描会重新抽帧、重新校验内容")

    # ---------------- 读取缓存（上次扫描结果） ----------------
    def load_cached_result(self, path: str | None = None) -> None:
        """「读取缓存」按钮：把上一次正常完成的扫描结果摊回主表，不重新扫描。

        文件被删/移走不会让整份结果读不出来：存档本身不依赖文件存在，
        last_result_to_scan 逐组容错，显示前再用 prune_missing_files 剔除
        已不存在的个别成员，状态栏如实报告跳过了几个。
        没有结果存档时退回原来的「缓存清单」弹窗（至少能看缓存还在不在）。
        """
        if self.worker and self.worker.is_alive():
            messagebox.showinfo(APP_TITLE,
                                "扫描正在进行，等它结束或先停止后再读取上次结果。")
            return
        self.status_var.set("正在读取上次扫描结果…")
        self.root.config(cursor="watch")
        self.root.update_idletasks()
        try:
            data = load_last_result(path)
            res = last_result_to_scan(data) if data else None
            missing = prune_missing_files(res) if res is not None else []
        finally:
            self.root.config(cursor="")
        if res is None:
            self._no_cached_result(path)
            return
        self.result = res
        self.filter_var.set("")
        self.render()
        parts = self._summary_parts(res)
        parts.insert(0, "已载入上次扫描结果")
        bits = []
        if res.root:
            bits.append(f"文件夹 {res.root}")
        if data.get("saved_at"):
            bits.append(f"保存于 {data['saved_at']}")
        if missing:
            bits.append(f"{len(missing)} 个文件已不存在，已从结果中剔除")
        if bits:
            parts.append("（" + "；".join(bits) + "）")
        self.status_var.set("；".join(parts))

    def _no_cached_result(self, path: str | None) -> None:
        """没有可用的结果存档：说清楚原因，有缓存清单就退回去给它看。"""
        target = path or last_result_path()
        if path is not None:
            messagebox.showinfo(APP_TITLE, "没有可用的上次扫描结果存档。")
            self.status_var.set("没有可用的上次扫描结果")
            return
        if os.path.exists(target):
            reason = "上次结果存档损坏或版本过旧，已忽略。"
        else:
            reason = "还没有保存的上次扫描结果（只有正常跑完的扫描才会保存）。"
        self.status_var.set("没有可用的上次扫描结果")
        if os.path.exists(video_cache_path()) or os.path.exists(content_cache_path()):
            messagebox.showinfo(APP_TITLE, reason +
                                "\n\n先显示现有缓存清单，看看下次扫描还能复用多少。")
            self.show_cache()
        else:
            messagebox.showinfo(APP_TITLE, reason +
                                "\n\n扫描一次并正常完成后，这里就能直接看到上次结果。")

    # ---------------- 缓存清单（缓存内容弹窗） ----------------
    def show_cache(self, video_path: str | None = None,
                   content_path: str | None = None) -> None:
        """「缓存清单」按钮：读两个缓存文件，弹窗展示清单。

        与「清空缓存」配对：一个看、一个删。看的是「下次扫描到底能复用什么」——
        按管线标签分别计数（uni/ff/cv/meta 的指纹互不通用，这是「缓存好像没了」
        的标准排查入口），并逐条标出文件已变动 / 已删除 / 版本过旧的条目。
        纯读，不影响任何扫描行为；参数只为测试可注入，界面调用走默认路径。
        """
        self.status_var.set("正在读取缓存…")
        self.root.config(cursor="watch")
        self.root.update_idletasks()
        try:
            inv = cache_inventory(video_path, content_path)
        finally:
            self.root.config(cursor="")
        self._cache_paths = (video_path, content_path)
        if not (inv["video"]["exists"] or inv["content"]["exists"]):
            messagebox.showinfo(APP_TITLE, "还没有生成缓存。扫描一次后，这里会列出"
                                           "视频指纹与内容哈希缓存的内容。")
            self.status_var.set("还没有生成缓存")
            return
        self._cache_dialog(inv)
        v, c = inv["video"], inv["content"]
        self.status_var.set(f"缓存已读取：视频指纹 {v['entries']} 条"
                            f"（可用 {v['usable']}）· 内容哈希 {c['entries']} 条"
                            f"（可用 {c['usable']}）")

    def _cache_dialog(self, inv: dict) -> None:
        """缓存内容弹窗：顶部两个缓存各自的摘要，中间逐条清单，底部导出/刷新/关闭。"""
        t, fnt = self.t, self.fnt
        old = getattr(self, "_cache_win", None)
        if old is not None:
            try:
                if old.winfo_exists():
                    old.destroy()      # 刷新 = 关旧开新，免得两窗各唱各调
            except tk.TclError:
                pass
        win = tk.Toplevel(self.root)
        self._cache_win = win
        win.title("缓存内容")
        win.configure(bg=t["window"])
        win.transient(self.root)
        win.geometry("1060x640")
        win.minsize(720, 420)

        box = tk.Frame(win, bg=t["window"])
        box.pack(fill="both", expand=True, padx=12, pady=10)

        head = tk.Frame(box, bg=t["window"])
        head.pack(fill="x")
        tk.Label(head, text="缓存内容", font=fnt["ui_b"], bg=t["window"],
                 fg=t["text1"]).pack(side="left")
        tk.Label(head, text="只读展示，不影响任何扫描行为；「有效」= 下次扫描能命中",
                 font=fnt["sm"], bg=t["window"], fg=t["text3"]).pack(
                     side="left", padx=(10, 0))

        summary = tk.Frame(box, bg=t["surface"], highlightbackground=t["border"],
                           highlightthickness=1)
        summary.pack(fill="x", pady=(8, 10))
        for info, name in ((inv["video"], "视频指纹缓存"),
                           (inv["content"], "内容哈希缓存")):
            if not info["exists"]:
                text = f"{name}：尚未生成（{info['path']}）"
            else:
                text = self._cache_summary_text(info, name)
            tk.Label(summary, text=text, justify="left", anchor="w", font=fnt["sm"],
                     bg=t["surface"], fg=t["text1"], padx=10, pady=4,
                     wraplength=980).pack(fill="x")

        cols = ("kind", "file", "tag", "hashes", "size", "mtime", "status")
        tree = ttk.Treeview(box, columns=cols, show="headings", height=20)
        for cid, text, width, anchor in (
                ("kind", "类型", 132, "w"), ("file", "文件", 400, "w"),
                ("tag", "管线标签", 132, "w"), ("hashes", "指纹数", 70, "e"),
                ("size", "大小", 88, "e"), ("mtime", "修改时间", 140, "w"),
                ("status", "状态", 104, "w")):
            tree.heading(cid, text=text, anchor=anchor)
            tree.column(cid, width=width, anchor=anchor, minwidth=48,
                        stretch=(cid == "file"))
        tree.tag_configure("warn", foreground=t["warn"])
        tree.tag_configure("dead", foreground=t["disabled"])
        vsb = ttk.Scrollbar(box, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=vsb.set)
        tree.pack(in_=box, side="left", fill="both", expand=True)
        vsb.pack(side="left", fill="y", padx=(2, 0))
        self._cache_fill_tree(tree, inv)

        foot = tk.Frame(box, bg=t["window"])
        foot.pack(fill="x", pady=(8, 0))
        ttk.Button(foot, text="导出CSV",
                   command=lambda: self._export_cache_csv(inv)).pack(side="left")
        ttk.Button(foot, text="刷新", command=self._refresh_cache_dialog).pack(
            side="left", padx=(6, 0))
        ttk.Button(foot, text="关闭", command=win.destroy).pack(side="right")

    def _cache_summary_text(self, info: dict, name: str) -> str:
        """一个缓存文件的摘要文字：占用 / 条目 / 标签分布 / 状态计数。"""
        parts = [f"{name}：{os.path.basename(info['path'])}",
                 f"占用 {human_size(info['size'])} · {info['entries']} 条"]
        if info["hashes"] is not None:
            parts.append(f"指纹 {info['hashes']} 个")
        if info["tags"]:
            tags = " · ".join(f"{tag or '（无标签）'} {n} 条"
                              for tag, n in sorted(info["tags"].items()))
            parts.append(f"管线标签：{tags}")
        order = (CACHE_STATUS_OK, CACHE_STATUS_CHANGED, CACHE_STATUS_DEAD,
                 CACHE_STATUS_STALE, CACHE_STATUS_PARTIAL, CACHE_STATUS_BADKEY)
        counts = info["counts"]
        states = " · ".join(f"{s} {counts[s]}" for s in order if counts.get(s))
        if states:
            parts.append(f"状态：{states}")
        return "　".join(parts)

    def _cache_fill_tree(self, tree, inv: dict) -> None:
        """把两个缓存的条目灌进表格；视频缓存排在前。状态决定行的颜色。"""
        tree.delete(*tree.get_children())
        for info in (inv["video"], inv["content"]):
            for kind, fpath, tag, n_hash, size, mtime_ns, status in info["rows"]:
                tag_name = ("dead" if status == CACHE_STATUS_DEAD
                            else "warn" if status != CACHE_STATUS_OK else "")
                tree.insert("", "end", values=(
                    kind, fpath, tag, str(n_hash), human_size(size),
                    _fmt_cache_mtime(mtime_ns), status), tags=(tag_name,))

    def _refresh_cache_dialog(self) -> None:
        """弹窗里的「刷新」：重读**同一对**缓存文件后原样重建
        （扫描刚往缓存里写过新条目，不用关窗重开）。"""
        video_path, content_path = getattr(self, "_cache_paths", (None, None))
        self._cache_dialog(cache_inventory(video_path, content_path))

    def _export_cache_csv(self, inv: dict) -> None:
        path = filedialog.asksaveasfilename(
            title="保存缓存清单", defaultextension=".csv",
            initialfile="缓存清单.csv", filetypes=[("CSV 文件", "*.csv")])
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8-sig", newline="") as fh:
                writer = csv.writer(fh)
                writer.writerow(["缓存", "类型", "文件", "管线标签", "指纹数",
                                 "文件大小", "修改时间", "状态"])
                for cname, label in (("video", "视频指纹"), ("content", "内容哈希")):
                    for kind, fpath, tag, n_hash, size, mtime_ns, status \
                            in inv[cname]["rows"]:
                        writer.writerow([label, kind, fpath, tag, n_hash,
                                         human_size(size), _fmt_cache_mtime(mtime_ns),
                                         status])
            self.status_var.set(f"缓存清单已导出：{path}")
        except OSError as exc:
            messagebox.showerror(APP_TITLE, f"保存失败：{exc}")

    # ---------------- 报告 ----------------
    def report_rows(self):
        """返回 [(类型, 组号, 文件名, 大小可读, 字节, 说明, 路径), ...]"""
        rows = []
        if not self.result:
            return rows
        res = self.result
        verdict = {"identical": "内容确认相同",
                   "different": "内容不同（不同版本）",
                   "unchecked": "未校验内容"}
        mdesc = self.sort_var.get().startswith("大小降序")
        msign = -1 if mdesc else 1
        for i, group in enumerate(sorted(res.meta_groups,
                                         key=lambda g: (msign * g["size"], g["paths"][0])), 1):
            apx = group.get("approx")
            head = f"三同·名字近似（前缀「{apx}」）" if apx else "三同"
            note = f"{head}（时长 {mmss(group['dur'])}）| {verdict.get(group['verified'], '')}"
            for path in group["paths"]:
                rows.append(("功能一·三同", i, os.path.basename(path),
                             human_size(group["size"]), group["size"], note, path))
        for kind, groups in (("内容重复", res.content_groups), ("同名", res.name_groups)):
            for i, group in enumerate(self._sorted_groups(groups), 1):
                hardlinks = self._hardlink_paths(group)
                for path, size, name in sorted(group, key=lambda f: (-f[1], f[0])):
                    note = "硬链接，未额外占用空间" if path in hardlinks else ""
                    rows.append((kind, i, name, human_size(size), size, note, path))
        desc = self.sort_var.get().startswith("大小降序")
        vsign = -1 if desc else 1
        vgroups = sorted(res.video_groups,
                         key=lambda g: (vsign * max(r["size"] for r in g["items"]),
                                        min(r["path"] for r in g["items"])))
        for i, group in enumerate(vgroups, 1):
            contains = group.get("contains", {})
            for row in group["items"]:
                sim = f"{row['sim']:.1f}%" if row["sim"] is not None else "—"
                info = f"{row['w']}x{row['h']} | {mmss(row['dur'])} | 相似度 {sim}"
                relation = row.get("relation", "same")
                if relation == "container":
                    info += " | 合集"
                elif relation == "contained":
                    info += " | 片段"
                # 包含位置：这个文件被哪个合集包含、在什么位置
                for (ps, pl), hit in contains.items():
                    if ps == row["path"]:
                        host = next((r["name"] for r in group["items"] if r["path"] == pl), pl)
                        info += f" | 在「{host}」第 {mmss(hit['start'])} 处"
                rows.append(("相似视频", i, row["name"], human_size(row["size"]),
                             row["size"], info, row["path"]))
        return rows

    def report_lines(self) -> list[str]:
        lines = [
            f"{APP_TITLE} — 扫描报告",
            f"生成时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
            f"状态：{self.status_var.get()}",
            "-" * 100,
        ]
        current = None
        if self.result:
            for kind, idx, name, readable, size, info, path in self.report_rows():
                tag = (kind, idx)
                if tag != current:
                    current = tag
                    lines.append("")
                    lines.append(f"【{kind}】第 {idx} 组")
                lines.append(f"    {readable:>10}  {info:<34}  {path}" if info
                             else f"    {readable:>10}  {path}")
        return lines

    def export_csv(self) -> None:
        if not self.result:
            messagebox.showinfo(APP_TITLE, "还没有扫描结果，请先扫描。")
            return
        path = filedialog.asksaveasfilename(
            title="保存报告", defaultextension=".csv",
            initialfile="重复文件报告.csv",
            filetypes=[("CSV 文件", "*.csv"), ("文本文件", "*.txt")],
        )
        if not path:
            return
        try:
            if path.lower().endswith(".txt"):
                with open(path, "w", encoding="utf-8-sig", newline="") as fh:
                    fh.write("\n".join(self.report_lines()))
            else:
                with open(path, "w", encoding="utf-8-sig", newline="") as fh:
                    writer = csv.writer(fh)
                    writer.writerow(["类型", "组号", "文件名", "大小", "字节数", "说明", "完整路径"])
                    writer.writerows([tuple(csv_safe(v) for v in row)
                                      for row in self.report_rows()])
            self.status_var.set(f"报告已导出：{path}")
        except OSError as exc:
            messagebox.showerror(APP_TITLE, f"保存失败：{exc}")

    def run(self) -> None:
        self.root.mainloop()


# --------------------------------------------------------------------------
# 命令行自检（不打开界面）：python duplicate_finder.py --selftest <文件夹>
# --------------------------------------------------------------------------
def selftest(folder: str) -> int:
    try:  # 让控制台也能正确显示中文
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    # --contain（旧名 --dense 仍然可用）开启功能二的合集收录
    dense = "--contain" in sys.argv or "--dense" in sys.argv
    # --fuzzy 开启功能一的「名字近似」档
    fuzzy = "--fuzzy" in sys.argv
    dmode = "auto"
    for a in sys.argv:
        if a.startswith("--decode="):
            dmode = a.split("=", 1)[1].strip().lower() or "auto"
    if dmode not in ("auto", "cpu", "gpu"):
        dmode = "auto"
    res = scan_folder(folder, include_sub=True, min_size=1, need_content=True,
                      need_name=True, need_meta=True, need_similar=True,
                      need_meta_fuzzy=fuzzy,
                      video_contain=dense, video_dense_interval=2.0,
                      video_decode_mode=dmode, save_result=False,
                      status=lambda msg: print("  ·", msg))
    print(f"扫描文件数: {res.scanned}  用时 {res.seconds:.2f}s")
    print(f"功能一·三同组: {len(res.meta_groups)}")
    for i, group in enumerate(res.meta_groups, 1):
        vlab = {"identical": "逐字节相同", "different": "内容不同",
                "unchecked": "未校验"}[group["verified"]]
        apx = group.get("approx")
        tag = f"名字近似「{apx}」" if apx else "精确同名"
        print(f"  [三同] 第 {i} 组，{len(group['paths'])} 个 · {human_size(group['size'])}"
              f" · 时长 {mmss(group['dur'])} · {tag} · {vlab}")
        for path in group["paths"]:
            print(f"      {path}")
    print(f"内容重复组: {len(res.content_groups)}   可清理: {human_size(res.wasted_bytes)}")
    for i, group in enumerate(sorted(res.content_groups,
                                     key=lambda g: (-max(s for _, s, _ in g),
                                                    min(f[0] for f in g))), 1):
        print(f"  [重复] 第 {i} 组，{len(group)} 个文件")
        for path, size, _n in sorted(group, key=lambda f: (-f[1], f[0])):
            print(f"      {human_size(size):>10}  {path}")
    print(f"同名组: {len(res.name_groups)}")
    for i, group in enumerate(sorted(res.name_groups,
                                     key=lambda g: (-max(s for _, s, _ in g),
                                                    min(f[0] for f in g))), 1):
        print(f"  [同名] 第 {i} 组，{len(group)} 个文件")
        for path, size, _n in sorted(group, key=lambda f: (-f[1], f[0])):
            print(f"      {human_size(size):>10}  {path}")
    if res.video_groups:
        print(f"相似/合集视频组: {len(res.video_groups)}")
        for i, group in enumerate(res.video_groups, 1):
            avg = f"{group['avg_sim']:.1f}%" if group.get("avg_sim") is not None else "—"
            kind = "合集包含" if group.get("kind") == "contains" else "同内容"
            print(f"  [{kind}] 第 {i} 组，{len(group['items'])} 个，"
                  f"时长约 {mmss(group['dur'])}，平均相似度 {avg}")
            for row in group["items"]:
                sim = f"{row['sim']:.1f}%" if row["sim"] is not None else "—"
                rel = {"same": "", "container": "[合集]", "contained": "[片段]"}.get(row.get("relation"), "")
                print(f"      {human_size(row['size']):>10}  {row['w']}x{row['h']}  "
                      f"{mmss(row['dur'])}  相似度 {sim:>6}{rel}  {row['path']}")
            for (ps, pl), hit in group.get("contains", {}).items():
                print(f"      ↳ 「{os.path.basename(ps)}」在「{os.path.basename(pl)}」"
                      f"第 {mmss(hit['start'])} 处"
                      f"（占合集 {hit['coverage']*100:.0f}%，"
                      f"匹配帧 {hit.get('matched', 0.0)*100:.0f}%）")
    elif res.video_note:
        print(f"相似视频: {res.video_note}")
    bad = res.video_stats.get("undecodable") or []
    if bad:
        print(f"无法解码 {len(bad)} 个视频（已跳过）：{bad[:3]}")
    if res.errors:
        print(f"跳过 {len(res.errors)} 项，例如：{res.errors[:3]}")
    return 0


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] in ("--version", "-V"):
        print(APP_VERSION)
        return 0
    if len(sys.argv) > 1 and sys.argv[1] == "--selftest":
        # 第 2 个参数是文件夹；后面可能还有 --contain / --fuzzy 之类的开关，不能被当成路径
        folder = "."
        for arg in sys.argv[2:]:
            if not arg.startswith("--"):
                folder = arg
                break
        return selftest(folder)
    App().run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
