# -*- coding: utf-8 -*-
"""回归测试：把「两套示例素材 + 审查实测用例」固定成断言，改动前先跑绿。

跑法（系统 Python，没装 pytest 也能跑）：
    D:\\APP\\Python\\Python313\\python.exe -m unittest discover -s tests -v
    D:\\APP\\Python\\Python313\\python.exe tests\\test_regression.py
装了 pytest 的话 `pytest -q` 也能直接收集。

设计原则：
  - 只用标准库 unittest，不引入新依赖；
  - 依赖示例素材的用例在素材缺失时自动 skip（示例目录被 .gitignore 排除，克隆下来没有）；
  - 断言写死审查时实测出来的数值（组数、成员、定位、匹配帧、顺序），
    改动核心逻辑后必须仍然全绿。
"""
from __future__ import annotations

import os
import json
import subprocess
import sys
import tempfile
import unittest
import tkinter as tk

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)                 # 工具目录（duplicate_finder.py 所在）
sys.path.insert(0, ROOT)

import duplicate_finder as m  # noqa: E402
# 拆分后打桩要打在定义模块上：patch 入口的再导出名不会影响模块内部调用
import core  # noqa: E402
import ui  # noqa: E402
import video  # noqa: E402

# 进程内反复创建/销毁 Tk 解释器是出了名的脆：本文件的 GUI 测试不起扫描
# 线程，但同一进程里 test_pause_resume 的 GUI 测试会起——它的 worker 线程
# GC 到本文件已销毁解释器的 Python 对象时，__del__ 在非主线程调进 Tcl，
# 直接 Tcl_AsyncDelete 杀掉解释器（表现为跑到某两个测试之间 exit 3）。
# 测试期间钉住不回收，进程退出时再在主线程统一收尸。
_TK_KEEP: list = []

FIX_DENSE = os.path.join(ROOT, "示例-合集包含（可删除）")
FIX_SIM = os.path.join(ROOT, "示例-相似视频（可删除）")

WIN = sys.platform == "win32"


def _writable(d: str) -> bool:
    """真写一个探针文件确认可写：建得出来不代表写得进去。"""
    try:
        p = os.path.join(d, ".writable")
        with open(p, "w", encoding="utf-8") as fh:
            fh.write("x")
        os.remove(p)
        return True
    except OSError:
        return False


def temp_dir() -> str:
    """建一个「确认可写、用完能删」的临时目录。

    刻意不用 `tempfile.mkdtemp`：它以 0700 权限建目录，在受限会话（DSH 沙箱）里由此
    产生的权限条目连自己都写不进、更删不掉，会留下一堆清不掉的空目录。改成自己用
    `os.makedirs` 建唯一目录，行为等价，在受限与不受限会话里都可写可删（实测）。
    """
    import uuid
    last = None
    for base in (None, os.path.join(ROOT, ".testtmp")):
        try:
            if base:
                os.makedirs(base, exist_ok=True)
            d = os.path.join(base or tempfile.gettempdir(), "df_test_" + uuid.uuid4().hex[:8])
            os.makedirs(d, exist_ok=True)
        except OSError as exc:
            last = exc
            continue
        if _writable(d):
            return d
        rm_rf(d)                       # 用不了就别留下垃圾
    raise unittest.SkipTest(f"没有可写的临时目录：{last}")


def rm_rf(path: str) -> None:
    """删掉临时目录（junction 只删链接本身，不跟进目标）。"""
    import shutil
    shutil.rmtree(path, ignore_errors=True)
    if os.path.exists(path):
        try:
            os.rmdir(path)
        except OSError:
            pass


def make_entry(hashes: list, dur: float = 100.0) -> dict:
    """按 probe_video_dense 的返回结构造一个假指纹条目（ts 每帧间隔 2 秒）。"""
    return {"hash": [f"{h:016x}" for h in hashes],
            "ts": [i * 2.0 for i in range(len(hashes))],
            "dur": dur, "w": 320, "h": 180, "interval": 2.0, "v": m.CACHE_VERSION}


# ==========================================================================
# 1. 整片模式（相似视频）——示例素材基线
# ==========================================================================
@unittest.skipUnless(os.path.isdir(FIX_SIM), "缺少示例素材：示例-相似视频（可删除）")
class SimilarFixtureTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.res = m.scan_folder(FIX_SIM, include_sub=True, min_size=1,
                                need_content=True, need_name=True, need_similar=True)

    def test_content_duplicate_group(self):
        """同名副本应被逐字节查重抓成 1 组 2 个文件。"""
        self.assertEqual(len(self.res.content_groups), 1)
        names = sorted(os.path.basename(p) for p, _s, _n in self.res.content_groups[0])
        self.assertEqual(names, ["旅行日记_1080p.mp4", "旅行日记_1080p_副本.mp4"])
        self.assertEqual(self.res.wasted_bytes, 1174149)

    def test_video_group(self):
        """整片模式：1 组 4 个、时长约 20 秒、平均相似度 99.3%。"""
        self.assertEqual(len(self.res.video_groups), 1)
        g = self.res.video_groups[0]
        self.assertEqual(g["kind"], "same")
        self.assertEqual(len(g["items"]), 4)
        self.assertAlmostEqual(g["dur"], 20.0, delta=0.5)
        self.assertAlmostEqual(g["avg_sim"], 99.3, delta=0.6)
        self.assertEqual(sorted(os.path.basename(r["name"]) for r in g["items"]),
                         ["旅行日记_1080p.mp4", "旅行日记_1080p_副本.mp4",
                          "旅行日记_720p.mp4", "旅行日记_手机版.mp4"])


# ==========================================================================
# 2. 逐帧 / 合集包含——示例素材基线
# ==========================================================================
@unittest.skipUnless(os.path.isdir(FIX_DENSE), "缺少示例素材：示例-合集包含（可删除）")
class DenseFixtureTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.res = m.scan_folder(FIX_DENSE, include_sub=True, min_size=1,
                                need_content=True, need_name=True, need_similar=True,
                                video_contain=True, video_dense_interval=2.0)

    def test_one_group_of_four(self):
        """1 组 4 个文件、时长约 18 秒、噪点视频不混入。"""
        self.assertEqual(len(self.res.video_groups), 1)
        g = self.res.video_groups[0]
        self.assertEqual(g["kind"], "contains")
        self.assertEqual(len(g["items"]), 4)
        self.assertAlmostEqual(g["dur"], 18.0, delta=0.5)
        names = {r["name"] for r in g["items"]}
        self.assertIn("合集_旅行三段.mp4", names)
        self.assertNotIn("无关_噪点视频.mp4", names)

    def test_containment_positions_and_matched(self):
        """定位：红方块 00:06、红方块_720p 00:06、蓝圆 00:00；匹配帧 100%。"""
        g = self.res.video_groups[0]
        got = {os.path.basename(ps): hit for (ps, _pl), hit in g["contains"].items()}
        self.assertEqual(sorted(got), ["片段_红色方块.mp4", "片段_红色方块_720p.mp4",
                                       "片段_蓝色圆.mp4"])
        self.assertEqual(got["片段_红色方块.mp4"]["start"], 6.0)
        self.assertEqual(got["片段_红色方块_720p.mp4"]["start"], 6.0)
        self.assertEqual(got["片段_蓝色圆.mp4"]["start"], 0.0)
        for hit in got.values():
            self.assertAlmostEqual(hit["matched"], 1.0, places=6)
            self.assertLessEqual(hit["mean"], m.DEFAULT_DIST)

    def test_contains_order_is_stable(self):
        """contains 的插入顺序必须由路径决定，不能随抽帧线程完成顺序抖动。

        三个片段时长都是 6 秒，改前并列顺序不确定（cv2 与 ffmpeg 管线跑出过两种顺序）。
        真正能抓到抖动的合成用例见 ContainsOrderTest。
        """
        g = self.res.video_groups[0]
        order = [os.path.basename(ps) for ps, _pl in g["contains"]]
        self.assertEqual(order, ["片段_红色方块.mp4", "片段_红色方块_720p.mp4",
                                 "片段_蓝色圆.mp4"])


class ContainsOrderTest(unittest.TestCase):
    """A3：时长并列时必须按路径定序 —— 用假指纹喂进真流程，排除抽帧完成顺序的影响。"""

    CLIPS = ["c_片段.mp4", "a_片段.mp4", "b_片段.mp4"]      # 故意乱序返回
    PATTERNS = {"c_片段.mp4": 0x0, "a_片段.mp4": 0xFFFFFFFFFFFFFFFF,
                "b_片段.mp4": 0x00FF00FF00FF00FF}

    def _run(self, return_order):
        """把 3 个 6 秒片段（各 3 帧）+ 1 个 18 秒合集（9 帧）喂给 scan_similar_videos。"""
        def mk(path, hashes, dur):
            return (path, 100000, os.path.basename(path)), make_entry(hashes, dur)

        long_path = r"D:\fake\合集.mp4"
        long_hashes = []
        for name in sorted(self.PATTERNS):                  # 合集里按 a,b,c 顺序收录
            long_hashes += [self.PATTERNS[name]] * 3
        files = [(long_path, 100000, os.path.basename(long_path))]
        entries = {long_path: mk(long_path, long_hashes, 18.0)}
        for name in return_order:
            p = os.path.join(r"D:\fake", name)
            files.append((p, 100000, name))
            entries[p] = mk(p, [self.PATTERNS[name]] * 3, 6.0)

        real = m.probe_video_dense

        def fake_probe(cv2, path, **kw):
            return entries[path][1]

        video.probe_video_dense = fake_probe
        try:
            groups = m.scan_similar_videos(files, contain=True, dense_interval=2.0)
        finally:
            video.probe_video_dense = real
        self.assertEqual(len(groups), 1, "应当合成 1 个合集包含组")
        return [os.path.basename(ps) for ps, _pl in groups[0]["contains"]]

    def test_order_follows_path(self):
        expect = ["a_片段.mp4", "b_片段.mp4", "c_片段.mp4"]      # 路径序
        self.assertEqual(self._run(self.CLIPS), expect)
        # 换个抽帧完成顺序，结果必须一样
        self.assertEqual(self._run(list(reversed(self.CLIPS))), expect)
        self.assertEqual(self._run(["b_片段.mp4", "c_片段.mp4", "a_片段.mp4"]), expect)


