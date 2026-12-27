# -*- coding: utf-8 -*-
"""视频管线：ffmpeg 定位、容器元数据、抽帧 pHash、相似/合集包含比对。

numpy 在本模块顶层导入（OpenCV 的传递依赖）；core 只在真正需要
功能一/功能二时才懒加载本模块，所以纯内容查重与命令行模式不付这笔启动成本。
"""
from __future__ import annotations

import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import defaultdict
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

from cache import (
    CACHE_VERSION, META_VERSION, _cache_hit, _meta_hit, cache_tag,
    load_video_cache, save_video_cache, video_cache_key, video_cache_path,
)
from common import (
    APP_DIR, DEFAULT_DIST, DEFAULT_DURATION_TOL, DEFAULT_FRAMES,
    DEFAULT_MIN_SECONDS, ScanAborted, gate_wait, lower_thread_priority,
)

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

HASH_SIZE = 32               # 算 pHash 前先把帧缩到这个边长（32×32 灰度）
# 密集模式单个视频的指纹上限（超长视频自动放大抽帧间隔）。
# 原为 2000：7 小时合集 = 25200 秒 / 2000 = 12.6 秒 1 帧，30 秒的片段只剩 2 帧，
# 短片段在长合集里必然漏检（用户实测报的就是这个）。
# 抬到 30000 的理由：**放大间隔省不下任何解码时间**——ffmpeg 的 fps 滤镜是先整片
# 顺序解码、再按间隔丢帧，抽 1 帧和抽 12 帧的解码量完全一样；多出来的成本只有
# pHash 计算（25200 帧约 1~2 秒，对比 7 小时的解码时间可忽略）和缓存体积。
# 30000 ≈ 8.3 小时 @1 秒，够覆盖 7 小时合集按 1 秒原样取样。
DENSE_MAX_FRAMES = 30000

# ffmpeg 解码管线（可选）：存在 ffmpeg.exe 时，抽帧改走「顺序解码+按间隔抽帧」。
# 实测（90s 1080p，每 2 秒抽 1 帧）：cv2 逐帧 seek ≈2.9s 且全程占满 CPU；
# ffmpeg 顺序解码 ≈1.0s、真实 CPU 时间只要 0.47s，再以 IDLE 优先级运行——
# 既快几倍，又不跟前台程序抢 CPU，笔记本风扇也不会狂转。
# 注意：ffmpeg 管线与 cv2 seek 管线抽出的帧位置/缩放不同，pHash 不通用，
# 缓存键必须按管线分开（见 ff_pipeline_tag），否则会漏检。

def find_ffmpeg() -> str | None:
    """定位可用的 ffmpeg.exe：先看工具自身目录（含其下的 ffmpeg 文件夹），
    再找 PATH，再看常见安装位置，最后找已安装的 imageio-ffmpeg。"""
    here = APP_DIR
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
