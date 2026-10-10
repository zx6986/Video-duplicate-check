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
    """建一个「确认可写」的临时目录。

    注意：`tempfile.mkdtemp` 建的目录（创建时带 0700）在 DSH 沙箱下连文件都写不进去
    （连 chmod 都被拒），所以每个候选都要探一次；实在不行就自己用 os.makedirs 建唯一目录。
    """
    import uuid
    bases = (None, os.path.join(ROOT, ".testtmp"))
    last = None
    for base in bases:
        try:
            if base:
                os.makedirs(base, exist_ok=True)
            d = tempfile.mkdtemp(prefix="df_test_", dir=base)
        except OSError as exc:
            last = exc
            continue
        if _writable(d):
            return d
        rm_rf(d)                       # mkdtemp 的目录在这里用不了，别留下垃圾
    for base in bases:                 # 兜底：普通创建模式（沙箱下可写）
        try:
            if base:
                os.makedirs(base, exist_ok=True)
            d = os.path.join(base or tempfile.gettempdir(), "df_test_" + uuid.uuid4().hex[:8])
            os.makedirs(d, exist_ok=True)
            if _writable(d):
                return d
        except OSError as exc:
            last = exc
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
                                video_dense=True, video_dense_interval=2.0)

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
            groups = m.scan_similar_videos(files, dense=True, dense_interval=2.0)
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
        cache_path = os.path.join(temp_dir(), "cache.json")

        def run(mode):
            stats: dict = {}
            m.scan_similar_videos(files, dense=True, dense_interval=2.0, decode_mode=mode,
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