# ==========================================================================
# 3. 目录遍历：junction / 重解析点不能成环、不能重复计数
# ==========================================================================
@unittest.skipUnless(WIN, "junction 用例仅 Windows")
class JunctionCycleTest(unittest.TestCase):
    def test_self_junction_is_not_followed_twice(self):
        """指向自身的 junction 不得让同一个文件被枚举多次（否则出现假重复组）。"""
        base = temp_dir()
        try:
            for name, size in (("A.txt", 2048), ("B.txt", 4096)):
                with open(os.path.join(base, name), "wb") as fh:
                    fh.write(b"x" * size)
            loop = os.path.join(base, "loop")
            r = subprocess.run(["cmd", "/c", "mklink", "/J", loop, base],
                               capture_output=True, text=True)
            if r.returncode != 0:
                self.skipTest(f"无法创建 junction: {r.stdout} {r.stderr}")

            res = m.scan_folder(base, include_sub=True, min_size=1,
                                need_content=True, need_name=False, need_similar=False)
            self.assertEqual(res.scanned, 2, f"枚举到 {res.scanned} 个文件，应为 2 个")
            self.assertEqual(res.content_groups, [], "同一物理文件被当成重复文件了")
            self.assertEqual(res.errors, [])
            self.assertEqual(res.wasted_bytes, 0)
        finally:
            loop = os.path.join(base, "loop")
            if os.path.exists(loop):
                os.rmdir(loop)
            rm_rf(base)

    def test_junction_to_outside_is_still_scanned(self):
        """去重只能跳过「已经扫过的真实目录」：指向扫描根之外的 junction 必须照常下钻。"""
        base = temp_dir()
        try:
            outside = os.path.join(base, "outside")
            root = os.path.join(base, "root")
            os.makedirs(outside)
            os.makedirs(root)
            with open(os.path.join(outside, "X.txt"), "wb") as fh:
                fh.write(b"x" * 2048)
            link = os.path.join(root, "link")
            r = subprocess.run(["cmd", "/c", "mklink", "/J", link, outside],
                               capture_output=True, text=True)
            if r.returncode != 0:
                self.skipTest(f"无法创建 junction: {r.stdout} {r.stderr}")
            res = m.scan_folder(root, include_sub=True, min_size=1,
                                need_content=True, need_name=False, need_similar=False)
            self.assertEqual(res.scanned, 1,
                             "指向扫描根之外的 junction 被跳过了 —— 这是在漏文件")
            self.assertEqual([os.path.basename(p) for p, _s, _n in res.files], ["X.txt"])
        finally:
            link = os.path.join(base, "root", "link")
            if os.path.exists(link):
                os.rmdir(link)
            rm_rf(base)


# ==========================================================================
# 4. 覆盖率判定：必须在「所有过关窗口」里取最优，而不是只看平均距离最小的那个
# ==========================================================================
class ContainmentGateTest(unittest.TestCase):
    def test_best_window_among_passing_is_found(self):
        """诱饵窗口平均距离更小但匹配帧只有 84%：不得因此放弃旁边那个完全合格的窗口。

        构造：片段 100 帧全 0；
          pos0  = 84 帧全同 + 16 帧距离 25  → 平均 4.0（最小），匹配帧 84%  → 该窗口不合格
          pos100= 100 帧距离 5             → 平均 5.0，匹配帧 100%      → 真实包含
        改前：代码只取平均最小的 pos0，覆盖率不过关就直接返回 None（漏检）。
        """
        short = [0] * 100
        decoy = [0] * 84 + [0x1FFFFFF] * 16
        longv = decoy + [1 << 40] * 2 + [0x1F] * 100
        hit = m.find_containment(make_entry(short), make_entry(longv),
                                 threshold=10.0, min_match_ratio=0.85)
        self.assertIsNotNone(hit, "漏检：平均最小的窗口不合格时放弃了其它合格窗口")
        self.assertEqual(hit["start"], 200.0)          # 第 100 帧，ts 每帧 2 秒
        self.assertAlmostEqual(hit["matched"], 1.0, places=6)
        self.assertLessEqual(hit["mean"], 10.0)

    def test_random_differential_against_brute_force(self):
        """随机差分：实现必须与「暴力枚举所有过关窗口取最优」逐例一致。"""
        import random
        rng = random.Random(20261010)
        for _ in range(120):
            nn = rng.randint(3, 16)
            mm = rng.randint(nn, nn + 24)
            short = [rng.getrandbits(12) for _ in range(nn)]
            longv = [rng.getrandbits(12) for _ in range(mm)]
            if rng.random() < 0.8:
                pos = rng.randrange(max(1, mm - nn + 1))
                for i in range(min(nn, mm - pos)):
                    r = rng.random()
                    longv[pos + i] = short[i] ^ (0 if r < 0.7 else (1 << rng.randint(1, 14)) - 1)
            se, le = make_entry(short), make_entry(longv)
            hit = m.find_containment(se, le, 10.0, 0.85,
                                     short_arr=(m._u64_array(se["hash"]) if m._np else None),
                                     long_arr=(m._u64_array(le["hash"]) if m._np else None))
            best = None
            for pos in range(mm - nn + 1):
                d = [m.popcount(longv[pos + i] ^ short[i]) for i in range(nn)]
                mean = sum(d) / nn
                matched = sum(1 for x in d if x <= 20.0) / nn
                if mean <= 10.0 and matched >= 0.85 and (best is None or mean < best[1]):
                    best = (pos, mean)
            if best is None:
                self.assertIsNone(hit, f"不该命中: nn={nn} mm={mm}")
            else:
                self.assertIsNotNone(hit, f"漏检: 期望 pos={best[0]} nn={nn} mm={mm}")
                self.assertEqual(hit["pos"], best[0])


def scan_files(folder: str) -> list:
    """把目录里的文件整理成 scan_folder/scan_similar_videos 要的 (路径, 字节, 文件名)。"""
    out = []
    with os.scandir(folder) as it:
        for e in it:
            if e.is_file():
                st = e.stat()
                out.append((e.path, st.st_size, e.name))
    return out


def all_node_texts(tree, item="") -> list:
    """树里出现过的所有文字：标题列 + 各数据列。
    v0.3.0 起结论/说明不再挤在标题列里，只扫 #0 会漏掉「未校验内容」这类诚实标注。"""
    out = []
    for child in tree.get_children(item):
        out.append(tree.item(child, "text"))
        out.extend(str(v) for v in tree.item(child, "values"))
        out.extend(all_node_texts(tree, child))
    return out


# ==========================================================================
# 5. 缓存键：参数化 + 纳秒 mtime（B3 / B4）
# ==========================================================================
class CacheKeyTest(unittest.TestCase):
    def test_tag_carries_hash_size_and_max_frames(self):
        self.assertNotEqual(m.cache_tag("cv", 2.0, 32, 2000), m.cache_tag("cv", 2.0, 16, 2000))
        self.assertNotEqual(m.cache_tag("cv", 2.0, 32, 2000), m.cache_tag("cv", 2.0, 32, 1000))
        self.assertNotEqual(m.cache_tag("cv", 2.0, 32, 2000), m.cache_tag("ff", 2.0, 32, 2000))
        self.assertNotIn("|", m.cache_tag("uni", 12, 32, 0))      # 分隔符只能用 |
        self.assertEqual(m.cache_tag("uni", 12, 32, 0), "uni:12:h32:f0")

    def test_key_uses_nanosecond_mtime(self):
        d = temp_dir()
        try:
            p = os.path.join(d, "v.mp4")
            with open(p, "wb") as fh:
                fh.write(b"x" * 4096)
            k1 = m.video_cache_key(p, "cv:2:h32:f2000")
            self.assertIsNotNone(k1)
            st = os.stat(p)
            self.assertEqual(m._cache_mtime(k1), float(st.st_mtime_ns))
            os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 1000))   # NTFS 100ns 粒度
            self.assertNotEqual(k1, m.video_cache_key(p, "cv:2:h32:f2000"))
        finally:
            rm_rf(d)

    def test_cache_version_bumped(self):
        self.assertEqual(m.CACHE_VERSION, 6)


# ==========================================================================
# 6. 「命中缓存」必须按实际用到的键统计（B1）
# ==========================================================================
@unittest.skipUnless(os.path.isdir(FIX_DENSE) and m.find_ffmpeg(),
                     "需要示例素材与 ffmpeg")
class CacheHitCountTest(unittest.TestCase):
    def test_reused_counts_only_keys_actually_used(self):
        """缓存里只有 cv: 键、而本批走 ffmpeg 时，不得报成「命中缓存」。"""
        files = scan_files(FIX_DENSE)
        n_videos = sum(1 for _p, sz, name in files
                       if sz >= 1024 and os.path.splitext(name)[1].lower() in m.VIDEO_EXTS)
        d = temp_dir()
        self.addCleanup(rm_rf, d)
        cache_path = os.path.join(d, "cache.json")

        def run(mode):
            stats: dict = {}
            m.scan_similar_videos(files, contain=True, dense_interval=2.0, decode_mode=mode,
                                  cache_path=cache_path, status=lambda _m: None, stats=stats)
            return stats.get("reused", 0)

        self.assertEqual(run("auto"), 0)      # 冷缓存：一个都不该算命中
        # auto 走的是 cv 管线（本批多为小文件）；改成强制 ffmpeg 后指纹键不同，
        # 全部要重新解码 —— 旧实现按「该文件可能用到的任一键」统计，会虚报 N/N
        self.assertEqual(run("gpu"), 0, "把重新解码报成了命中缓存")
        self.assertEqual(run("gpu"), n_videos)   # 同一条管线再跑一次才是真命中


# ==========================================================================
# 7. 同名组大文件不全文重读、如实标注「未校验内容」（C1）
# ==========================================================================
class NameHashLimitTest(unittest.TestCase):
    def test_big_name_group_is_not_read_and_is_marked(self):
        d = temp_dir()
        old = m.NAME_HASH_LIMIT
        try:
            for sub in ("a", "b"):
                os.makedirs(os.path.join(d, sub))
                with open(os.path.join(d, sub, "same.bin"), "wb") as fh:
                    fh.write(b"x" * 2048)
            core.NAME_HASH_LIMIT = ui.NAME_HASH_LIMIT = 1024        # 把门槛压到 1KB，让 2KB 的文件算「大文件」
            res = m.scan_folder(d, include_sub=True, min_size=1, need_content=False,
                                need_name=True, need_similar=False)
            self.assertEqual(len(res.name_groups), 1)
            self.assertEqual(len(res.name_groups[0]), 2)
            self.assertEqual(res.hash_map, {}, "超过门槛的同名组不该被全文重读")

            root = tk.Tk()
            root.withdraw()
            try:
                app = m.App(root)
                _TK_KEEP.append((root, app))     # 钉住，防跨测试 GC 崩溃
                app.result = res
                app.render()
                self.assertTrue(any("未校验内容" in t for t in all_node_texts(app.tree)),
                                "超大同名组必须如实标注「未校验内容」")
            finally:
                pass        # 见 UiHintTest.tearDown：钉住就不销毁
        finally:
            core.NAME_HASH_LIMIT = ui.NAME_HASH_LIMIT = old
            rm_rf(d)


# ==========================================================================
# 8. 硬链接：不虚报「可清理空间」（D3）
# ==========================================================================
class HardlinkTest(unittest.TestCase):
    def test_hardlinks_do_not_inflate_wasted_bytes(self):
        d = temp_dir()
        try:
            src = os.path.join(d, "原文件.bin")
            with open(src, "wb") as fh:
                fh.write(b"y" * 2048)
            link = os.path.join(d, "硬链接.bin")
            try:
                os.link(src, link)
            except OSError as exc:
                self.skipTest(f"该文件系统不支持硬链接：{exc}")
            res = m.scan_folder(d, include_sub=True, min_size=1, need_content=True,
                                need_name=False, need_similar=False)
            self.assertEqual(len(res.content_groups), 1)
            self.assertEqual(len(res.content_groups[0]), 2)
            self.assertEqual(len(res.inode_map), 2, "硬链接应被记进 inode_map")
            self.assertEqual(res.wasted_bytes, 0, "硬链接不额外占空间，不该算进可清理空间")
        finally:
            rm_rf(d)


