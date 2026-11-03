# -*- coding: utf-8 -*-
"""7 小时合集冒烟（手动跑，不进回归）。

渲染一个 25200 秒（7 小时）的合成合集 + 5 个小片段 + 从合集正中间剪出的
30 秒片段，然后按「收录模式 + 1 秒间隔 + auto 路由」真跑一遍 scan_similar_videos，
验证三件事：

  1. DENSE_MAX_FRAMES=30000 下，7 小时 @1 秒 = 25200 帧原样取样，间隔不被放大；
  2. 「大合集 + 一堆小片段」混批走 ffmpeg 顺序解码，不退化去 cv2 逐帧 seek；
  3. 剪出的 30 秒片段能被定位到合集第 12600 秒处（容差 ±1.5 秒）。

跑法：  python tests/_smoke_long_collection.py
耗时：  渲染约 1~2 分钟 + 顺序解码一遍合集，磁盘临时占用约 350MB。
"""
import os
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import duplicate_finder as m  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FFMPEG = m.find_ffmpeg()
assert FFMPEG, "未找到 ffmpeg.exe，无法渲染素材"

DUR = 7 * 3600            # 25200 秒：用户库里最长的合集规模
PLANT_AT = DUR // 2       # 片段放在正中间，验证定位精度
CLIP_LEN = 30

# 素材放工作区内：沙箱不让 ffmpeg 子进程写 %TEMP%。跑完即删（见 finally）。
tmp = tempfile.mkdtemp(prefix=".smoke7h_", dir=ROOT)
coll = os.path.join(tmp, "collection_7h.mp4")
clip = os.path.join(tmp, "clip_30s.mp4")


def run(args):
    t0 = time.time()
    subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y"] + args,
                   check=True)
    return time.time() - t0


def enc(src_or_lavfi, out, extra_in=None):
    """统一编码参数：片段与合集同参数，重编码差异才能压到最小。

    码率按真实量级：7 小时的片子怎么都是几百 MB 起，vf 上限给到 250k 保证
    合集稳过 200MB 路由例外线（160x120 低码率合成片实测只有 179MB，会掉到
    cv2 seek 分支——那条路结果也对，但要 25200 次 seek、分钟级）。
    """
    args = []
    if extra_in:
        args += extra_in
    args += ["-i", src_or_lavfi, "-c:v", "libx264", "-preset", "ultrafast",
             "-pix_fmt", "yuv420p", "-maxrate", "250k", "-bufsize", "500k",
             "-b:v", "200k", out]
    return run(args)


try:
    # 1) 7 小时合集：1 fps 源 = 25200 帧，320x240，码率 200k → 约 600MB，
    #    稳过 LONG_VIDEO_BYTES，让 auto 路由的「大合集例外」分支真的被走到。
    took = enc(f"testsrc2=size=320x240:rate=1:duration={DUR}", coll,
               extra_in=["-f", "lavfi"])
    coll_mb = os.path.getsize(coll) / 2 ** 20
    assert coll_mb >= m.LONG_VIDEO_BYTES / 2 ** 20, \
        f"合集只有 {coll_mb:.0f}MB，够不到 200MB 路由例外线，换个码率"
    print(f"[1] 合集渲染 {took:.0f}s  时长 {m.mmss(DUR)}  {coll_mb:.0f}MB"
          f"  (≥200MB 路由例外线)")

    # 2) 5 个 2 秒小片段：把中位数拉低，模拟「大合集 + 一堆小片段」
    small = []
    for i in range(5):
        p = os.path.join(tmp, f"small{i}.mp4")
        enc(f"testsrc2=size=160x120:rate=1:duration=2", p, extra_in=["-f", "lavfi"])
        small.append(p)
    print(f"[2] 小片段 ×5 就绪（中位数 {os.path.getsize(small[2]) // 1024}KB）")
    # 3) 从合集正中间剪出 30 秒，重新编码（模拟「合集里的版本是另一路转码」）
    took = enc(coll, clip, extra_in=["-ss", str(PLANT_AT), "-t", str(CLIP_LEN)])
    print(f"[3] 片段剪出 {took:.0f}s  第 {m.mmss(PLANT_AT)} 起 {CLIP_LEN} 秒")

    # 4) 收录模式真跑：1 秒间隔 + auto 路由 + 严格时长容差（2%）
    files = ([(coll, os.path.getsize(coll), os.path.basename(coll)),
              (clip, os.path.getsize(clip), os.path.basename(clip))]
             + [(p, os.path.getsize(p), os.path.basename(p)) for p in small])
    cache_path = os.path.join(tmp, "vcache.json")     # 不污染工程目录的缓存
    notes = []
    t0 = time.time()
    groups = m.scan_similar_videos(
        files, threshold=m.DEFAULT_DIST, duration_tol=0.02, min_seconds=0.0,
        contain=True, dense_interval=1.0, decode_mode="auto",
        cache_path=cache_path, status=notes.append)
    print(f"[4] 扫描 {time.time() - t0:.0f}s  提示 {len(notes)} 条")
    for n in notes:
        print("      ·", n)

    # 5) 断言一：必须检出「合集包含」，且定位在正中间
    hit = None
    for g in groups:
        for (ps, pl), h in (g.get("contains") or {}).items():
            if os.path.basename(pl) == "collection_7h.mp4" \
                    and os.path.basename(ps) == "clip_30s.mp4":
                hit = h
    assert hit, f"合集包含没检出：{[sorted((g.get('contains') or {})) for g in groups]}"
    print(f"[5] 定位第 {m.mmss(hit['start'])}（期望 {m.mmss(PLANT_AT)}）"
          f"  匹配帧 {hit['matched'] * 100:.0f}%  覆盖率 {hit['coverage'] * 100:.1f}%")
    assert abs(hit["start"] - PLANT_AT) <= 1.5, f"定位偏差过大: {hit['start']}"
    assert hit["matched"] >= 0.85, f"达标帧占比过低: {hit['matched']}"

    # 6) 断言二：7 小时 @1 秒的网格没被放大（25200 帧原样取样）
    cache = m.load_video_cache(cache_path)
    entry = None
    for k, v in cache.items():
        if k.startswith(coll) and "hash" in v:
            entry = v
    assert entry, "缓存里没有合集的指纹条目"
    print(f"[6] 合集指纹 {len(entry['hash'])} 帧  实际间隔 {entry['interval']} 秒")
    assert entry["interval"] == 1.0, f"间隔被放大了: {entry['interval']}"
    assert len(entry["hash"]) == DUR, f"帧数不对: {len(entry['hash'])}"
    assert not any("自动放大" in n for n in notes), "不该出现「间隔被放大」提示"

    # 7) 断言三：走的是 ffmpeg 顺序解码，不是 cv2 逐帧 seek
    assert any("ffmpeg 顺序解码" in n for n in notes), \
        f"7 小时合集走了逐帧 seek：{[n for n in notes if '抽帧' in n]}"
    print("[7] 管线 = ffmpeg 顺序解码（大合集 + 小片段混批路由正确）")

    print("\n全部通过：7 小时合集在 1 秒网格下不漏检该片段。")
finally:
    shutil.rmtree(tmp, ignore_errors=True)
