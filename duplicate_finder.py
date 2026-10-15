# -*- coding: utf-8 -*-
"""
视频重复对比工具 v0.2.2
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

APP_TITLE = "视频重复对比工具 v0.2.2"
APP_VERSION = "0.2.2"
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
              stop: threading.Event | None = None) -> str:
    """计算文件 BLAKE2b 摘要（比 SHA1 快 2~3 倍，结果同样稳定）。
    limit 不为 None 时只读前面 limit 字节；stop 置位时抛 ScanAborted，
    让几十 GB 的大文件也能中途停下，不必等它读完。"""
    # digest_size=20 与 SHA1 同为 160 位，碰撞概率可忽略，但速度快得多
    h = hashlib.blake2b(digest_size=20)
    read = 0
    with open(path, "rb") as fh:
        while True:
            if stop is not None and stop.is_set():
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
    return h.hexdigest()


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
CACHE_VERSION = 5            # 抽帧/哈希方式变更时递增，旧缓存自动作废
# 缓存里最多留多少个指纹。密集模式单个视频最多 DENSE_MAX_FRAMES 帧，按指纹数
# （而不是条目数）限量才真正反映 JSON 的体积上限。
# 上限从 200 万降到 50 万：实测单个 16 位十六进制指纹串占 57 字节，200 万指纹光是
# 常驻内存就要约 139 MB、JSON 约 36 MB，而每次扫描结束都会整体重写一遍。
# 50 万 ≈ 35 MB 内存 / 9 MB JSON，仍够缓存 250 个「2000 帧」的长视频。
CACHE_MAX_HASHES = 500_000
HASH_SIZE = 32               # 算 pHash 前先把帧缩到这个边长（32×32 灰度）
DENSE_MAX_FRAMES = 2000      # 密集模式单个视频的指纹上限（超长视频自动放大抽帧间隔）
# v4：密集抽帧改走 ffmpeg 顺序解码管线（哈希与 v3 的 cv2 seek 管线不通用，
#     缓存键也按管线分开，避免混用导致漏检）。
# v5：缓存键把 hash_size / max_frames 也带上，mtime 改用纳秒（同一秒内改写不再复用
#     旧指纹）。键格式一变，旧条目自然失效，不需要用户手工清缓存。
# v6：新增「元数据条目」（功能一只读容器信息，条目形状是 {dur,w,h,fps,codec}，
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
                      hw: str | None, stop=None, max_frames: int = 6000):
    """ffmpeg 顺序解码 + 按固定间隔抽帧 + 缩到 hash_size 灰度，逐帧算 pHash。

    返回 (hashes, stamps)；hashes 是 16 位十六进制字符串列表，stamps 是每帧秒数。
    - 只回传 hash_size×hash_size 的小帧（45 帧才 46KB），管道搬运开销可忽略；
    - `-threads` + IDLE 优先级：CPU 解码限 2 线程（顺序解码吃不满多核，限住只是不抢
      前台）；走显卡解码时放宽到 8（解码在 GPU，CPU 闲着，限太死反而拖慢缩放与格式
      转换，实测 HEVC 快 20%）。IDLE 优先级保证整进程始终让路给前台程序；
    - hw 非 None 时加 `-hwaccel` 走显卡解码（解码搬到 GPU，CPU 时间几乎为零；
      实测同一管线内 GPU 与 CPU 解出的帧 pHash 差异 ≤1 bit——GPU 缩放器的取整
      和软解不同，但阈值是 10/64，这个量级不影响分组，缓存可共用）；
    - 解码失败/0 帧时返回空列表，由调用方决定回退到 cv2。
    """
    import numpy as np  # cv2 的依赖，必随 opencv-python 存在
    cv2 = load_cv2()
    hasher = cv2.img_hash.PHash_create()
    # CPU 解码限 2 线程：顺序解码吃不满多核，限住只为不抢前台。
    # GPU 解码时画面解码在显卡上、CPU 本来就闲，再限 2 线程只会拖慢后端的缩放/
    # 格式转换——实测 HEVC 1080p 30s：cuda+threads2 = 1601ms，cuda+threads8 = 1340ms
    #（快 20%），所以按是否走显卡区分线程数。
    cmd = [exe, "-hide_banner", "-loglevel", "error", "-nostdin", "-an",
           "-threads", ("8" if hw else "2")]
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
            "v": CACHE_VERSION,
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


# --------------------------------------------------------------------------
# 密集抽帧（固定间隔）+ 序列包含比对：解决「合集包含了别的视频」
# --------------------------------------------------------------------------
FFMPEG_MIN_BYTES = 25 * 1024 * 1024   # 实测拐点：小文件 cv2 seek 只要 17ms，ffmpeg 起进程要 158ms
FFMPEG_ANY_BYTES = 4 * 1024 * 1024    # 「纯 CPU 顺序解码」模式下更激进地走 ffmpeg

# 界面上的「逐帧解码」选项 → 内部代码（见 wants_gpu / route_bytes_for）
# 实测（32 核 + RTX 4060 笔记本，4 个 36~488MB 视频整批逐帧扫描）：
#   OpenCV 逐帧 seek：8.6s 墙钟，平均吃 25.5% 全部核心，峰值 87.8%  ← 会满载
#   ffmpeg 顺序解码：7~19s 墙钟，平均 0.3%，峰值 2.9%              ← 完全不抢前台
DECODE_MODES = [
    ("自动（推荐）：大文件顺序解码，HEVC/AV1/VP9 走显卡", "auto"),
    ("更省 CPU：全部走显卡解码（重码流明显，普通 H264 会更慢）", "gpu"),
    ("更快：只用 CPU 顺序解码（小文件也提前走顺序解码）", "cpu"),
]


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


def _via_ffmpeg(cv2, ffexe, path, meta, mode, hash_size, stop,
                interval, max_frames=2000):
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
                          "interval": round(eff, 3), "v": CACHE_VERSION})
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

    # ffmpeg 只在收录模式参与（整片模式抽 12 帧用 cv2 seek 就够快）。
    # 关键约束：本批视频必须走同一条管线——两条管线取帧位置不同，pHash 不通用，
    # 混批会在严格阈值下漏检。所以整批一起路由，用「中位数大小」决定：
    #   中位数偏小 → 全部用 OpenCV 就地 seek（省掉每个文件 ~150ms 的起进程开销）；
    #   中位数够大 → 全部交给 ffmpeg 顺序解码（省掉逐帧 seek 反复解 GOP 的 CPU）。
    # 用中位数而不是平均值，避免「一个超大文件把一堆小文件也拖去起进程」。
    ffexe = find_ffmpeg() if contain else None
    ff_reason = ""
    if ffexe:
        sizes = sorted(f[1] for f in videos)
        if sizes[len(sizes) // 2] < route_bytes_for(decode_mode):
            ffexe = None
            ff_reason = "本批多为小文件，OpenCV 就地取帧更快"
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
        # ffmpeg 子进程本身是 IDLE 优先级 + 限 2 线程，再开 3 路足够吃满空闲核心；
        # 开更多只会让切换开销变大，对速度没帮助。
        workers = min(3, cpu)
    else:
        workers = min(4, cpu) if total <= 300 else 2

    def probe(item):
        if contain:
            return probe_video_dense(cv2, item[0], interval=dense_interval,
                                     cache=cache, stop=stop, ffexe=ffexe,
                                     mode=decode_mode, hits=hits)
        return probe_video(cv2, item[0], frame_count, cache=cache, stop=stop, hits=hits)

    aborted = False
    with ThreadPoolExecutor(max_workers=workers,
                            initializer=lower_thread_priority) as pool:
        futures = {pool.submit(probe, item): item for item in videos}
        for fut in as_completed(futures):
            item = futures[fut]
            try:
                entry = fut.result()
            except ScanAborted:
                entry, aborted = None, True
            except Exception:
                entry = None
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
            if aborted or stopped():
                for f in futures:
                    f.cancel()
                aborted = True
                break
            if done % 5 == 0 or done == total:
                emit(f"正在抽帧分析… {done:,}/{total:,}")

    # 已解码的指纹照常写缓存：下次再扫同一批视频不用从头解码
    save_video_cache(cache_path, cache)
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

    for i, (a, b) in enumerate(same_pairs, 1):
        if stopped():
            return []
        pa, pb = a[0][0], b[0][0]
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

    # 一个合集通常要和多个片段比对，把指纹预先转成 uint64 数组缓存起来，
    # 省掉每个配对都重新解析一遍十六进制字符串的开销（原先是纯浪费的重复劳动）。
    u64_cache: dict = {}

    def u64_of(path, entry):
        if _np is None:
            return None
        arr = u64_cache.get(path)
        if arr is None:
            arr = _u64_array(entry["hash"])
            u64_cache[path] = arr
        return arr

    for j, (short, long) in enumerate(cont_pairs, 1):
        if stopped():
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
        self.files: list[tuple[str, int, str]] = []          # (完整路径, 字节, 文件名)
        self.content_groups: list[list[tuple[str, int, str]]] = []
        self.name_groups: list[list[tuple[str, int, str]]] = []
        self.meta_groups: list[dict] = []      # 功能一：同名+同大小+同时长 三同分组
        self.video_groups: list[dict] = []                    # 相似视频分组
        self.video_note = ""                                  # 相似视频相关的提示/错误
        self.video_stats: dict = {}                           # 抽帧实况（命中缓存数、无法解码的文件）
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
    snap.files = list(res.files)
    snap.content_groups = [list(g) for g in res.content_groups]
    snap.name_groups = [list(g) for g in res.name_groups]
    snap.meta_groups = [dict(g) for g in res.meta_groups]
    snap.video_groups = [dict(g) for g in res.video_groups]
    snap.video_note = res.video_note
    snap.video_stats = dict(res.video_stats)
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
                # 哈希结果被删掉了（不该发生），宁可退回「未校验」也不要给出错结论
                g2["verified"] = "unchecked"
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
) -> ScanResult:
    """遍历文件夹并分组，返回 ScanResult。status 是进度回调，stop 用于中途停止。

    partial：功能一（名字+大小+时长）做完就回调一次当前结果，让界面**先把三同
    分组显示出来**，不用等后面几十秒的内容级比对（功能二）。
    阶段顺序按成本排：遍历 → 功能一（只读容器）→ 逐字节查重 → 同名 → 功能二（抽帧）。
    """
    result = ScanResult()
    emit = status if status is not None else (lambda _msg: None)
    t0 = time.time()

    def stopped() -> bool:
        return stop is not None and stop.is_set()

    # ---------- 第一步：遍历目录，收集文件 ----------
    # 用 os.scandir 而不是 os.walk + os.stat：目录项的类型和大小在枚举时
    # 就一并返回，每个文件少一次系统调用，遍历大量文件时磁盘压力明显更小。
    emit("正在遍历文件夹…")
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
        if stopped():
            result.stopped = True
            return result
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
                    if seen % 2000 == 0 and stopped():
                        result.stopped = True
                        return result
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

    # ---------- 第二步：功能一 · 元数据「三同」（名字 + 大小 + 时长）----------
    # 只读视频容器信息（约 15ms/个，不解码画面），所以这一步几乎总是最先出结果。
    # 做完立刻通过 partial 交给界面显示：用户要的正是「先遍历一遍名字/大小/时长，
    # 先显示出来」，内容级比对（功能二）在下面慢慢跑。
    if need_meta and not stopped():
        videos = [f for f in result.files
                  if os.path.splitext(f[2])[1].lower() in VIDEO_EXTS and f[1] >= 1024]
        if not videos:
            result.phase = "功能一：没有找到视频文件"
        elif load_cv2() is None:
            result.phase = "功能一：未检测到 OpenCV，读不出时长"
        else:
            emit(f"功能一：正在读取 {len(videos):,} 个视频的容器信息（时长/分辨率，不解码画面）…")
            cache_path = video_cache_path()
            mcache = load_video_cache(cache_path)
            m_hits: set[str] = set()
            done = 0
            cpu = os.cpu_count() or 2
            # 读容器属性主要是磁盘 IO，并发可以比解码线程多一些
            with ThreadPoolExecutor(max_workers=min(6, cpu),
                                    initializer=lower_thread_priority) as pool:
                futs = {pool.submit(read_video_meta, item[0], None, mcache, stop, m_hits):
                        item[0] for item in videos}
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
                    if aborted or stopped():
                        for f in futs:
                            f.cancel()
                        aborted = True
                        break
                    if done % 50 == 0 or done == len(videos):
                        emit(f"功能一：读取容器信息… {done:,}/{len(videos):,}")
            save_video_cache(cache_path, mcache)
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
                                                  "approx": prefix})

                # 精确三同组 + 名字近似组（勾选了才有）一起走同一套内容校验
                pending_groups = [
                    {"name": os.path.basename(min(paths)), "size": size, "dur": float(dur),
                     "paths": sorted(paths), "verified": "unchecked"}
                    for (nk, size, dur), paths in by_key.items() if len(paths) >= 2
                ]
                pending_groups.extend(approx_groups)
                for group in pending_groups:
                    paths = group["paths"]
                    size = group["size"]
                    # ≤NAME_HASH_LIMIT 才自动校验内容：宁可如实标注「未校验」，
                    # 也不为了几行标注把整套大素材重读一遍。
                    if size <= NAME_HASH_LIMIT and not result.stopped:
                        digests, failed = set(), False
                        for p in paths:
                            if p not in result.hash_map:
                                try:
                                    result.hash_map[p] = read_hash(p, stop=stop)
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
                    result.meta_groups.append(group)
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

    # ---------- 第三步：内容完全相同的重复文件（逐字节，所有类型）----------
    if need_content and not stopped():
        size_count = Counter(sz for _, sz, _ in result.files)
        candidates = [f for f in result.files if size_count[f[1]] > 1]  # 只有大小相同的才可能重复
        if candidates:
            emit(f"正在比对 {len(candidates):,} 个大小相同的候选文件…")
            head_groups: dict[tuple[int, str], list[str]] = defaultdict(list)
            for i, (path, size, _n) in enumerate(candidates, 1):
                if stopped():
                    result.stopped = True
                    return result
                # 功能一已算过完整哈希的小文件（size ≤ HEAD_LIMIT 时「读头」=「读全文」，
                # 两种哈希相等）直接复用，省一次打开文件。
                digest = result.hash_map.get(path) if size <= HEAD_LIMIT else None
                if digest is None:
                    try:
                        digest = read_hash(path, HEAD_LIMIT, stop)
                    except ScanAborted:
                        result.stopped = True
                        return result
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
                    if stopped():
                        result.stopped = True
                        return result
                    # 功能一（三同 ≤50MB）已经算过完整哈希的直接复用，不再重读一遍磁盘。
                    # 走到这里 hash_map 里只可能是「完整哈希」：比文件头还小的文件在上面的
                    # size <= HEAD_LIMIT 分支就处理完了，不会带着头哈希混进这一轮。
                    digest = result.hash_map.get(p)
                    if digest is None:
                        try:
                            digest = read_hash(p, stop=stop)
                        except ScanAborted:
                            result.stopped = True
                            return result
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

    # ---------- 第四步：找文件名相同的文件（通用，所有类型）----------
    if need_name and not stopped():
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
                if stopped():
                    result.stopped = True
                    return result
                try:
                    result.hash_map[path] = read_hash(path, stop=stop)
                except ScanAborted:
                    result.stopped = True
                    return result
                except OSError as exc:
                    result.errors.append(f"{path}: {exc}")
                if i % 50 == 0:
                    emit(f"正在校验同名文件的内容… {i:,}/{len(todo):,}")

    # ---------- 第五步：功能二 · 视频内容对比（抽帧 + 感知哈希）----------
    # 「相同视频」始终比对；勾选 contain（合集收录）时同一次扫描顺带滑窗定位
    # 「长合集里收录了哪些小视频」，两类结论一起给出。
    if need_similar and not stopped():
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

    result.seconds = time.time() - t0
    # 收尾：没有设置过阶段（只跑通用查重的老路径）、或阶段停在功能二进行中的，
    # 统一落到「扫描完成」；有意义的阶段（功能一完成/功能二完成）保留原值。
    if not result.stopped and (not result.phase
                               or result.phase.startswith("功能二：抽帧")):
        result.phase = "扫描完成"
    return result


# --------------------------------------------------------------------------
# 图形界面
# --------------------------------------------------------------------------
class App:
    def __init__(self, master: tk.Tk | None = None) -> None:
        self.root = master or tk.Tk()
        self.root.title(APP_TITLE)
        self.root.geometry("1320x780")
        self.root.minsize(980, 580)

        self.queue: queue.Queue = queue.Queue()
        self.stop_event = threading.Event()
        self.worker: threading.Thread | None = None
        self.menu_item = None
        self.result: ScanResult | None = None
        self.lazy_note = ""                                # 结果集折叠时的提示（拼进摘要）
        self.group_meta: dict[str, tuple[str, int]] = {}   # tree item -> (类型, 组号)
        self._lazy_nodes: dict = {}      # 懒加载：组节点 -> 「插入该组文件行」的函数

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
            self.status_var.set("提示：未检测到 OpenCV（cv2），功能一「名字+大小+时长 三同」与功能二「视频内容对比」已禁用；"
                                "内容查重与同名分组不受影响")

        self.root.after(100, self._poll_queue)

    # ---------------- 界面搭建 ----------------
    def _build_ui(self) -> None:
        """外观：仿桌面工具的分区卡片式布局。只动表现层，
        所有被测钩子（tree / status_var / group_meta / _lazy_nodes / 各 *_chk、*_var、
        btn_start / btn_stop / progress / decode_box / ffmpeg_hint）保持原名不变。"""
        style = ttk.Style()
        try:
            style.theme_use("vista")
        except tk.TclError:
            pass
        base = ("Microsoft YaHei UI", 10)
        small = ("Microsoft YaHei UI", 9)
        style.configure(".", font=base)
        style.configure("Treeview", rowheight=25, font=base)
        style.configure("Treeview.Heading", font=("Microsoft YaHei UI", 9, "bold"))
        style.configure("TButton", padding=(10, 4))
        style.configure("Accent.TButton", padding=(16, 5), font=("Microsoft YaHei UI", 10, "bold"))
        style.configure("TCheckbutton", font=base)
        # 注意：vista 主题下自设 Frame/Label 背景色不一定画得出来，所以分区靠 Labelframe 的
        # 边框与标题，弱化文字只靠前景色，避免「半白半灰」的花屏。
        style.configure("TLabelframe", borderwidth=1, relief="solid", padding=(8, 4))
        style.configure("TLabelframe.Label", font=("Microsoft YaHei UI", 9, "bold"),
                        foreground="#2c3e50")
        style.configure("Muted.TLabel", foreground="#6b7280", font=small)
        style.configure("TNotebook.Tab", padding=(14, 6), font=base)

        wrap = ttk.Frame(self.root)
        wrap.pack(fill="both", expand=True, padx=8, pady=(8, 0))

        # ===== 顶部：文件夹选择 + 开始/停止（独立卡片，最显眼）=====
        top = ttk.Frame(wrap)
        top.pack(fill="x", padx=8, pady=8)
        ttk.Label(top, text="文件夹", style="Muted.TLabel").pack(side="left", padx=(6, 6))
        entry = ttk.Entry(top, textvariable=self.folder_var, font=base)
        entry.pack(side="left", fill="x", expand=True, padx=(0, 8))
        ttk.Button(top, text="选择文件夹…", command=self.choose_folder).pack(side="left", padx=(0, 6))
        self.btn_start = ttk.Button(top, text="开始扫描", command=self.start_scan,
                                    style="Accent.TButton")
        self.btn_start.pack(side="left", padx=(0, 6))
        self.btn_stop = ttk.Button(top, text="停止", command=self.stop_scan, state="disabled")
        self.btn_stop.pack(side="left", padx=(0, 6))

        # ===== 选项区：三个功能块各一张卡片，横向排布 =====
        opts = ttk.Frame(wrap)
        opts.pack(fill="x", padx=8, pady=(0, 6))
        opts.columnconfigure(1, weight=1)
        opts.columnconfigure(2, weight=2)

        # —— 卡片 1：扫描范围 ——
        scope = ttk.LabelFrame(opts, text="扫描范围")
        scope.grid(row=0, column=0, sticky="n", padx=(0, 8), pady=0)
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
        feats = ttk.LabelFrame(opts, text="视频比对")
        feats.grid(row=0, column=1, sticky="new", padx=(0, 8))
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

        # —— 卡片 3：功能二参数 ——
        params = ttk.LabelFrame(opts, text="比对参数（功能二）")
        params.grid(row=0, column=2, sticky="new")
        grid = ttk.Frame(params)
        grid.grid(row=0, column=0, sticky="w", padx=8, pady=4)
        labels = (
            ("抽帧数（4~48）", self.frames_var, 4, 48),
            ("平均汉明距离 ≤（0~32）", self.dist_var, 0, 32),
            ("时长容差 %", self.dtol_var, 1, 50),
            ("跳过短于（秒）", self.vmin_var, 0, 600),
            ("合集抽帧间隔（秒）", self.dense_interval_var, 1, 10),
        )
        for r, (text, var, lo, hi) in enumerate(labels):
            ttk.Label(grid, text=text, style="Muted.TLabel").grid(
                row=r, column=0, sticky="w", padx=(0, 8), pady=2)
            ttk.Spinbox(grid, from_=lo, to=hi, width=5, textvariable=var,
                        justify="center").grid(row=r, column=1, sticky="w", pady=2)
        pf = ttk.Frame(params)
        pf.grid(row=1, column=0, sticky="w", padx=8, pady=(2, 6))
        ttk.Label(pf, text="逐帧解码", style="Muted.TLabel").pack(side="left", padx=(0, 6))
        self.decode_box = ttk.Combobox(pf, textvariable=self.decode_var, width=36,
                                       state="readonly",
                                       values=[label for label, _ in DECODE_MODES])
        self.decode_box.pack(side="left")
        self.ffmpeg_hint = ttk.Label(params, text="", style="Muted.TLabel", justify="left",
                                     wraplength=460)
        self.ffmpeg_hint.grid(row=3, column=0, sticky="w", padx=8, pady=(0, 6))
        ff = find_ffmpeg()
        if ff:
            self.ffmpeg_hint.configure(
                text="已找到 ffmpeg.exe：顺序解码提速、低优先级不抢前台")
        else:
            self.ffmpeg_hint.configure(
                foreground="#b36b00",
                text="未找到 ffmpeg.exe：把它放到本工具同目录，可大幅提速并降低 CPU 占用")

        # ===== 结果区：上方工具条（排序 + 查找），表头可点排序 =====
        mid = ttk.Frame(wrap)
        mid.pack(fill="both", expand=True, padx=8, pady=(0, 6))

        toolbar = ttk.Frame(mid)
        toolbar.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 4))
        ttk.Label(toolbar, text="排序", style="Muted.TLabel").pack(side="left", padx=(2, 6))
        sort_box = ttk.Combobox(toolbar, textvariable=self.sort_var, width=17, state="readonly",
                                values=["大小降序（大 → 小）", "大小升序（小 → 大）"])
        sort_box.pack(side="left", padx=(0, 16))
        sort_box.bind("<<ComboboxSelected>>", lambda _e: self.render())
        ttk.Label(toolbar, text="结果内查找", style="Muted.TLabel").pack(side="left", padx=(0, 6))
        self.filter_var = tk.StringVar()
        self.filter_entry = ttk.Entry(toolbar, textvariable=self.filter_var, width=24)
        self.filter_entry.pack(side="left")
        self.filter_entry.bind("<KeyRelease>", lambda _e: self.apply_filter())
        self.filter_entry.bind("<Escape>", lambda _e: (self.filter_var.set(""),
                                                        self.apply_filter()))
        ttk.Label(toolbar, text="（命中行标黄；按表头可再排序）",
                  style="Muted.TLabel").pack(side="left", padx=(8, 0))
        for text, cmd in reversed([("清空指纹缓存", self.clear_cache),
                                   ("复制结果", self.copy_report),
                                   ("导出报告(CSV)", self.export_csv)]):
            ttk.Button(toolbar, text=text, command=cmd).pack(side="right", padx=(0, 5))

        columns = ("size", "bytes", "info", "path")
        self.tree = ttk.Treeview(mid, columns=columns, show="tree headings",
                                 selectmode="extended")
        self.tree.heading("#0", text="文件 / 分组", anchor="w")
        self._column_defs = {
            "size": ("大小", "e"), "bytes": ("字节数", "e"),
            "info": ("分辨率/时长/相似度", "w"), "path": ("完整路径", "w"),
        }
        for cid, (text, anchor) in self._column_defs.items():
            self.tree.heading(cid, text=text, anchor=anchor,
                              command=lambda c=cid: self.sort_by_column(c))
        self.tree.column("#0", width=480, minwidth=200)
        self.tree.column("size", width=92, anchor="e", stretch=False)
        self.tree.column("bytes", width=110, anchor="e", stretch=False)
        self.tree.column("info", width=230, anchor="w", stretch=False)
        self.tree.column("path", width=480, minwidth=200)

        vsb = ttk.Scrollbar(mid, orient="vertical", command=self.tree.yview)
        hsb = ttk.Scrollbar(mid, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.tree.grid(row=1, column=0, sticky="nsew")
        vsb.grid(row=1, column=1, sticky="ns")
        hsb.grid(row=2, column=0, sticky="ew")
        mid.rowconfigure(1, weight=1)
        mid.columnconfigure(0, weight=1)

        self.tree.tag_configure("section", background="#dce9ff",
                                font=("Microsoft YaHei UI", 10, "bold"), foreground="#14315c")
        self.tree.tag_configure("group", background="#eef4ff",
                                font=("Microsoft YaHei UI", 9, "bold"), foreground="#22406b")
        self.tree.tag_configure("file", foreground="#1f2d3d")
        self.tree.tag_configure("file_alt", background="#f7f9fc", foreground="#1f2d3d")
        self.tree.tag_configure("matched", background="#fff4c2")
        self.tree.tag_configure("dim", foreground="#9aa3ad")

        self.tree.bind("<Double-1>", self.on_double_click)
        self.tree.bind("<Button-3>", self.on_right_click)
        self.tree.bind("<<TreeviewOpen>>", self._on_tree_open)   # 懒加载的触发点
        self.tree.bind("<Prior>", self._key_expand)
        self.tree.bind("<Next>", self._key_expand)
        self.tree.bind("<Delete>", lambda _e: self.menu_delete())
        self.tree.bind("<Return>", lambda _e: self.menu_open())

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

        # ===== 底部：状态文字 + 进度 =====
        bottom = ttk.Frame(wrap)
        bottom.pack(fill="x", padx=0, pady=(0, 4))
        self.progress = ttk.Progressbar(bottom, mode="determinate", length=200, maximum=100,
                                        value=0)
        self.progress.pack(side="right", padx=(8, 10))
        self.pct_var = tk.StringVar(value="")
        ttk.Label(bottom, textvariable=self.pct_var, style="Muted.TLabel",
                  width=5, anchor="e").pack(side="right")
        ttk.Label(bottom, textvariable=self.status_var, anchor="w", justify="left",
                  style="Muted.TLabel", wraplength=1000).pack(side="left", fill="x",
                                                              expand=True, padx=(6, 8))

        # 提示（挂在 wrap 里：root 默认底色是系统灰，与卡片区会有色差）
        tip = ttk.Label(
            wrap,
            text="提示：双击行打开文件；右键可打开所在文件夹 / 复制路径 / 删除（移入回收站，先确认）；"
                 "点表头排序，「结果内查找」过滤；Ctrl+C 复制，Delete 删除，PageUp/PageDown 整组展开。",
            style="Muted.TLabel", justify="left",
        )
        tip.pack(fill="x", padx=8, pady=(0, 8))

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
        cols = ("size", "bytes", "info", "path")

        def sortval(node):
            vals = self.tree.item(node, "values")
            raw = vals[cols.index(key)] if len(vals) > cols.index(key) else ""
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
        text, anchor = self._column_defs[col]
        self.tree.heading(col, text=text + arrow, anchor=anchor)

    def _reset_headings(self) -> None:
        for cid, (text, anchor) in self._column_defs.items():
            self.tree.heading(cid, text=text, anchor=anchor)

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
                   + str(vals[-1] if vals else "")).casefold()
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
        """把界面上的「逐帧解码」标签换成内部代码（auto/gpu/cpu）。"""
        label = self.decode_var.get()
        for text, code in DECODE_MODES:
            if text == label:
                return code
        return "auto"

    def start_scan(self) -> None:
        if self.worker and self.worker.is_alive():
            return
        folder = self.folder_var.get().strip().strip('"')
        if not folder or not os.path.isdir(folder):
            messagebox.showwarning(APP_TITLE, "请先选择一个存在的文件夹。")
            return

        self.result = None
        self.group_meta.clear()
        self.tree.delete(*self.tree.get_children())
        self.filter_var.set("")
        self.stop_event.clear()
        self.btn_start.configure(state="disabled")
        self.btn_stop.configure(state="normal")
        self.progress.config(mode="indeterminate")
        self.progress.start(25)
        self.pct_var.set("")
        self.status_var.set("正在扫描…")

        args = dict(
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
            status=lambda msg: self.queue.put(("status", msg)),
            # 功能一出结果就推一份快照：先显示三同分组，不等后面的抽帧比对
            partial=lambda snap: self.queue.put(("partial", snap)),
            stop=self.stop_event,
        )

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
        self.stop_event.set()
        self.btn_stop.configure(state="disabled")   # 防止重复点击
        self.status_var.set("正在停止…（当前这一步收尾，通常一两秒内）")

    def _poll_queue(self) -> None:
        try:
            while True:
                kind, payload = self.queue.get_nowait()
                try:
                    if kind == "status":
                        # 已请求停止：不再刷新进度数字，否则看起来像“没停下来还在继续”
                        if self.stop_event.is_set():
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
                    elif kind == "error":
                        self.finish_controls()
                        messagebox.showerror(APP_TITLE, f"扫描出错：\n{payload}")
                except Exception as exc:      # 单个消息出错不能拖垮轮询
                    self.finish_controls()
                    self.status_var.set(f"处理结果时出错：{type(exc).__name__}: {exc}")
        except queue.Empty:
            pass
        finally:                              # 无论如何都要继续轮询
            self.root.after(100, self._poll_queue)

    def finish_controls(self) -> None:
        self.progress.stop()
        # 切回确定模式并归零：跑马灯 stop() 会残留一格绿色，归零后干净
        self.progress.config(mode="determinate", value=0)
        self.pct_var.set("")
        self.btn_start.configure(state="normal")
        self.btn_stop.configure(state="disabled")

    def on_result(self, res: ScanResult) -> None:
        self.result = res
        self.render()
        self.finish_controls()
        self.status_var.set("；".join(self._summary_parts(res)))

    def _summary_parts(self, res: ScanResult) -> list:
        parts = [f"共扫描 {res.scanned:,} 个文件，用时 {res.seconds:.1f} 秒"]
        if res.meta_groups:
            n_id = sum(1 for g in res.meta_groups if g["verified"] == "identical")
            n_df = sum(1 for g in res.meta_groups if g["verified"] == "different")
            n_uc = sum(1 for g in res.meta_groups if g["verified"] == "unchecked")
            desc = [f"确认相同 {n_id}" if n_id else "",
                    f"不同版本 {n_df}" if n_df else "",
                    f"未校验 {n_uc}" if n_uc else ""]
            desc = " / ".join(x for x in desc if x)
            n_apx = sum(1 for g in res.meta_groups if g.get("approx"))
            parts.append(f"功能一（名字+大小+时长三同）{len(res.meta_groups)} 组"
                         + (f"（含名字近似 {n_apx} 组）" if n_apx else "")
                         + f"（{desc}）")
        elif self.meta_var.get() and res.phase.startswith("功能一"):
            parts.append(res.phase)
        if res.content_groups:
            dup_files = sum(len(g) for g in res.content_groups)
            parts.append(f"内容重复 {len(res.content_groups)} 组（{dup_files} 个文件）")
            parts.append(f"可清理空间约 {human_size(res.wasted_bytes)}")
        elif self.dup_var.get():
            parts.append("没有发现内容重复的文件")
        if res.name_groups:
            parts.append(f"同名 {len(res.name_groups)} 组")
        elif self.name_var.get():
            parts.append("没有发现同名文件")
        if self.similar_var.get() or self.dense_var.get():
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
        self.tree.delete(*self.tree.get_children())
        self.group_meta.clear()
        self._lazy_nodes.clear()
        res = self.result
        if res is None:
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
            sec = self.tree.insert(
                "", "end", text=f"■ 功能一 · 名字+大小+时长 三同（{len(res.meta_groups)} 组，"
                                f"{secs} 个文件"
                                + (f"，其中名字近似 {n_apx} 组" if n_apx else "") + "）",
                values=("", "", "", ""), open=show_all, tags=("section",),
            )
            groups = sorted(res.meta_groups, key=lambda g: (sgn * g["size"], g["paths"][0]))
            for i, group in enumerate(groups, 1):
                self._insert_meta_group(sec, i, group, lazy=lazy)

        if res.content_groups:
            total = sum(sz for g in res.content_groups for _, sz, _ in g)
            sec = self.tree.insert(
                "", "end", text=f"■ 内容相同的重复文件（{len(res.content_groups)} 组，"
                                f"合计 {human_size(total)}）",
                values=("", "", "", ""), open=show_all, tags=("section",),
            )
            for i, group in enumerate(self._sorted_groups(res.content_groups), 1):
                self._insert_group(sec, "内容重复", i, group, desc, lazy=lazy)

        if res.name_groups:
            sec = self.tree.insert(
                "", "end", text=f"■ 文件名相同的文件（{len(res.name_groups)} 组）",
                values=("", "", "", ""), open=show_all, tags=("section",),
            )
            for i, group in enumerate(self._sorted_groups(res.name_groups), 1):
                self._insert_group(sec, "同名", i, group, desc, check_identical=True, lazy=lazy)

        if res.video_groups:
            videos = sum(len(g["items"]) for g in res.video_groups)
            n_cont = sum(1 for g in res.video_groups if g.get("kind") == "contains")
            head = "功能二 · 视频内容对比" if n_cont else "功能二 · 相同视频/版本"
            extra = f"，其中合集包含 {n_cont} 组" if n_cont else ""
            sec = self.tree.insert(
                "", "end", text=f"■ {head}（{len(res.video_groups)} 组，共 {videos} 个文件"
                                f"{extra}；感知比对，非逐字节相同）",
                values=("", "", "", ""), open=show_all, tags=("section",),
            )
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
        if self.filter_var.get().strip():
            self.apply_filter()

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
        note = ""
        if check_identical:
            sizes = {sz for _, sz, _ in items}
            hashes = {self.result.hash_map.get(p) for p, _, _ in items} if self.result else set()
            if len(sizes) == 1 and None not in hashes and len(hashes) == 1:
                note = "　·　内容也完全相同"
            elif len(sizes) == 1 and any(sz > NAME_HASH_LIMIT for _, sz, _ in items):
                # 只查同名的模式下也走这里：如实说明「没查」，不要让人以为内容不同
                note = f"　·　超过 {human_size(NAME_HASH_LIMIT)}，未校验内容"
        title = (f"第 {index} 组 · {len(items)} 个文件 · 合计 {human_size(total)}"
                 f"（{'大的在前' if desc else '小的在前'}）{note}")
        node = self.tree.insert(
            parent, "end", text=title,
            values=(human_size(total), f"{total:,}", "", ""),
            open=not lazy, tags=("group",),
        )
        self.group_meta[node] = (kind, index)
        hardlinks = self._hardlink_paths(items)

        def fill():
            for n, (path, size, name) in enumerate(items):
                child = self.tree.insert(
                    node, "end", text=name,
                    values=(human_size(size), f"{size:,}",
                            "硬链接，未额外占用空间" if path in hardlinks else "", path),
                    tags=("file" if n % 2 == 0 else "file_alt",),
                )
                self.group_meta[child] = (kind, index, path)

        if lazy:
            self._lazy_nodes[node] = fill      # 等用户展开这一组时再插
        else:
            fill()

    def _insert_meta_group(self, parent, index, group, lazy=False):
        """功能一分组：同名 + 同大小 + 同时长；组标题带内容校验结论。"""
        paths = group["paths"]
        size, dur = group["size"], group["dur"]
        verdict = {"identical": "逐字节相同，可放心只留一个",
                   "different": "内容不同（重编码/不同版本）→ 用功能二判断是否同一内容",
                   "unchecked": f"超过 {human_size(NAME_HASH_LIMIT)}，未校验内容"}
        apx = group.get("approx")
        title = (f"第 {index} 组 · {len(paths)} 个文件 · 各 {human_size(size)} · "
                 f"时长 {mmss(dur)}"
                 + (f"　·　名字近似（前缀「{apx}」）" if apx else "")
                 + f"　·　{verdict.get(group['verified'], '')}")
        node = self.tree.insert(
            parent, "end", text=title,
            values=(human_size(size), f"{size:,}", f"时长 {mmss(dur)}", ""),
            open=not lazy, tags=("group",),
        )
        self.group_meta[node] = ("三同", index)

        def fill():
            for n, path in enumerate(paths):
                meta = self.result.meta_map.get(path) if self.result else None
                info = f"{meta['w']}×{meta['h']}" if meta and meta.get("w") else ""
                if meta and meta.get("dur"):
                    info += f"　{mmss(meta['dur'])}"
                child = self.tree.insert(
                    node, "end", text=os.path.basename(path),
                    values=(human_size(size), f"{size:,}", info, path),
                    tags=("file" if n % 2 == 0 else "file_alt",),
                )
                self.group_meta[child] = ("三同", index, path)

        if lazy:
            self._lazy_nodes[node] = fill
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
        title = f"第 {index} 组 · {len(items)} 个视频 · [{kind_label}] · 时长约 {mmss(group['dur'])}"
        if group.get("avg_sim") is not None:
            title += f" · 平均相似度 {group['avg_sim']:.1f}%"
        node = self.tree.insert(
            parent, "end", text=title,
            values=(human_size(sum(r["size"] for r in items)),
                    f"{sum(r['size'] for r in items):,}", "", ""),
            open=not lazy, tags=("group",),
        )
        self.group_meta[node] = ("相似视频", index)

        # 反查：某个文件被哪个合集包含、在什么位置
        def location_of(path):
            for (ps, pl), hit in contains.items():
                if ps == path:
                    host = None
                    for r in items:
                        if r["path"] == pl:
                            host = r["name"]
                            break
                    return f"⊂ 在「{host or pl}」第 {mmss(hit['start'])} 处" if host else None
            return None

        def fill():
            for n, row in enumerate(items):
                sim = f"相似度 {row['sim']:.1f}%" if row["sim"] is not None else "相似度 —"
                relation = row.get("relation", "same")
                mark = ""
                if relation == "container":
                    mark = "【合集】"
                elif relation == "contained":
                    mark = "【片段】"
                elif row is biggest:
                    mark = "（体积最大，建议保留）"
                loc = location_of(row["path"])
                info = f"{row['w']}×{row['h']}　{mmss(row['dur'])}　{sim}{mark}"
                if loc:
                    info += f"　{loc}"
                child = self.tree.insert(
                    node, "end", text=row["name"],
                    values=(human_size(row["size"]), f"{row['size']:,}", info, row["path"]),
                    tags=("file" if n % 2 == 0 else "file_alt",),
                )
                self.group_meta[child] = ("相似视频", index, row["path"])

        if lazy:
            self._lazy_nodes[node] = fill      # 等用户展开这一组时再插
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
            prune_result(self.result, deleted)
            self.render()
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
        """删掉视频指纹缓存。只影响下次扫描的速度，不影响任何判定结果。"""
        path = video_cache_path()
        if not os.path.exists(path):
            messagebox.showinfo(APP_TITLE, "还没有生成指纹缓存。")
            return
        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0
        if not messagebox.askyesno(
                APP_TITLE,
                f"删除视频指纹缓存（{human_size(size)}）？\n\n"
                "缓存只用来避免重复抽帧，删掉不影响任何判定结果，只是下次扫描要重新解码。"):
            return
        try:
            os.remove(path)
        except OSError as exc:
            messagebox.showerror(APP_TITLE, f"清空缓存失败：{exc}")
            return
        self.status_var.set(f"已清空指纹缓存（释放 {human_size(size)}），下次扫描会重新抽帧")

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
                      video_decode_mode=dmode,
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