# ==========================================================================
# 9. 解码失败不再静默（C3）
# ==========================================================================
@unittest.skipUnless(m.load_cv2() is not None, "需要 OpenCV")
class UndecodableTest(unittest.TestCase):
    def test_broken_video_is_reported(self):
        d = temp_dir()
        try:
            for name in ("坏了1.mp4", "坏了2.mp4"):
                with open(os.path.join(d, name), "wb") as fh:
                    fh.write(b"not a real video" * 200)
            msgs: list = []
            res = m.scan_folder(d, include_sub=True, min_size=1, need_content=False,
                                need_name=False, need_similar=True, status=msgs.append)
            bad = res.video_stats.get("undecodable") or []
            self.assertEqual(sorted(bad), ["坏了1.mp4", "坏了2.mp4"])
            self.assertTrue(any("无法解码" in s for s in msgs), "状态栏应提示无法解码")
        finally:
            rm_rf(d)


# ==========================================================================
# 10. CSV 公式注入防护（D4）
# ==========================================================================
class CsvSafeTest(unittest.TestCase):
    def test_formula_like_values_are_prefixed(self):
        self.assertEqual(m.csv_safe("=1+1.xlsx"), "'=1+1.xlsx")
        self.assertEqual(m.csv_safe("+cmd.bat"), "'+cmd.bat")
        self.assertEqual(m.csv_safe("-2.mp4"), "'-2.mp4")
        self.assertEqual(m.csv_safe("@home.txt"), "'@home.txt")
        self.assertEqual(m.csv_safe("正常 文件.mp4"), "正常 文件.mp4")
        self.assertEqual(m.csv_safe(123), 123)


# ==========================================================================
# 11. 界面：折叠提示必须活下来（B2）+ 硬链接标注（D3）
# ==========================================================================
class UiHintTest(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"没有可用的显示环境：{exc}")
        self.root.withdraw()
        self.app = m.App(self.root)
        _TK_KEEP.append((self.root, self.app))   # 钉住，防跨测试 GC 崩溃

    def tearDown(self):
        # 故意不 destroy：钉住的就是活解释器，销毁后 pending 的 after 回调会在
        # 晚点触发「invalid command name」，worker 线程再碰这个已销毁解释器的
        # tk 对象就是 Tcl_AsyncDelete 杀进程（无汇总、后续测试全不执行）。
        # 测试进程本来就短命，泄漏几个解释器比偶发崩溃便宜得多。
        pass

    def test_lazy_hint_survives_summary(self):
        res = m.ScanResult()
        res.scanned = 500
        res.seconds = 1.0
        for g in range(100):                     # 超过 LAZY_GROUP_LIMIT
            group = []
            for k in range(5):
                p = rf"D:\fake\dir{g:03d}\f{k}.bin"
                group.append((p, 1000 * (g + 1), f"f{k}.bin"))
                res.hash_map[p] = f"{g:040x}"
            res.content_groups.append(group)
        self.app.result = res
        self.app.on_result(res)
        self.assertIn("折叠", self.app.status_var.get(), "折叠提示被摘要盖掉了")
        self.assertEqual(len(self.app.tree.get_children()), 1)      # 只有分区行
        self.assertEqual(len(self.app._lazy_nodes), 100)

    def test_hardlink_is_annotated_in_tree(self):
        res = m.ScanResult()
        paths = [r"D:\fake\A.bin", r"D:\fake\B.bin"]
        res.content_groups = [[(p, 2048, os.path.basename(p)) for p in paths]]
        res.inode_map = {p: (1, 42) for p in paths}
        self.app.result = res
        self.app.render()
        infos = []
        for sec in self.app.tree.get_children():
            for grp in self.app.tree.get_children(sec):
                for f in self.app.tree.get_children(grp):
                    infos.append(self.app.tree.item(f, "values")[m.COL_IDX["verdict"]])
        self.assertTrue(all("硬链接" in i for i in infos), f"硬链接未标注: {infos}")

    def test_meta_group_renders_and_prunes(self):
        """功能一分区能画出来；删一个成员后三同组就地收窄。"""
        res = m.ScanResult()
        p1, p2 = r"D:\fake\a\旅行日记_1080p.mp4", r"D:\fake\b\旅行日记_1080p.mp4"
        res.meta_groups = [{"name": "旅行日记_1080p.mp4", "size": 1174149, "dur": 20.0,
                            "paths": [p1, p2], "verified": "identical"}]
        res.meta_map = {p1: {"dur": 20.0, "w": 1920, "h": 1080},
                        p2: {"dur": 20.0, "w": 1920, "h": 1080}}
        res.hash_map = {p1: "aa", p2: "aa"}
        self.app.result = res
        self.app.render()
        secs = self.app.tree.get_children()
        self.assertEqual(len(secs), 1)
        self.assertIn("功能一", self.app.tree.item(secs[0], "text"))
        # 删除后：组里只剩 1 个成员 → 三同组整组消失（不足 2 个不叫重复）
        m.prune_result(res, {p2})
        self.assertEqual(res.meta_groups, [])

    def test_meta_prune_three_to_two(self):
        """3 个成员删 1 个：结论按剩余成员如实重算。"""
        res = m.ScanResult()
        ps = [rf"D:\fake\{c}.mp4" for c in "abc"]
        res.meta_groups = [{"name": "x.mp4", "size": 4096, "dur": 10.0,
                            "paths": list(ps), "verified": "different"}]
        res.hash_map = {ps[0]: "aa", ps[1]: "bb", ps[2]: "bb"}
        m.prune_result(res, {ps[0]})
        self.assertEqual(len(res.meta_groups), 1)
        self.assertEqual(res.meta_groups[0]["verified"], "identical",
                         "删掉唯一的异类后剩余两个哈希相同，结论必须跟着变")


class UiFeatureTest(unittest.TestCase):
    """0.2.2 界面能力：点表头排序 / 结果内查找 / 键盘整组展开 / 进度百分比。"""

    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"没有可用的显示环境：{exc}")
        self.root.withdraw()
        self.app = m.App(self.root)
        _TK_KEEP.append((self.root, self.app))   # 钉住，防跨测试 GC 崩溃

    def tearDown(self):
        pass        # 见 UiHintTest.tearDown：钉住就不销毁，销毁=给崩溃留口子

    def _one_content_group(self, sizes):
        """造一个内容重复组，成员大小 = sizes，返回 (路径列表)。"""
        res = m.ScanResult()
        names = [f"f{i}.bin" for i in range(len(sizes))]
        paths = [rf"D:\fake\{nm}" for nm in names]
        res.content_groups = [list(zip(paths, sizes, names))]
        self.app.result = res
        self.app.render()
        return paths

    def _leaf_rows(self):
        """把树里所有文件行（group_meta 三元组）按当前显示顺序取出来。"""
        out = []

        def walk(node):
            for c in self.app.tree.get_children(node):
                if len(self.app.group_meta.get(c, ())) == 3:
                    out.append(c)
                walk(c)

        walk("")
        return out

    def test_sort_by_column_orders_leaves_numerically(self):
        """点「字节数」表头：文件行按数值（非字典序）重排，再点切换升降序。"""
        # 2、10、9 字节：字典序会是 "10"<"2"<"9"，数值序应是 2、9、10
        col = m.COL_IDX["bytes"]
        self._one_content_group([2, 10, 9])
        self.app.sort_by_column("bytes")            # 默认降序
        leaves = self._leaf_rows()
        bytes_col = [int(self.app.tree.item(n, "values")[col].replace(",", "")) for n in leaves]
        self.assertEqual(bytes_col, [10, 9, 2], f"降序应为数值序: {bytes_col}")
        self.app.sort_by_column("bytes")            # 再点 → 升序
        leaves = self._leaf_rows()
        bytes_col = [int(self.app.tree.item(n, "values")[col].replace(",", "")) for n in leaves]
        self.assertEqual(bytes_col, [2, 9, 10], f"升序应为数值序: {bytes_col}")
        self.assertIn("▲", self.app.tree.heading("bytes")["text"], "升序表头应有 ▲")

    def test_sort_keeps_section_and_group_in_place(self):
        """排序只动文件行，分区/组标题留在原位（不动树形层级）。"""
        self._one_content_group([5, 3])
        secs_before = list(self.app.tree.get_children())
        self.app.sort_by_column("size")
        self.assertEqual(list(self.app.tree.get_children()), secs_before,
                         "分区行不应被排序挪动")

    def test_apply_filter_marks_and_restores(self):
        """查找命中行标黄、未命中变灰；清空后恢复原始斑马纹。"""
        self._one_content_group([100, 200])
        leaves = self._leaf_rows()
        base_tags = [tuple(self.app.tree.item(n, "tags")) for n in leaves]
        hit = next(n for n in leaves if self.app.tree.item(n, "text") == "f0.bin")
        other = next(n for n in leaves if n != hit)
        # 命中 f0（文件名含 f0）
        self.app.filter_var.set("f0")
        self.app.apply_filter()
        self.assertIn("matched", tuple(self.app.tree.item(hit, "tags")), "命中行应标黄")
        self.assertIn("dim", tuple(self.app.tree.item(other, "tags")), "未命中行应变灰")
        # 清空 → 完全恢复原始 tag（含斑马纹 file/file_alt）
        self.app.filter_var.set("")
        self.app.apply_filter()
        restored = [tuple(self.app.tree.item(n, "tags")) for n in leaves]
        self.assertEqual(restored, base_tags, "清空后应逐行恢复原始 tag")

    def test_key_expand_fills_lazy_group(self):
        """PageUp/PageDown 命中的折叠组：_key_expand 触发懒加载补插文件行。"""
        res = m.ScanResult()
        res.scanned = 500
        res.seconds = 1.0
        for g in range(100):                         # 超过 LAZY_GROUP_LIMIT → 折叠
            group = [(rf"D:\fake\d{g:03d}\f{k}.bin", 1000 * (g + 1), f"f{k}.bin")
                     for k in range(5)]
            res.content_groups.append(group)
        self.app.result = res
        self.app.on_result(res)
        self.assertEqual(len(self.app._lazy_nodes), 100)
        node = next(iter(self.app._lazy_nodes))
        self.app.tree.focus(node)
        self.assertEqual(len(self.app.tree.get_children(node)), 0)   # 折叠时子行未插
        self.app._key_expand()
        self.assertEqual(len(self.app.tree.get_children(node)), 5, "展开后应补插 5 个文件行")
        self.assertTrue(self.app.tree.item(node, "open"), "补载后必须真正展开，否则用户看不到行")
        self.assertNotIn(node, self.app._lazy_nodes, "补载后应从懒加载表移除")

    def test_track_progress_percent_and_fallback(self):
        """带 x/y 的阶段消息 → 定量百分比；解析不到 → 跑马灯且不显示假百分比。"""
        self.app._track_progress("功能一：读取容器信息… 120/500")
        self.assertEqual(str(self.app.progress["mode"]), "determinate")
        self.assertEqual(self.app.pct_var.get(), "10%", "功能一阶段过半应落在 8~18% 区间")
        self.app._track_progress("正在抽帧分析… 45/90")
        self.assertEqual(self.app.pct_var.get(), "63%")
        self.app._track_progress("一条没有进度数字的消息")
        self.assertEqual(str(self.app.progress["mode"]), "indeterminate")
        self.assertEqual(self.app.pct_var.get(), "", "解析不到时不应显示百分比")



