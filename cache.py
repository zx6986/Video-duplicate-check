# -*- coding: utf-8 -*-
"""持久化层：视频指纹/元数据缓存、内容哈希缓存、断点续扫存档、上次扫描结果。

只管「落盘与装载」，不做扫描判定；分组对象在这里只按形状搬运（duck typing），
所以不依赖 core.ScanResult。状态文件统一落在 APP_DIR（工具目录）。
"""
from __future__ import annotations

import hashlib
import json
import os
import time

from common import APP_DIR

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


def video_cache_path() -> str:
    return os.path.join(APP_DIR, "similar_video_cache.json")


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
    return os.path.join(APP_DIR, "content_hash_cache.json")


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
    return os.path.join(APP_DIR, CHECKPOINT_FILE)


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
    return os.path.join(APP_DIR, LAST_RESULT_FILE)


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
