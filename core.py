# -*- coding: utf-8 -*-
"""扫描核心（与界面无关）：遍历、内容查重、三同分组、结果修剪。

功能一/功能二的视频能力在 scan_folder 里懒加载 video 模块——
只跑通用查重时不导入 numpy/OpenCV，命令行与测试也更快。
"""
from __future__ import annotations

import hashlib
import os
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed

from cache import (
    CKPT_PHASES, LAST_RESULT_VERSION, _as_file_group, _as_inode_map, _as_meta_group, _as_path_list,
    _as_video_group, _meta_hit, cache_tag, clear_checkpoint,
    content_cache_key, content_cache_path, groups_from_checkpoint,
    groups_to_checkpoint, load_content_cache, load_video_cache, manifest_of,
    save_checkpoint, save_content_cache, save_last_result, save_video_cache,
    video_cache_key, video_cache_path,
)
from common import (
    CHUNK_SIZE, DEFAULT_DIST, DEFAULT_DURATION_TOL, DEFAULT_FRAMES,
    DEFAULT_MIN_SECONDS, FUZZY_MIN_STEM, HEAD_LIMIT, ScanAborted, gate_wait,
    lower_thread_priority,
)

# 同名组「内容也完全相同」这个标注的体积门槛：超过就不全文重读，只如实标注「未校验内容」。
# （只查同名的模式下，一个装满同名同大小大文件的素材库否则要整套重读一遍。）
NAME_HASH_LIMIT = 50 * 1024 * 1024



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
        from video import VIDEO_EXTS, load_cv2, read_video_meta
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
        from video import VIDEO_EXTS, scan_similar_videos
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