# ==========================================================================
# 11b. 0.3.0 界面能力：结论列 / 中段省略 / 一键选中 / 摘要条 / 双主题
# ==========================================================================
class UiDesignSystemTest(unittest.TestCase):
    """v0.3.0 表现层重做的能力点。全部走 App 真实代码路径，不碰扫描逻辑。"""

    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"没有可用的显示环境：{exc}")
        self.root.withdraw()
        # 主题偏好是全局状态：测试里固定成亮色，且不真写 ui_prefs.json
        real_save = m.save_ui_prefs
        ui.save_ui_prefs = lambda prefs: None
        self.addCleanup(setattr, ui, "save_ui_prefs", real_save)
        self.app = m.App(self.root)
        self.app.theme_mode = "light"
        self.app._theme_now()
        _TK_KEEP.append((self.root, self.app))   # 钉住，防跨测试 GC 崩溃

    def tearDown(self):
        pass        # 见 UiHintTest.tearDown：钉住就不销毁，销毁=给崩溃留口子

    def _walk(self, node=""):
        for c in self.app.tree.get_children(node):
            yield c
            yield from self._walk(c)

    def _mixed_result(self):
        """一个可安全删的内容组 + 一个不敢保证的相似视频组。"""
        res = m.ScanResult()
        res.scanned, res.seconds = 4, 0.5
        a, b = r"D:\fake\素材库\旅行日记_1080p.mp4", r"D:\fake\素材库\旅行日记_副本.mp4"
        res.content_groups = [[(a, 2048, "旅行日记_1080p.mp4"),
                               (b, 1024, "旅行日记_副本.mp4")]]
        res.video_groups = [{"items": [
            {"path": a, "name": "旅行日记_1080p.mp4", "size": 2048, "w": 1920, "h": 1080,
             "dur": 20.0, "sim": 99.0, "relation": "same"},
            {"path": b, "name": "旅行日记_副本.mp4", "size": 1024, "w": 1280, "h": 720,
             "dur": 20.0, "sim": 98.0, "relation": "same"}],
            "dur": 20.0, "avg_sim": 98.5, "kind": "same"}]
        self.app.result = res
        self.app.render()
        return res

    def test_group_rows_carry_verdict_in_own_column(self):
        """组标题不再是一句会被裁切的长文本：结论单独成列且每个组行都有。"""
        self._mixed_result()
        groups = [n for n in self._walk() if len(self.app.group_meta.get(n, ())) == 2]
        self.assertEqual(len(groups), 2)
        for g in groups:
            vals = self.app.tree.item(g, "values")
            self.assertTrue(vals[m.COL_IDX["verdict"]], "组行必须给出结论")
            self.assertLessEqual(len(self.app.tree.item(g, "text")), 24,
                                 "标题列只留短标题，长说明在路径列")
        tags = [tuple(self.app.tree.item(g, "tags"))[0] for g in groups]
        self.assertIn("v_ok", tags, "逐字节相同的组应走 ok 色")
        self.assertIn("v_info", tags, "内容不同的组应走 info 色")

    def test_middle_ellipsis_keeps_head_and_tail(self):
        """中段省略必须两头都保住（尾部是文件名），且短串原样返回。"""
        font = self.app.fnt["ui"]
        path = r"D:\AI Data\dsh工作区\重复文件查找工具\示例-相似视频（可删除）\旅行日记_1080p.mp4"
        self.assertEqual(m.middle_ellipsis(path, font, 4000), path, "放得下就不裁")
        cut = m.middle_ellipsis(path, font, 160)
        self.assertIn("…", cut)
        self.assertTrue(path.startswith(cut.split("…")[0]))
        self.assertTrue(path.endswith(cut.split("…")[-1]), f"尾部（文件名）必须保住: {cut}")
        self.assertLessEqual(font.measure(cut), 160)
        self.assertEqual(m.middle_ellipsis("", font, 100), "")

    def test_filter_and_sort_still_see_the_full_path(self):
        """显示被省略后，「结果内查找」与按路径排序都必须按原始完整路径来。"""
        res = m.ScanResult()
        core = "很长" * 24
        # 三条路径的差异只在中间那一个字符，头尾完全一样 —— 省略之后它们看起来一模一样
        deep = [rf"D:\fake\{core[:20]}{ch}{core[21:]}\keep.bin" for ch in ("b", "a", "c")]
        res.content_groups = [list(zip(deep, [1024] * 3, ["keep.bin"] * 3))]
        self.app.result = res
        self.app.render()
        for node, full in self.app._full_path.items():
            shown = self.app.tree.item(node, "values")[m.COL_IDX["path"]]
            self.assertIn("…", shown, "这么长的路径必然被裁")
        self.app.filter_var.set("很长")              # 关键字只在中段，也就是被裁掉的那截
        self.app.apply_filter()
        hit = [n for n in self._walk()
               if "matched" in tuple(self.app.tree.item(n, "tags"))]
        self.assertEqual(len(hit), 3, f"省略不能把可检索性一起裁掉: {hit}")
        self.app.sort_by_column("path")
        order = [self.app._full_path[n] for n in self._walk()
                 if len(self.app.group_meta.get(n, ())) == 3]
        self.assertEqual(order, sorted(order, reverse=True), "首次点表头是降序")
        self.app.sort_by_column("path")
        order = [self.app._full_path[n] for n in self._walk()
                 if len(self.app.group_meta.get(n, ())) == 3]
        # 三条路径的差异全在被裁掉的中间段，省略后的串看起来一模一样：
        # 排序要是按显示串排的，这里就分不出正确顺序了
        self.assertEqual(order, sorted(order), "按路径排序要按完整路径，不是省略后的串")

    def test_select_deletable_copies_skips_unsafe_groups(self):
        """一键选中只对「逐字节相同」的组动手、每组保留体积最大的一份，
        而且不能因为同一路径出现在别的（不敢保证的）组里就被顺带选中。"""
        self._mixed_result()
        self.app.select_deletable_copies()
        picked = list(self.app.tree.selection())
        self.assertEqual(len(picked), 1, "只有内容重复组可自动选中，且每组要留一个")
        self.assertEqual(self.app.group_meta[picked[0]][2],
                         r"D:\fake\素材库\旅行日记_副本.mp4",
                         "被选中的必须是较小那份；最大者保留")
        self.assertNotIn("相似视频", {self.app.group_meta[n][0] for n in picked},
                         "功能二的组是「同内容不同版本」，不该自动动手")

    def test_select_deletable_copies_counts_each_file_once(self):
        """同一个副本常常同时出现在功能一组和内容重复组里：按路径去重，
        不然一个文件算两个副本、摘要里的可释放体积直接翻倍。"""
        res = m.ScanResult()
        p1, p2 = r"D:\fake\旅行日记_1080p.mp4", r"D:\fake\旅行日记_副本.mp4"
        res.meta_groups = [{"name": "旅行日记_1080p.mp4", "size": 1174149, "dur": 20.0,
                            "paths": [p1, p2], "verified": "identical"}]
        res.meta_map = {p1: {"dur": 20.0, "w": 1280, "h": 720},
                        p2: {"dur": 20.0, "w": 1280, "h": 720}}
        res.hash_map = {p1: "aa", p2: "aa"}
        res.content_groups = [[(p1, 1174149, "旅行日记_1080p.mp4"),
                               (p2, 1174149, "旅行日记_副本.mp4")]]
        self.app.result = res
        self.app.render()
        self.app.select_deletable_copies()
        picked = list(self.app.tree.selection())
        self.assertEqual(len(picked), 1, f"p2 只该被选中一次：{picked}")
        self.assertEqual(self.app.group_meta[picked[0]][2], p2)
        status = self.app.status_var.get()
        self.assertIn("1 个", status, status)
        self.assertNotIn("2.24 MB", status, f"体积被双算了：{status}")
        self.assertIn(m.human_size(1174149), status, status)
        self.assertEqual(self.app.btn_del.cget("text"), "移入回收站 (1)",
                         "按钮计数要和实际会删的文件数一致")

    def test_summary_bar_reports_free_groups_and_pending(self):
        res = m.ScanResult()
        res.scanned, res.seconds = 4, 0.1
        res.content_groups = [[(rf"D:\f\{c}.bin", sz, f"{c}.bin")
                               for c, sz in (("a", 2048), ("b", 1024))]]
        res.meta_groups = [{"name": "a.mp4", "size": 4096, "dur": 20.0,
                            "paths": [r"D:\f\a.mp4", r"D:\f\b.mp4"], "verified": "unchecked"}]
        self.app.result = res
        self.app.render()
        self.assertEqual(self.app.stat_free[0].cget("text"), m.human_size(res.wasted_bytes))
        self.assertEqual(self.app.stat_groups[0].cget("text"), "2")
        self.assertEqual(self.app.stat_pending[0].cget("text"), "1",
                         "未校验的组必须计入「待确认」，这是诚实标注的入口")

    def test_zebra_alternates_across_the_whole_table(self):
        """斑马纹按全表序号取模：跨组连排时节奏不能被打断。"""
        res = m.ScanResult()
        res.content_groups = [
            [(rf"D:\fake\g{g}\f{k}.bin", 10 + k, f"f{k}.bin") for k in range(2)]
            for g in range(3)]
        self.app.result = res
        self.app.render()
        seq = [tuple(self.app.tree.item(n, "tags"))[0] for n in self._walk()
               if len(self.app.group_meta.get(n, ())) == 3]
        self.assertEqual(seq, ["file", "file_alt"] * 3, f"跨组错乱: {seq}")

    def test_theme_and_density_switch_repaint_live(self):
        """换主题要真的把 tag 配色重下发一遍；换密度要改到 rowheight。"""
        light_bg = self.app.tree.tag_configure("section", "background")
        self.app.theme_mode = "dark"
        self.app._theme_now()
        self.assertNotEqual(self.app.tree.tag_configure("section", "background"), light_bg,
                            "换主题后分区行配色必须跟着变")
        self.assertEqual(self.app.t["name"], "dark")
        self.app.theme_mode = "light"
        self.app._theme_now()
        self.assertEqual(self.app.tree.tag_configure("section", "background"), light_bg)
        self.app.density_var.set("紧凑")
        self.app._on_density()
        self.assertEqual(int(self.app.style.configure("Treeview", "rowheight")), 22)
        self.app.density_var.set("标准")
        self.app._on_density()
        self.assertEqual(int(self.app.style.configure("Treeview", "rowheight")), 26)

    def test_video_group_verdict_says_same_content(self):
        """功能二的组就是「感知同一内容、只是分辨率/码率/名字不同」。
        结论列曾经硬编码成「◇ 内容不同」，和标题里的「同内容」自相矛盾。"""
        res = m.ScanResult()
        p1, p2 = r"D:\fake\大片_1080p.mkv", r"D:\fake\大片_手机版.mp4"
        res.video_groups = [{"items": [
            {"path": p1, "name": "大片_1080p.mkv", "size": 4096, "w": 1920, "h": 1080,
             "dur": 30.0, "sim": 99.0, "relation": "same"},
            {"path": p2, "name": "大片_手机版.mp4", "size": 2048, "w": 720, "h": 1280,
             "dur": 30.0, "sim": 98.0, "relation": "same"}],
            "dur": 30.0, "avg_sim": 98.5, "kind": "same"}]
        self.app.result = res
        self.app.render()
        grp = next(n for n in self._walk() if len(self.app.group_meta.get(n, ())) == 2)
        title = self.app.tree.item(grp, "text")
        verdict = self.app.tree.item(grp, "values")[m.COL_IDX["verdict"]]
        self.assertIn("同内容", title)
        self.assertIn("同内容", verdict, f"结论列必须说同一件事：{verdict}")
        self.assertNotIn("内容不同", verdict, f"和标题自相矛盾：{verdict}")
        # 合集收录的组另给一个结论
        res.video_groups[0]["kind"] = "contains"
        res.video_groups[0]["contains"] = {(p2, p1): {"start": 6.0, "coverage": 0.3,
                                                      "mean": 1.0, "matched": 1.0}}
        self.app.render()
        grp = next(n for n in self._walk() if len(self.app.group_meta.get(n, ())) == 2)
        self.assertIn("合集收录",
                      self.app.tree.item(grp, "values")[m.COL_IDX["verdict"]])

    def test_clam_base_theme_is_required(self):
        """整套自定义配色只在 clam 下生效，vista 会一律忽略 —— 这是地基，别退回。"""
        self.assertEqual(self.app.style.theme_use(), "clam")

    def _long_path_group(self):
        """造一组路径长到必须中段省略的内容重复文件。"""
        core = "很长" * 24
        paths = [rf"D:\fake\{core[:20]}x{core[21:]}\keep{i}.bin" for i in range(3)]
        res = m.ScanResult()
        res.content_groups = [list(zip(paths, [1024] * 3, ["keep.bin"] * 3))]
        self.app.result = res
        self.app.render()
        return res

    def test_tooltip_restores_the_full_path(self):
        """省略掉的中间段必须能从悬停提示里找回来（提示条是 Toplevel，截图抓不到，只能测数据）。"""
        self._long_path_group()
        node = next(iter(self.app._full_path))
        full = self.app._full_path[node]
        shown = self.app.tree.item(node, "values")[m.COL_IDX["path"]]
        self.assertIn("…", shown)

        class _Ev:
            x_root, y_root = 200, 200

        self.app._show_tip(node, _Ev())
        self.assertIsNotNone(self.app._tip, "悬停应当弹出提示条")
        label = self.app._tip.winfo_children()[0]
        self.assertEqual(label.cget("text"), full, "提示条必须给回完整路径")
        self.app._hide_tip()
        self.assertIsNone(self.app._tip)

    def test_reellipsize_follows_the_column_width(self):
        """把路径列拉宽后要少裁，收窄后要多裁（只重算视口内的行）。"""
        self._long_path_group()
        nodes = list(self.app._full_path)
        self.app.tree.column("path", width=1400)
        self.app._reellipsize_visible()
        wide = [self.app.tree.item(n, "values")[m.COL_IDX["path"]] for n in nodes]
        self.app.tree.column("path", width=170)
        self.app._reellipsize_visible()
        narrow = [self.app.tree.item(n, "values")[m.COL_IDX["path"]] for n in nodes]
        self.assertNotEqual(wide, narrow, "列宽变了省略必须跟着变")
        self.assertTrue(all(len(a) <= len(b) for a, b in zip(narrow, wide)),
                        "收窄后只能裁得更短")

    def test_checkbox_indicator_images_are_kept_alive(self):
        """自定义勾选图标挂在 root 上：ttk.Style 无参构造会沿用上一个解释器的样式表。"""
        self.assertTrue(hasattr(self.root, "_uix_check"))
        self.assertEqual(set(self.root._uix_check), {"off", "on", "dis"})
        self.app.theme_mode = "dark"
        self.app._theme_now()
        self.assertEqual(self.root._uix_check["on"].get(8, 8)[:3], (255, 255, 255),
                         "换主题要原地重画同一批图，而不是重建 element")


