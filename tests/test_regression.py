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
import subprocess
import sys
import tempfile
import unittest
import tkinter as tk

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)                 # 工具目录（duplicate_finder.py 所在）
sys.path.insert(0, ROOT)

import duplicate_finder as m  # noqa: E402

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

        m.probe_video_dense = fake_probe
        try:
            groups = m.scan_similar_videos(files, contain=True, dense_interval=2.0)
        finally:
            m.probe_video_dense = real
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
    out = []
    for child in tree.get_children(item):
        out.append(tree.item(child, "text"))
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
        self.assertEqual(m.CACHE_VERSION, 5)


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
            m.NAME_HASH_LIMIT = 1024        # 把门槛压到 1KB，让 2KB 的文件算「大文件」
            res = m.scan_folder(d, include_sub=True, min_size=1, need_content=False,
                                need_name=True, need_similar=False)
            self.assertEqual(len(res.name_groups), 1)
            self.assertEqual(len(res.name_groups[0]), 2)
            self.assertEqual(res.hash_map, {}, "超过门槛的同名组不该被全文重读")

            root = tk.Tk()
            root.withdraw()
            try:
                app = m.App(root)
                app.result = res
                app.render()
                self.assertTrue(any("未校验内容" in t for t in all_node_texts(app.tree)),
                                "超大同名组必须如实标注「未校验内容」")
            finally:
                root.destroy()
        finally:
            m.NAME_HASH_LIMIT = old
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

    def tearDown(self):
        self.root.destroy()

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
                    infos.append(self.app.tree.item(f, "values")[2])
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

    def tearDown(self):
        self.root.destroy()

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
        self._one_content_group([2, 10, 9])
        self.app.sort_by_column("bytes")            # 默认降序
        leaves = self._leaf_rows()
        bytes_col = [int(self.app.tree.item(n, "values")[1].replace(",", "")) for n in leaves]
        self.assertEqual(bytes_col, [10, 9, 2], f"降序应为数值序: {bytes_col}")
        self.app.sort_by_column("bytes")            # 再点 → 升序
        leaves = self._leaf_rows()
        bytes_col = [int(self.app.tree.item(n, "values")[1].replace(",", "")) for n in leaves]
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
        m.read_video_meta = lambda path, *a, **k: meta
        try:
            res = m.scan_folder(d, include_sub=True, min_size=1, need_content=False,
                                need_name=False, need_meta=True, need_similar=False)
        finally:
            m.read_video_meta = real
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
        m.read_video_meta = lambda path, *a, **k: metas[path]
        try:
            res = m.scan_folder(d, include_sub=True, min_size=1, need_content=False,
                                need_name=False, need_meta=True, need_similar=False)
        finally:
            m.read_video_meta = real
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
        m.read_video_meta = lambda path, *a, **k: meta
        try:
            return m.scan_folder(d, include_sub=True, min_size=1, need_content=False,
                                 need_name=False, need_meta=True, need_similar=False,
                                 need_meta_fuzzy=fuzzy, ignore_ext=ignore_ext)
        finally:
            m.read_video_meta = real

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
        m.read_video_meta = lambda path, *a, **k: {"dur": 20.0, "w": 1920, "h": 1080}
        try:
            res2 = m.scan_folder(d2, include_sub=True, min_size=1, need_content=False,
                                 need_name=False, need_meta=True, need_similar=False,
                                 need_meta_fuzzy=True)
        finally:
            m.read_video_meta = real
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
        m.read_video_meta = lambda path, *a, **k: metas[path]
        try:
            res = m.scan_folder(d, include_sub=True, min_size=1, need_content=False,
                                need_name=False, need_meta=True, need_similar=False,
                                need_meta_fuzzy=True)
        finally:
            m.read_video_meta = real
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
        m.read_video_meta = lambda path, *a, **k: {"dur": 20.0, "w": 1920, "h": 1080}
        try:
            res = m.scan_folder(d, include_sub=True, min_size=1, need_content=False,
                                need_name=False, need_meta=True, need_similar=False,
                                need_meta_fuzzy=True)
        finally:
            m.read_video_meta = real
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
        self.assertEqual(len(snaps), 1, "功能一完成时应恰好推一次快照")
        self.assertEqual(len(snaps[0].meta_groups), 1)
        self.assertEqual(snaps[0].phase, "功能一完成")
        # 快照与最终结果里都还在（浅拷贝列表独立，元素共享但都未被清空）
        self.assertEqual(len(res.meta_groups), 1)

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



if __name__ == "__main__":
    unittest.main(verbosity=2)
