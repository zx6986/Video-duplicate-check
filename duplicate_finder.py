# -*- coding: utf-8 -*-
"""
视频重复对比工具 v0.4.0 —— 入口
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

模块划分（拆分自原单文件，行为不变）：
  common.py  应用常量、扫描闸门、小工具（无第三方依赖）
  cache.py   指纹/哈希缓存、断点续扫存档、上次结果持久化
  video.py   ffmpeg/OpenCV 抽帧、pHash、相似与合集包含比对
  core.py    遍历、内容查重、三同分组（与界面无关）
  ui.py      主题设计系统 + Tkinter 主窗口
本文件只做入口与命令行自检，并把常用符号再导出，保持旧导入方式可用；
video/ui 的符号经 __getattr__ 懒加载，--version/--selftest 不导入 numpy/tkinter。
"""
from __future__ import annotations

import os
import sys

# 直接双击/脚本方式运行时脚本目录本就在 sys.path 首位；被当模块从别处
# 导入时（测试）补一手，保证同目录的 common/cache/video/core/ui 能找到。
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from common import (  # noqa: E402,F401
    APP_DIR, APP_TITLE, APP_VERSION, CHUNK_SIZE, DEFAULT_DIST,
    DEFAULT_DURATION_TOL, DEFAULT_FRAMES, DEFAULT_MIN_SECONDS, FUZZY_MIN_STEM,
    HEAD_LIMIT,
    LAZY_GROUP_LIMIT, UNITS, ScanAborted, ScanGate, csv_safe, gate_wait,
    human_size, lower_thread_priority,
)
from cache import (  # noqa: E402,F401
    CACHE_MAX_HASHES, CACHE_VERSION, CHECKPOINT_VERSION, CONTENT_CACHE_MAX,
    LAST_RESULT_VERSION, META_VERSION,
    _cache_hit, _cache_mtime, _fmt_cache_mtime, _meta_hit, cache_inventory,
    cache_tag, checkpoint_path, clear_checkpoint, content_cache_key,
    content_cache_path, groups_from_checkpoint, groups_to_checkpoint,
    last_result_path, load_checkpoint, load_content_cache, load_last_result,
    load_video_cache, manifest_of, save_checkpoint,
    save_content_cache, save_last_result, save_video_cache, video_cache_key,
    video_cache_path,
)
from core import (  # noqa: E402,F401
    NAME_HASH_LIMIT, ScanResult, fuzzy_name_clusters, last_result_to_scan,
    name_key,
    prune_missing_files, prune_result, read_hash, result_member_paths,
    scan_folder, snapshot_result,
)

# video/ui 的符号懒加载：访问时才导入对应模块（numpy/tkinter 的启动成本
# 只在真正用功能一/功能二或打开界面时付）。
_LAZY = {}
for _name in (
    "VIDEO_EXTS", "HASH_SIZE", "DENSE_MAX_FRAMES", "LONG_VIDEO_BYTES",
    "DECODE_MODES", "_np", "find_ffmpeg", "ff_extract_hashes", "load_cv2",
    "popcount", "mmss", "probe_video", "probe_video_dense", "read_video_meta",
    "hash_distances", "_u64_array", "_u64_distances", "_resample_to_grid",
    "find_containment", "scan_similar_videos", "route_pipeline",
    "interval_enlargement_note", "_via_ffmpeg",
):
    _LAZY[_name] = "video"
for _name in (
    "App", "COL_IDX", "messagebox", "middle_ellipsis", "save_ui_prefs",
    "load_ui_prefs", "open_file", "reveal_in_explorer", "recycle_delete",
):
    _LAZY[_name] = "ui"
del _name


def __getattr__(name):
    mod_name = _LAZY.get(name)
    if mod_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    return getattr(importlib.import_module(mod_name), name)


# --------------------------------------------------------------------------
# 命令行自检（不打开界面）：python duplicate_finder.py --selftest <文件夹>
# --------------------------------------------------------------------------
def selftest(folder: str) -> int:
    from video import mmss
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
    from ui import App

    App().run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