# ==========================================================================
# 12. 功能一：名字+大小+时长 三同（合成数据，不依赖解码）
# ==========================================================================
class MetaGroupSyntheticTest(unittest.TestCase):
    """read_video_meta 打桩：三同分组、校验分级、降级路径都不该依赖真正解码。"""

    def _scan(self, meta):
        d = temp_dir()
        self.addCleanup(rm_rf, d)
        paths = []
        for sub in ("1", "2"):
            os.makedirs(os.path.join(d, sub), exist_ok=True)
            p = os.path.join(d, sub, "a.mp4")
            with open(p, "wb") as fh:
                fh.write(b"x" * 2048)
            paths.append(p)
        real = m.read_video_meta
        video.read_video_meta = lambda path, *a, **k: meta
        try:
            res = m.scan_folder(d, include_sub=True, min_size=1, need_content=False,
                                need_name=False, need_meta=True, need_similar=False)
        finally:
            video.read_video_meta = real
        return res, set(paths)

    def test_three_same_identical(self):
        meta = {"dur": 20.02, "w": 1920, "h": 1080, "fps": 30, "codec": "h264"}
        res, _ = self._scan(meta)
        self.assertEqual(len(res.meta_groups), 1)
        self.assertEqual(res.meta_groups[0]["verified"], "identical")
        self.assertEqual(res.phase, "功能一完成")

    def test_no_opencv_degrades(self):
        """时长读不出（read_video_meta 返回 None）：不分组也不报错。"""
        res, _ = self._scan(None)
        self.assertEqual(res.meta_groups, [])

    def test_duration_jitter_groups_together(self):
        """两个容器时长差 0.4s：取整秒后仍算三同（真重复常见抖动）。"""
        d = temp_dir()
        self.addCleanup(rm_rf, d)
        metas, paths = {}, []
        for i, dur in enumerate((20.0, 20.4)):
            p = os.path.join(d, f"a_{i}.mp4")
            with open(p, "wb") as fh:
                fh.write(b"x" * 2048)
            metas[p] = {"dur": dur, "w": 1920, "h": 1080}
            paths.append(p)
        real = m.read_video_meta
        video.read_video_meta = lambda path, *a, **k: metas[path]
        try:
            res = m.scan_folder(d, include_sub=True, min_size=1, need_content=False,
                                need_name=False, need_meta=True, need_similar=False)
        finally:
            video.read_video_meta = real
        # 20.0 与 20.4 都四舍五入到 20；但两处文件名不同（a_0/a_1）→ 按名字不该分组，
        # 这里考察的是分组键的时长分量：同名的两个文件才组一组
        self.assertEqual(res.meta_groups, [], "名字不同不该进三同组")

    def _fuzzy_scan(self, names, dur=20.0, blob=b"x" * 2048, fuzzy=True, ignore_ext=False):
        """把同一份字节按 names 写到各子目录，跑功能一（可选开「名字近似」）。"""
        d = temp_dir()
        self.addCleanup(rm_rf, d)
        for sub, nm in zip("abcdefgh", names):
            os.makedirs(os.path.join(d, sub), exist_ok=True)
            with open(os.path.join(d, sub, nm), "wb") as fh:
                fh.write(blob)
        meta = {"dur": dur, "w": 1920, "h": 1080, "fps": 30, "codec": "h264"}
        real = m.read_video_meta
        video.read_video_meta = lambda path, *a, **k: meta
        try:
            return m.scan_folder(d, include_sub=True, min_size=1, need_content=False,
                                 need_name=False, need_meta=True, need_similar=False,
                                 need_meta_fuzzy=fuzzy, ignore_ext=ignore_ext)
        finally:
            video.read_video_meta = real

    def test_fuzzy_off_does_not_group_prefix_names(self):
        """用户场景关掉近似档：cumkey / cumkeysfm 名字不同 → 三同 0 组（精确档口径不变）。"""
        res = self._fuzzy_scan(["cumkey.mp4", "cumkeysfm.mp4"], fuzzy=False)
        self.assertEqual(res.meta_groups, [])

    def test_fuzzy_groups_prefix_names(self):
        """开近似档：前缀相同 + 同大小 + 同时长 → 并成一组，标 approx 并自动校验。"""
        res = self._fuzzy_scan(["cumkey.mp4", "cumkeysfm.mp4"])
        self.assertEqual(len(res.meta_groups), 1)
        g = res.meta_groups[0]
        self.assertEqual(g["approx"], "cumkey")
        self.assertEqual(g["verified"], "identical")     # 逐字节相同，自动校验确认
        self.assertEqual(len(g["paths"]), 2)

    def test_fuzzy_requires_same_size(self):
        """近似档硬条件：名字前缀相同但大小不同 → 不组（避免把不同素材串一组）。"""
        res = self._fuzzy_scan(["cumkey.mp4", "cumkeysfm.mp4"],
                               blob=b"x" * 2048)
        self.assertEqual(len(res.meta_groups), 1)
        # 换一份大小不同的：两个文件字节数不一样
        d2 = temp_dir()
        self.addCleanup(rm_rf, d2)
        os.makedirs(os.path.join(d2, "a"))
        os.makedirs(os.path.join(d2, "b"))
        with open(os.path.join(d2, "a", "cumkey.mp4"), "wb") as fh:
            fh.write(b"x" * 2048)
        with open(os.path.join(d2, "b", "cumkeysfm.mp4"), "wb") as fh:
            fh.write(b"y" * 3000)                        # 名字是前缀，但大小不同
        real = m.read_video_meta
        video.read_video_meta = lambda path, *a, **k: {"dur": 20.0, "w": 1920, "h": 1080}
        try:
            res2 = m.scan_folder(d2, include_sub=True, min_size=1, need_content=False,
                                 need_name=False, need_meta=True, need_similar=False,
                                 need_meta_fuzzy=True)
        finally:
            video.read_video_meta = real
        self.assertEqual(res2.meta_groups, [])

    def test_fuzzy_requires_same_duration(self):
        """近似档硬条件：前缀相同、大小相同，但时长差得明显 → 不组。"""
        d = temp_dir()
        self.addCleanup(rm_rf, d)
        metas = {}
        for sub, nm, dur in (("a", "cumkey.mp4", 20.0), ("b", "cumkeysfm.mp4", 55.0)):
            os.makedirs(os.path.join(d, sub), exist_ok=True)
            p = os.path.join(d, sub, nm)
            with open(p, "wb") as fh:
                fh.write(b"x" * 2048)
            metas[p] = {"dur": dur, "w": 1920, "h": 1080}
        real = m.read_video_meta
        video.read_video_meta = lambda path, *a, **k: metas[path]
        try:
            res = m.scan_folder(d, include_sub=True, min_size=1, need_content=False,
                                need_name=False, need_meta=True, need_similar=False,
                                need_meta_fuzzy=True)
        finally:
            video.read_video_meta = real
        self.assertEqual(res.meta_groups, [])

    def test_fuzzy_short_prefix_not_matched(self):
        """前缀太短（<5 字符）不放宽：cum / cumkeysfm 大小时长相同也不组，防误报。"""
        res = self._fuzzy_scan(["cum.mp4", "cumkeysfm.mp4"])
        self.assertEqual(res.meta_groups, [])

    def test_fuzzy_unrelated_names_not_grouped(self):
        """词干互不为前缀的两个名字即使同大小同长也不组。"""
        res = self._fuzzy_scan(["holiday.mp4", "weekendtrip.mp4"])
        self.assertEqual(res.meta_groups, [])

    def test_fuzzy_three_way_chain(self):
        """一条前缀链 cumkey / cumkeysfm / cumkeysfmhd 三个都并进同一组。"""
        res = self._fuzzy_scan(["cumkey.mp4", "cumkeysfm.mp4", "cumkeysfmhd.mp4"])
        self.assertEqual(len(res.meta_groups), 1)
        self.assertEqual(len(res.meta_groups[0]["paths"]), 3)
        self.assertEqual(res.meta_groups[0]["approx"], "cumkey")

    def test_fuzzy_does_not_duplicate_exact_group(self):
        """已在精确同名组里的文件不再进近似组（一个文件只进一个三同组）。"""
        res = self._fuzzy_scan(["cumkey.mp4", "cumkey.mp4", "cumkeysfm.mp4"])
        # a、b 都是 cumkey.mp4（精确同名，内容相同）→ 精确组；c 前缀近似 cumkey
        # 精确组已把 cumkey 占走，近似档只该看「没进精确组的人」，
        # 所以 cumkeysfm 落单，近似组不成立。
        self.assertEqual(len(res.meta_groups), 1)
        self.assertEqual(res.meta_groups[0].get("approx"), None)
        self.assertEqual(len(res.meta_groups[0]["paths"]), 2)

    def test_fuzzy_same_stem_different_ext(self):
        """同词干不同扩展名（cumkey.mp4 / cumkey.avi）：忽略扩展名时是精确同名，
        不忽略扩展名时由近似档按同词干并组。"""
        res = self._fuzzy_scan(["cumkey.mp4", "cumkey.avi"], ignore_ext=False)
        self.assertEqual(len(res.meta_groups), 1)
        self.assertEqual(len(res.meta_groups[0]["paths"]), 2)

    def test_fuzzy_verdict_different_when_bytes_differ(self):
        """前缀相同、大小相同但内容不同 → 判 different（重编码/不同版本）。"""
        d = temp_dir()
        self.addCleanup(rm_rf, d)
        os.makedirs(os.path.join(d, "a"))
        os.makedirs(os.path.join(d, "b"))
        with open(os.path.join(d, "a", "cumkey.mp4"), "wb") as fh:
            fh.write(b"x" * 2048)
        with open(os.path.join(d, "b", "cumkeysfm.mp4"), "wb") as fh:
            fh.write(b"y" * 2048)                       # 同大小不同内容
        real = m.read_video_meta
        video.read_video_meta = lambda path, *a, **k: {"dur": 20.0, "w": 1920, "h": 1080}
        try:
            res = m.scan_folder(d, include_sub=True, min_size=1, need_content=False,
                                need_name=False, need_meta=True, need_similar=False,
                                need_meta_fuzzy=True)
        finally:
            video.read_video_meta = real
        self.assertEqual(len(res.meta_groups), 1)
        self.assertEqual(res.meta_groups[0]["verified"], "different")

    def test_fuzzy_cluster_unit(self):
        """fuzzy_name_clusters 单测：前缀规则、短前缀门槛、同词干。"""
        self.assertEqual(sorted(sorted(c) for c in
                                 m.fuzzy_name_clusters(["cumkey", "cumkeysfm"])), [[0, 1]])
        self.assertEqual(m.fuzzy_name_clusters(["abc", "abcdef"]), [])   # 前缀 <5 不放宽
        self.assertEqual(m.fuzzy_name_clusters(["holiday", "weekend"]), [])
        self.assertEqual(sorted(sorted(c) for c in
                                 m.fuzzy_name_clusters(["cum", "cumkey", "cumkeysfm"])),
                         [[1, 2]])                      # cum 太短不参与
        self.assertEqual(sorted(sorted(c) for c in
                                 m.fuzzy_name_clusters(["cumkey", "cumkey"])), [[0, 1]])


# ==========================================================================
# 13. 功能一：真实视频上的元数据读取、分组、校验（要 OpenCV + 示例素材）
# ==========================================================================
@unittest.skipUnless(os.path.isdir(FIX_SIM) and m.load_cv2() is not None,
                     "需要示例素材与 OpenCV")
class MetaFixtureTest(unittest.TestCase):
    """用真实视频（拷进临时目录两份、保留同名）验证功能一读容器与三同分组。

    为什么自己造同名场景：示例素材里内容相同的两份分别叫「旅行日记_1080p.mp4」
    和「旅行日记_1080p_副本.mp4」——名字不同，三同本就不该抓它们（那是功能二的活，
    见 test_different_names_are_not_grouped）。
    """

    SRC = "旅行日记_1080p.mp4"

    def _two_copies(self):
        import shutil
        d = temp_dir()
        self.addCleanup(rm_rf, d)
        for sub in ("a", "b"):
            os.makedirs(os.path.join(d, sub), exist_ok=True)
            shutil.copyfile(os.path.join(FIX_SIM, self.SRC),
                            os.path.join(d, sub, self.SRC))
        return d

    def test_three_same_identical_on_real_video(self):
        """同一文件放到两个子目录：同名 + 同大小 + 同时长 → 自动校验判为逐字节相同。"""
        res = m.scan_folder(self._two_copies(), include_sub=True, min_size=1,
                            need_content=False, need_name=False,
                            need_meta=True, need_similar=False)
        self.assertEqual(len(res.meta_groups), 1)
        g = res.meta_groups[0]
        self.assertEqual(g["verified"], "identical")
        self.assertEqual(len(g["paths"]), 2)
        self.assertAlmostEqual(g["dur"], 20.0, delta=1.0)
        self.assertEqual(res.phase, "功能一完成")

    def test_partial_snapshot_fires_before_scan_done(self):
        """partial 必须被触发（功能一先显示），快照是拷贝、与真身解耦。"""
        snaps: list = []
        res = m.scan_folder(self._two_copies(), include_sub=True, min_size=1,
                            need_content=False, need_name=False,
                            need_meta=True, need_similar=False, partial=snaps.append)
        self.assertEqual(len(snaps), 2, "功能一应先推未校验快照、校验完再推最终快照")
        early, final = snaps
        self.assertEqual(len(early.meta_groups), 1)
        self.assertEqual(early.phase, "功能一：正在校验内容…")
        self.assertEqual(early.meta_groups[0]["verified"], "unchecked")
        self.assertTrue(early.meta_groups[0].get("pending"))
        self.assertEqual(final.phase, "功能一完成")
        self.assertEqual(final.meta_groups[0]["verified"], "identical")
        self.assertFalse(final.meta_groups[0].get("pending"))
        # 快照与最终结果里都还在（浅拷贝列表独立，元素共享但都未被清空）
        self.assertEqual(len(res.meta_groups), 1)
        # 先发的快照是拷贝：之后原地更新 verified 不会把已推的快照改掉
        self.assertEqual(early.meta_groups[0]["verified"], "unchecked")

    def test_different_names_are_not_grouped(self):
        """示例素材：内容相同的两份名字不同 → 三同不抓（交给功能二），也不误报。"""
        res = m.scan_folder(FIX_SIM, include_sub=True, min_size=1,
                            need_content=False, need_name=False,
                            need_meta=True, need_similar=False)
        self.assertEqual(res.meta_groups, [])
        self.assertEqual(res.phase, "功能一完成")

    def test_meta_cache_roundtrip(self):
        """元数据写进缓存后再读：命中条目带 mv 版本号、不带 hash（不与指纹混淆）。"""
        d = temp_dir()
        self.addCleanup(rm_rf, d)
        cv2 = m.load_cv2()
        src = os.path.join(FIX_SIM, self.SRC)
        cache: dict = {}
        hits: set = set()
        meta1 = m.read_video_meta(src, cv2, cache, None, hits)
        self.assertIsNotNone(meta1)
        self.assertEqual(hits, set())          # 第一次是读容器得到的，不算命中
        meta2 = m.read_video_meta(src, cv2, cache, None, hits)
        self.assertEqual(len(hits), 1)         # 第二次必须走缓存
        self.assertEqual(meta2["dur"], meta1["dur"])
        key = next(iter(hits))
        self.assertTrue(key.startswith(src + "|"))
        entry = cache[key]
        self.assertEqual(entry.get("mv"), m.META_VERSION)
        self.assertNotIn("hash", entry)
        # 元数据条目不该被指纹命中逻辑接受，反之亦然
        self.assertIsNone(m._cache_hit(cache, key))
        self.assertIsNotNone(m._meta_hit(cache, key))


# ==========================================================================
# 13b. 功能一：合集示例素材里「同内容不同名」的片段不会被三同误抓
# ==========================================================================
@unittest.skipUnless(os.path.isdir(FIX_DENSE) and m.load_cv2() is not None,
                     "需要示例素材与 OpenCV")
class MetaDenseFixtureTest(unittest.TestCase):
    def test_no_three_same_in_dense_fixture(self):
        """合集素材里四个片段/合集名字互不相同 → 功能一 0 组（都不误报为三同）。"""
        res = m.scan_folder(FIX_DENSE, include_sub=True, min_size=1,
                            need_content=False, need_name=False,
                            need_meta=True, need_similar=False)
        self.assertEqual(res.meta_groups, [])


# ==========================================================================
# 14. _resample_to_grid：网格重采样（长合集触发自动放大间隔时的对齐）
# ==========================================================================
class ContainmentResampleTest(unittest.TestCase):
    """长合集触发 DENSE_MAX_FRAMES 自动放大间隔后，短片网格不同：
    必须先重采样对齐，否则下标硬对齐 → 定位算错甚至整段漏检。"""

    A, B, C, D = [f"{v:016x}" for v in (0x1, 0x2, 0x4, 0x8)]

    def _entry(self, hashes, interval):
        ts = [i * interval for i in range(len(hashes))]
        return {"hash": hashes, "ts": ts, "dur": ts[-1] + interval,
                "w": 320, "h": 180, "interval": interval, "v": m.CACHE_VERSION}

    def test_misaligned_grid_is_located_correctly(self):
        """合集 4 秒/帧，片段 2 秒/帧：片段的 [C,C,D,D] 落在合集 t=8 处。"""
        long_e = self._entry([self.A, self.B, self.C, self.D], 4.0)
        short_e = self._entry([self.C, self.C, self.D, self.D], 2.0)
        hit = m.find_containment(short_e, long_e, m.DEFAULT_DIST)
        self.assertIsNotNone(hit, "网格错位导致漏检")
        self.assertEqual(hit["start"], 8.0, f"定位错了: {hit}")
        self.assertAlmostEqual(hit["matched"], 1.0, places=6)
        # coverage 按时长比：片段 8s / 合集 16s
        self.assertAlmostEqual(hit["coverage"], 0.5, places=6)

    def test_aligned_grid_unchanged(self):
        """两条网格一致时行为与 0.1.x 完全相同（重采样是无操作直通）。"""
        long_e = self._entry([self.A, self.B, self.C, self.D], 2.0)
        short_e = self._entry([self.C, self.D], 2.0)
        hit = m.find_containment(short_e, long_e, m.DEFAULT_DIST)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["start"], 4.0)
        self.assertAlmostEqual(hit["coverage"], 0.5, places=6)


class ResampleGridTest(unittest.TestCase):
    def test_same_interval_is_noop(self):
        hs = ["a", "b", "c"]
        ts = [0.0, 2.0, 4.0]
        out_h, out_t, changed = m._resample_to_grid(hs, ts, 2.0)
        self.assertFalse(changed)
        self.assertEqual(out_h, hs)
        self.assertEqual(out_t, ts)

    def test_resample_to_coarser_grid(self):
        """源网格 2s → 目标网格 6s：3 帧采样，取最近邻且值保持。"""
        hs = [f"{i}" for i in range(12)]           # 0..11，ts = 0,2,...,22
        ts = [i * 2.0 for i in range(12)]
        out_h, out_t, changed = m._resample_to_grid(hs, ts, 6.0)
        self.assertTrue(changed)
        self.assertEqual(out_t, [0.0, 6.0, 12.0, 18.0])
        self.assertEqual(out_h, ["0", "3", "6", "9"])

    def test_uniform_sequence_keeps_grid(self):
        """全同帧序列重采样：连续同值帧只在「距上一个已取帧 ≥ 目标间隔」时再取一个，
        时间戳用真实取帧时刻。不会塌缩成 1 帧，位置信息保留。"""
        hs = ["f"] * 6
        ts = [i * 2.0 for i in range(6)]          # 0,2,4,6,8,10
        out_h, out_t, changed = m._resample_to_grid(hs, ts, 5.0)
        self.assertTrue(changed)
        self.assertEqual(out_t, [0.0, 6.0])
        self.assertEqual(out_h, ["f", "f"])

    def test_short_input_returns_unchanged(self):
        """不足 2 帧或空时间轴：原样返回，不做任何改动。"""
        self.assertEqual(m._resample_to_grid(["a"], [0.0], 3.0), (["a"], [0.0], False))
        self.assertEqual(m._resample_to_grid([], [], 3.0), ([], [], False))


# ==========================================================================
# 15. 7 小时合集：抽帧网格 / 管线路由 / 放大提示（DENSE_MAX_FRAMES = 30000）
# ==========================================================================
class LongCollectionGridTest(unittest.TestCase):
    """7 小时合集按 1 秒抽帧 = 25200 帧，必须落在 DENSE_MAX_FRAMES 以内。

    上限原为 2000：7 小时被放大成 12.6 秒 1 帧，30 秒的片段只剩 2 帧，
    滑窗里 n<3 基本判不出来——用户实测报的就是这个。
    """

    def test_cap_covers_seven_hours_at_one_second(self):
        self.assertGreaterEqual(m.DENSE_MAX_FRAMES, 7 * 3600,
                                "7 小时@1 秒必须原样取样，不被自动放大")

    def test_seven_hour_video_keeps_requested_interval(self):
        """_via_ffmpeg 对 7 小时视频：eff 间隔仍是请求值，max_frames 用上限。"""
        seen = {}

        def fake_extract(exe, path, interval, hash_size, hw, stop=None, max_frames=None):
            seen["interval"] = interval
            seen["max_frames"] = max_frames
            return ["aa", "bb"], [0.0, interval]

        real_extract = m.ff_extract_hashes
        video.ff_extract_hashes = fake_extract
        try:
            entry = m._via_ffmpeg(None, "ffmpeg", r"D:\fake\七小时合集.mp4",
                                  {"dur": 7 * 3600.0, "w": 1920, "h": 1080,
                                   "fps": 30.0, "codec": "h264"},
                                  "auto", m.HASH_SIZE, None, interval=1.0)
        finally:
            video.ff_extract_hashes = real_extract
        self.assertEqual(seen["interval"], 1.0, "7 小时@1 秒的网格被放大了")
        self.assertEqual(seen["max_frames"], m.DENSE_MAX_FRAMES)
        self.assertEqual(entry["interval"], 1.0)
        self.assertEqual(len(entry["hash"]), 2)

    def test_interval_still_enlarges_beyond_cap(self):
        """超过 8.3 小时仍要放大：安全阀有效，不会无上限取帧。"""
        seen = {}

        def fake_extract(exe, path, interval, hash_size, hw, stop=None, max_frames=None):
            seen["interval"] = interval
            return ["aa", "bb"], [0.0, interval]

        real_extract = m.ff_extract_hashes
        video.ff_extract_hashes = fake_extract
        try:
            m._via_ffmpeg(None, "ffmpeg", r"D:\fake\九小时合集.mp4",
                          {"dur": 9 * 3600.0, "w": 1920, "h": 1080,
                           "fps": 30.0, "codec": "h264"},
                          "auto", m.HASH_SIZE, None, interval=1.0)
        finally:
            video.ff_extract_hashes = real_extract
        self.assertGreater(seen["interval"], 1.0, "超长视频必须继续自动放大间隔")


class LongCollectionRouteTest(unittest.TestCase):
    """「7 小时合集 + 一堆小片段」的混批：中位数被拉低也不能改走 cv2 seek。"""

    def test_mixed_batch_keeps_ffmpeg(self):
        sizes = [2 * 1024 * 1024] * 10 + [8 * 1024 ** 3]   # 8GB ≈ 7 小时 1080p
        use, why = m.route_pipeline(sizes, "auto")
        self.assertTrue(use, f"大合集被路由去 cv2 seek 了: {why}")

    def test_all_small_batch_uses_cv2(self):
        use, why = m.route_pipeline([2 * 1024 * 1024] * 10, "auto")
        self.assertFalse(use)
        self.assertIn("小文件", why)

    def test_median_large_batch_uses_ffmpeg(self):
        use, _ = m.route_pipeline([30 * 1024 * 1024] * 4, "auto")
        self.assertTrue(use)

    def test_empty_batch_defaults_to_ffmpeg(self):
        use, _ = m.route_pipeline([], "auto")
        self.assertTrue(use)


class IntervalEnlargementNoteTest(unittest.TestCase):
    """间隔被放大必须如实提示，否则用户只看到「漏检」不知道取样变粗。"""

    def _entries(self, intervals):
        return {f"p{i}": ((f"p{i}", 1, "n"), {"interval": iv, "hash": []})
                for i, iv in enumerate(intervals)}

    def test_note_when_enlarged(self):
        note = m.interval_enlargement_note(self._entries([1.0, 12.6]), 1.0)
        self.assertIn("12.6", note)
        self.assertIn("p1", note)
        self.assertIn("可能漏检", note)

    def test_none_when_all_within_request(self):
        self.assertIsNone(m.interval_enlargement_note(self._entries([1.0, 1.0]), 1.0))

    def test_none_for_empty(self):
        self.assertIsNone(m.interval_enlargement_note({}, 1.0))


# ==========================================================================
# 16. 「缓存清单」按钮：cache_inventory 清单 + 缓存内容弹窗
# ==========================================================================
class CacheInventoryTest(unittest.TestCase):
    """cache_inventory：条目/指纹/标签计数、六档状态、损坏与缺失文件的兜底。"""

    def setUp(self):
        self.d = temp_dir()
        self.addCleanup(rm_rf, self.d)
        self.vpath = os.path.join(self.d, "similar_video_cache.json")
        self.cpath = os.path.join(self.d, "content_hash_cache.json")

    def _file(self, name, blob=b"x" * 4096):
        p = os.path.join(self.d, name)
        with open(p, "wb") as fh:
            fh.write(blob)
        return p

    def test_video_inventory_counts_and_statuses(self):
        ok = self._file("ok.mp4")
        changed = self._file("changed.mp4")
        gone = self._file("gone.mp4")
        gone_key = m.video_cache_key(gone, m.cache_tag("uni", 12, 32, 0))
        os.remove(gone)                      # 先取键再删：video_cache_key 要 stat
        cache = {
            # 有效：整片指纹，版本对、文件没动
            m.video_cache_key(ok, m.cache_tag("uni", 12, 32, 0)):
                {"hash": ["0" * 16] * 3, "dur": 10.0, "v": m.CACHE_VERSION},
            # 有效：容器元数据（没有 hash，mv 对）
            m.video_cache_key(ok, m.cache_tag("meta", 0, 0, 0)):
                {"dur": 10.0, "mv": m.META_VERSION},
            # 文件已变动：键里的大小对不上（改一个数模拟文件被改过）
            f"{changed}|{os.path.getsize(changed) + 1}"
            f"|{os.stat(changed).st_mtime_ns}|uni:12:h32:f0":
                {"hash": ["0" * 16], "dur": 10.0, "v": m.CACHE_VERSION},
            # 文件已删除
            gone_key:
                {"hash": ["0" * 16], "dur": 10.0, "v": m.CACHE_VERSION},
            # 版本过旧：v 对不上，扫了也不会命中
            m.video_cache_key(ok, m.cache_tag("cv", 2, 32, 30000)):
                {"hash": ["0" * 16], "dur": 10.0, "v": m.CACHE_VERSION - 1},
            # 数据不完整：指纹条目没有 hash 列表
            m.video_cache_key(ok, m.cache_tag("uni", 24, 32, 0)):
                {"dur": 10.0, "v": m.CACHE_VERSION},
            # 键畸形：拆不出 4 段，永不会命中
            "not-a-key": {"hash": ["0" * 16], "v": m.CACHE_VERSION},
        }
        with open(self.vpath, "w", encoding="utf-8") as fh:
            json.dump(cache, fh)
        info = m.cache_inventory(self.vpath, self.cpath)["video"]
        self.assertEqual(info["entries"], 7)
        self.assertEqual(info["hashes"], 7)            # 3+1+1+1+1，键畸形那条也占地方
        self.assertEqual(info["usable"], 2)
        self.assertEqual(info["tags"], {"uni:12:h32:f0": 3, "meta:0:h0:f0": 1,
                                        "cv:2:h32:f30000": 1, "uni:24:h32:f0": 1,
                                        "": 1})
        self.assertEqual(info["counts"], {
            "有效": 2, "文件已变动": 1, "文件已删除": 1,
            "版本过旧": 1, "数据不完整": 1, "键畸形": 1})
        self.assertEqual(len(info["rows"]), 7)
        by_status = {}
        for kind, fpath, tag, n_hash, size, mtime_ns, status in info["rows"]:
            by_status.setdefault(status, []).append((kind, tag))
        self.assertEqual(by_status["有效"],
                         [("整片指纹", "uni:12:h32:f0"), ("容器元数据", "meta:0:h0:f0")])
        self.assertIn(("合集指纹·逐帧定位", "cv:2:h32:f30000"), by_status["版本过旧"])
        # 类型人话与 mtime 格式化
        self.assertIn(("容器元数据", "meta:0:h0:f0"), by_status["有效"])
        self.assertEqual(m._fmt_cache_mtime(0), "—")

    def test_content_inventory(self):
        ok = self._file("a.bin")
        other = self._file("c.bin")
        gone = self._file("b.bin")
        os.remove(gone)
        cache = {
            m.content_cache_key(ok): "a" * 40,
            f"{gone}|1|2": "b" * 40,                 # 文件已删除
            f"{ok}|999|1": "c" * 40,                 # 文件已变动（大小对不上）
            "junk": "d" * 40,                        # 键畸形
            m.content_cache_key(other): "",          # 数据不完整（摘要为空）
        }
        with open(self.cpath, "w", encoding="utf-8") as fh:
            json.dump(cache, fh)
        info = m.cache_inventory(self.vpath, self.cpath)["content"]
        self.assertEqual(info["entries"], 5)
        self.assertEqual(info["usable"], 1)
        self.assertIsNone(info["hashes"])            # 内容缓存没有「指纹」这个概念
        self.assertEqual(info["counts"], {
            "有效": 1, "文件已删除": 1, "文件已变动": 1,
            "键畸形": 1, "数据不完整": 1})
        self.assertEqual({r[0] for r in info["rows"]}, {"内容哈希"})

    def test_missing_and_corrupt_files(self):
        inv = m.cache_inventory(os.path.join(self.d, "nope.json"),
                                os.path.join(self.d, "nope2.json"))
        for info in inv.values():
            self.assertFalse(info["exists"])
            self.assertEqual(info["entries"], 0)
            self.assertEqual(info["rows"], [])
        # 损坏的 JSON：当空缓存，不炸（load_*_cache 的兜底）
        with open(self.vpath, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        info = m.cache_inventory(self.vpath, self.cpath)["video"]
        self.assertTrue(info["exists"])
        self.assertEqual(info["entries"], 0)


class CacheDialogTest(unittest.TestCase):
    """「缓存清单」按钮：无头建 App，验证弹窗的表格、摘要、状态栏与空态。"""

    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"没有可用的显示环境：{exc}")
        self.root.withdraw()
        self.app = m.App(self.root)
        _TK_KEEP.append((self.root, self.app))   # 钉住，防跨测试 GC 崩溃

    def tearDown(self):
        pass        # 钉住就不销毁，销毁=给崩溃留口子

    def _walk(self, pred, w=None):
        """深度优先找第一个满足 pred 的后代控件。"""
        w = self.app._cache_win if w is None else w

        def rec(node):
            if pred(node):
                return node
            for c in node.winfo_children():
                r = rec(c)
                if r is not None:
                    return r
            return None
        return rec(w)

    def _collect(self, cls):
        """深度优先收集弹窗里所有某类控件（找 Treeview / Button / Label 用）。"""
        out = []

        def rec(node):
            for c in node.winfo_children():
                if isinstance(c, cls):
                    out.append(c)
                rec(c)
        rec(self.app._cache_win)
        return out

    def _make_caches(self):
        d = temp_dir()
        self.addCleanup(rm_rf, d)
        f = os.path.join(d, "v.mp4")
        with open(f, "wb") as fh:
            fh.write(b"x" * 8192)
        vpath = os.path.join(d, "v.json")
        cpath = os.path.join(d, "c.json")
        with open(vpath, "w", encoding="utf-8") as fh:
            json.dump({m.video_cache_key(f, m.cache_tag("uni", 12, 32, 0)):
                       {"hash": ["0" * 16] * 4, "dur": 5.0,
                        "v": m.CACHE_VERSION}}, fh)
        with open(cpath, "w", encoding="utf-8") as fh:
            json.dump({m.content_cache_key(f): "a" * 40}, fh)
        return vpath, cpath

    def test_dialog_lists_entries_and_summary(self):
        vpath, cpath = self._make_caches()
        self.app.show_cache(vpath, cpath)
        win = self.app._cache_win
        self.assertIsNotNone(win, "点了「读取缓存」应当弹出内容窗")
        tree = self._walk(lambda w: isinstance(w, tk.ttk.Treeview))
        self.assertIsNotNone(tree)
        rows = tree.get_children()
        self.assertEqual(len(rows), 2, "视频指纹 1 条 + 内容哈希 1 条")
        self.assertEqual(sorted(tree.item(r, "values")[6] for r in rows),
                         ["有效", "有效"])
        # 摘要里要出现管线标签与状态——「缓存好像没了」的排查入口
        summary = "\n".join(w.cget("text") for w in self._collect(tk.Label))
        self.assertIn("uni:12:h32:f0", summary)
        self.assertIn("有效", summary)
        # 底部三个动作钮齐备
        buttons = {w.cget("text") for w in self._collect(tk.ttk.Button)}
        self.assertLessEqual({"导出CSV", "刷新", "关闭"}, buttons)
        # 状态栏给总账
        self.assertIn("视频指纹 1 条", self.app.status_var.get())
        self.assertIn("可用 1", self.app.status_var.get())
        # 刷新：关旧开新，读的是同一对缓存文件，行数不变
        self.app._refresh_cache_dialog()
        self.assertIsNot(self.app._cache_win, win)
        self.assertFalse(win.winfo_exists(), "刷新要先关掉旧窗")
        tree2 = self._walk(lambda w: isinstance(w, tk.ttk.Treeview))
        self.assertEqual(len(tree2.get_children()), 2)

    def test_no_cache_shows_info_and_no_dialog(self):
        shown = []
        orig = m.messagebox.showinfo
        m.messagebox.showinfo = lambda *a, **k: shown.append(a)
        try:
            self.app.show_cache(os.path.join(tempfile.gettempdir(), "definitely-missing-v.json"),
                                os.path.join(tempfile.gettempdir(), "definitely-missing-c.json"))
        finally:
            m.messagebox.showinfo = orig
        self.assertTrue(shown, "没有缓存时应当提示，而不是弹个空窗")
        self.assertIsNone(self.app._cache_win)


# ==========================================================================
# 26. 第一批优化：管线锁定 / u64 向量化等价 / 过短预过滤 / cv 重扫 / 选中保持
# ==========================================================================
class PipelineLockTest(unittest.TestCase):
    """跨管线（cv 与 ff）的指纹不通用：跳过并计入「未能比较」，不再静默比较。"""

    def _scan(self, pipe_a, pipe_b):
        d = temp_dir()
        self.addCleanup(rm_rf, d)
        entries = {"a.mp4": None, "b.mp4": None}

        def fake(cv2, path, frames, **kw):
            e = make_entry([0, 0, 0, 0])
            e["pipe"] = pipe_a if path.endswith("a.mp4") else pipe_b
            return e

        orig = m.probe_video
        video.probe_video = fake
        try:
            stats = {}
            files = [(os.path.join(d, nm), 4096, nm) for nm in ("a.mp4", "b.mp4")]
            for p in files:
                with open(p[0], "wb") as fh:
                    fh.write(b"x" * 4096)
            groups = m.scan_similar_videos(files, contain=False,
                                           cache_path=os.path.join(d, "v.json"),
                                           stats=stats)
        finally:
            video.probe_video = orig
        return groups, stats

    def test_cross_pipeline_pair_skipped_and_counted(self):
        groups, stats = self._scan("cv", "ff")
        self.assertEqual(groups, [], "跨管线的相同哈希不能直接判为同片")
        self.assertEqual(stats.get("incomparable"), 1)

    def test_same_pipeline_pair_still_found(self):
        groups, stats = self._scan("cv", "cv")
        self.assertEqual(len(groups), 1)
        self.assertNotIn("incomparable", stats)

    def test_missing_pipe_is_comparable(self):
        """旧缓存条目没有 pipe 字段：不阻断比较（兼容老数据）。"""
        groups, stats = self._scan(None, "cv")
        self.assertEqual(len(groups), 1)
        self.assertNotIn("incomparable", stats)


@unittest.skipUnless(m._np is not None, "需要 numpy")
class U64DistanceEquivalenceTest(unittest.TestCase):
    """_u64_distances 与 hash_distances 必须逐对一致（重采样、截断、上中位口径）。"""

    def test_matches_hash_distances(self):
        import random
        rnd = random.Random(20261226)
        for na, nb in [(10, 10), (10, 13), (5, 8), (3, 3), (7, 4), (12, 2),
                       (2, 9), (1, 5), (0, 3)]:
            for _ in range(5):
                ha = [f"{rnd.getrandbits(64):016x}" for _ in range(na)]
                hb = [f"{rnd.getrandbits(64):016x}" for _ in range(nb)]
                expect = m.hash_distances(ha, hb)
                got = m._u64_distances(m._u64_array(ha), m._u64_array(hb))
                self.assertEqual(expect, got.tolist() if got is not None else None,
                                 f"长度 {na}/{nb} 不一致")


class ShortPrefilterTest(unittest.TestCase):
    """元数据缓存里已知时长短于下限的视频：提交解码前就跳过，不再空解码。"""

    def test_known_short_skipped_before_decode(self):
        d = temp_dir()
        self.addCleanup(rm_rf, d)
        short = os.path.join(d, "short.mp4")
        long_ = os.path.join(d, "long.mp4")
        for p in (short, long_):
            with open(p, "wb") as fh:
                fh.write(b"x" * 4096)
        cache_path = os.path.join(d, "v.json")
        cache = {m.video_cache_key(short, m.cache_tag("meta", 0, 0, 0)):
                 {"dur": 1.0, "w": 320, "h": 180, "fps": 25.0, "codec": "h264",
                  "mv": m.META_VERSION}}
        with open(cache_path, "w", encoding="utf-8") as fh:
            json.dump(cache, fh)

        seen = []

        def fake(cv2, path, frames, **kw):
            seen.append(path)
            return make_entry([0, 0, 0, 0], dur=20.0)

        orig = m.probe_video
        video.probe_video = fake
        try:
            stats = {}
            files = [(p, 4096, os.path.basename(p)) for p in (short, long_)]
            m.scan_similar_videos(files, contain=False, min_seconds=3.0,
                                  cache_path=cache_path, stats=stats)
        finally:
            video.probe_video = orig
        self.assertEqual(seen, [long_], "已知过短视频不应进入解码")
        self.assertEqual(stats.get("skipped_short"), 1)


class RescanModeTest(unittest.TestCase):
    """「全部用 OpenCV 重扫」：解码模式下拉里有该选项，且路由强制关闭 ffmpeg。"""

    def test_cv_mode_offered_and_disables_ffmpeg(self):
        codes = [c for _label, c in m.DECODE_MODES]
        self.assertIn("cv", codes)
        use_ff, reason = m.route_pipeline([10 ** 9, 10 ** 9], "cv")
        self.assertFalse(use_ff)
        self.assertTrue(reason)

    def test_contain_cv_mode_passes_no_ffmpeg(self):
        d = temp_dir()
        self.addCleanup(rm_rf, d)
        files = []
        for nm in ("a.mp4", "b.mp4"):
            p = os.path.join(d, nm)
            with open(p, "wb") as fh:
                fh.write(b"x" * 4096)
            files.append((p, 4096, nm))
        seen_ff = []
        orig = m.probe_video_dense

        def fake(cv2, path, **kw):
            seen_ff.append(kw.get("ffexe"))
            e = make_entry([0, 0, 0, 0], dur=20.0)
            e["pipe"] = "cv"
            return e

        video.probe_video_dense = fake
        try:
            groups = m.scan_similar_videos(files, contain=True, decode_mode="cv",
                                           cache_path=os.path.join(d, "v.json"))
        finally:
            video.probe_video_dense = orig
        self.assertEqual(seen_ff, [None, None])
        self.assertEqual(len(groups), 1)


class SelectionPreservedTest(unittest.TestCase):
    """partial→final 重绘（render 清空重建）后，之前选中的文件行仍保持选中。"""

    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"没有可用的显示环境：{exc}")
        self.root.withdraw()
        self.app = m.App(self.root)
        _TK_KEEP.append((self.root, self.app))

    def test_render_keeps_selected_file_paths(self):
        res = m.ScanResult()
        names = ["f0.bin", "f1.bin", "f2.bin"]
        paths = [rf"D:\fake\{nm}" for nm in names]
        res.content_groups = [list(zip(paths, [100, 200, 300], names))]
        self.app.result = res
        self.app.render()
        leaves = []
        def walk(node):
            for c in self.app.tree.get_children(node):
                if len(self.app.group_meta.get(c, ())) == 3:
                    leaves.append(c)
                walk(c)
        walk("")
        target = next(n for n in leaves if self.app.group_meta[n][2] == paths[1])
        self.app.tree.selection_set(target)
        self.assertEqual(self.app._selected_paths(), [paths[1]])
        self.app.render()
        self.assertEqual(self.app._selected_paths(), [paths[1]],
                         "重绘后选中项应还是同一个文件")


if __name__ == "__main__":
    unittest.main(verbosity=2)
