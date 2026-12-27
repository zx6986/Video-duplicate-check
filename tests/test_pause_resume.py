# -*- coding: utf-8 -*-
"""暂停/恢复 + 断点续扫测试套件。

覆盖五层：
  1. ScanGate 闸门语义（暂停/恢复/停止的优先级与唤醒时序）
  2. 扫描链暂停/恢复的**无损性**（中断续跑的结果与一次跑完完全一致）
  3. 内容哈希缓存（命中/失效/剔除）
  4. 扫描检查点与断点续扫（存档/校验/清单变更/分组形状 round-trip）
  5. 上次扫描结果持久化（自动落盘/离线装载/个别文件被删仍可读）+ GUI 无头验证

跑法（系统 Python，没装 pytest 也能跑）：
    D:\\APP\\Python\\Python313\\python.exe -m unittest discover -s tests -v
    D:\\APP\\Python\\Python313\\python.exe tests\\test_pause_resume.py

注意：本套件会读写工具目录下的 content_hash_cache.json / scan_checkpoint.json
（与被测代码同一份真实文件），setUp/tearDown 负责清理，不留残留。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest

import tkinter as tk

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)                 # 工具目录（duplicate_finder.py 所在）
sys.path.insert(0, ROOT)

import duplicate_finder as m  # noqa: E402
import core  # noqa: E402  # 打桩打在定义模块上（见 test_regression 说明）

# 进程内反复创建/销毁 Tk 解释器是出了名的脆：GUI 测试起的扫描 worker 线程
# 在 GC 时若回收到已销毁解释器的 Python 对象（tk.Variable / PhotoImage），
# __del__ 会在非主线程调进 Tcl，直接 Tcl_AsyncDelete 把解释器杀掉——
# 表现为「跑到某两个测试之间进程 exit 3、后续测试全不执行」。
# 测试期间把这些对象钉住不回收，进程退出时再在主线程统一收尸。
_TK_KEEP: list = []


def tool_files():
    return (m.content_cache_path(), m.checkpoint_path(), m.video_cache_path(),
            m.last_result_path())


def clean_tool_files():
    for p in tool_files():
        for suffix in ("", ".tmp"):
            if os.path.exists(p + suffix):
                os.remove(p + suffix)


class _ToolDirCase(unittest.TestCase):
    """所有会碰工具目录状态文件的用例的基类：前后清场。"""

    def setUp(self):
        clean_tool_files()
        self._tmpdirs = []

    def tearDown(self):
        for d in self._tmpdirs:
            shutil.rmtree(d, ignore_errors=True)
        clean_tool_files()

    def make_dir(self, big=20, same_name=3, blob_size=256 * 1024):
        """构造一个同时能触发内容查重与同名校验的目录：
        big 个 >HEAD_LIMIT 的文件（每 4 个内容相同 → 内容组）；
        same_name 个同名同大小不同内容的文件（名字阶段 todo 非空）。"""
        d = tempfile.mkdtemp(prefix="df_pause_")
        self._tmpdirs.append(d)
        blob = os.urandom(blob_size)
        for i in range(big):
            with open(os.path.join(d, f"big{i}.bin"), "wb") as fh:
                fh.write(blob if i % 4 == 0 else os.urandom(blob_size))
        for i in range(same_name):
            sub = os.path.join(d, f"s{i}")
            os.makedirs(sub, exist_ok=True)
            with open(os.path.join(sub, "same_name.bin"), "wb") as fh:
                fh.write(os.urandom(blob_size))
        return d

    # 只跑通用查重（不依赖 OpenCV/视频素材），任何机器上都能跑
    ARGS = dict(include_sub=True, min_size=1, need_content=True, need_name=True,
                need_meta=False, need_similar=False)

    @staticmethod
    def groups_of(res):
        return (
            sorted(tuple(sorted(p for p, _, _ in g)) for g in res.content_groups),
            sorted(tuple(sorted(p for p, _, _ in g)) for g in res.name_groups),
        )


class ScanGateTest(unittest.TestCase):
    """闸门语义：暂停 ≠ 停止；停止优先于暂停；暂停中停止立即唤醒。"""

    def test_pause_resume_is_set(self):
        g = m.ScanGate()
        self.assertFalse(g.is_set())
        self.assertFalse(g.paused)
        g.pause()
        self.assertTrue(g.paused)
        self.assertFalse(g.is_set(), "暂停不能改变 is_set() 的返回值")
        g.resume()
        self.assertFalse(g.paused)
        g.set()
        self.assertTrue(g.is_set())
        g.clear()
        self.assertFalse(g.is_set())

    def test_wait_if_paused_returns_immediately_when_running(self):
        g = m.ScanGate()
        t0 = time.time()
        g.wait_if_paused()
        self.assertLess(time.time() - t0, 0.1)

    def test_stop_during_pause_wakes_waiter(self):
        g = m.ScanGate()
        g.pause()
        woke = threading.Event()

        def waiter():
            g.wait_if_paused()
            woke.set()

        threading.Thread(target=waiter, daemon=True).start()
        time.sleep(0.15)
        self.assertFalse(woke.is_set(), "暂停中不应提前醒")
        g.set()
        self.assertTrue(woke.wait(2.0), "停止后 wait_if_paused 未在 2s 内返回")

    def test_resume_wakes_waiter(self):
        g = m.ScanGate()
        g.pause()
        woke = threading.Event()

        def waiter():
            g.wait_if_paused()
            woke.set()

        threading.Thread(target=waiter, daemon=True).start()
        time.sleep(0.15)
        self.assertFalse(woke.is_set())
        g.resume()
        self.assertTrue(woke.wait(2.0), "恢复后 wait_if_paused 未返回")

    def test_plain_event_is_noop(self):
        """stop 是普通 threading.Event（测试/命令行路径）时 gate_wait 无操作。"""
        ev = threading.Event()
        self.assertFalse(m.gate_wait(ev))
        self.assertFalse(m.gate_wait(None))
        ev.set()
        self.assertTrue(m.gate_wait(ev))


class PauseResumeScanTest(_ToolDirCase):
    """扫描链暂停/恢复：结果必须与一次跑完完全一致（无损），且不能挂死。"""

    def test_pause_resume_lossless(self):
        d = self.make_dir()
        base = m.scan_folder(d, **self.ARGS)
        self.assertFalse(base.stopped)
        self.assertTrue(base.content_groups and base.name_groups)

        gate = m.ScanGate()
        fired = []

        def status(msg):
            # 这条消息在名字阶段校验内容前必发一次（same_name 文件保证 todo 非空），
            # 不依赖「每 N 个候选才汇报一次」的节奏，暂停落点确定
            if "正在校验同名文件的内容" in msg and not fired:
                fired.append(1)
                gate.pause()
                time.sleep(0.5)          # 停在半途足够久，确保循环真被闸住
                gate.resume()

        res = m.scan_folder(d, status=status, stop=gate, **self.ARGS)
        self.assertTrue(fired, "暂停回调应已触发")
        self.assertFalse(res.stopped, "暂停/恢复后不应标记为已停止")
        self.assertEqual(self.groups_of(res), self.groups_of(base),
                         "暂停/恢复后分组与一次跑完不一致")

    def test_stop_while_paused_terminates(self):
        d = self.make_dir()
        gate = m.ScanGate()
        fired = []

        def status(msg):
            if "正在校验同名文件的内容" in msg and not fired:
                fired.append(1)
                gate.pause()

        err = []

        def job():
            try:
                m.scan_folder(d, status=status, stop=gate, **self.ARGS)
            except Exception as exc:      # pragma: no cover - 只记录不预期
                err.append(exc)

        t = threading.Thread(target=job, daemon=True)
        t.start()
        time.sleep(0.8)
        self.assertTrue(fired, "回调应已触发暂停")
        gate.set()                        # 暂停中直接停止
        t.join(timeout=10)
        self.assertFalse(t.is_alive(), "暂停中停止后线程未在 10s 内退出（挂死）")
        self.assertEqual(err, [])


class ContentCacheTest(_ToolDirCase):
    """内容哈希缓存：键格式、命中/失效、剔除、扫描级复用。"""

    def test_key_format_and_missing(self):
        d = tempfile.mkdtemp(prefix="df_cc_")
        self._tmpdirs.append(d)
        f = os.path.join(d, "a.bin")
        with open(f, "wb") as fh:
            fh.write(b"hello" * 100)
        k = m.content_cache_key(f)
        self.assertTrue(k)
        self.assertEqual(k.count("|"), 2)
        self.assertTrue(k.endswith(str(os.stat(f).st_mtime_ns)))
        self.assertIsNone(m.content_cache_key(os.path.join(d, "missing.bin")))

    def test_read_hash_cache_hit_and_invalidate(self):
        d = tempfile.mkdtemp(prefix="df_cc_")
        self._tmpdirs.append(d)
        f = os.path.join(d, "a.bin")
        with open(f, "wb") as fh:
            fh.write(b"hello" * 100)
        cache = {}
        d1 = m.read_hash(f, cache=cache)
        self.assertEqual(len(cache), 1)
        self.assertEqual(m.read_hash(f, cache=cache), d1)     # 命中
        self.assertEqual(m.read_hash(f), d1)                  # 无缓存路径一致
        self.assertEqual(len(cache), 1)
        m.read_hash(f, limit=128, cache=cache)                # 读头不写缓存
        self.assertEqual(len(cache), 1)
        time.sleep(0.01)
        with open(f, "wb") as fh:
            fh.write(b"world" * 100)
        d2 = m.read_hash(f, cache=cache)
        self.assertNotEqual(d1, d2)
        self.assertEqual(len(cache), 2, "内容变了应换键重算")

    def test_save_prunes_missing_and_bad_file(self):
        d = tempfile.mkdtemp(prefix="df_cc_")
        self._tmpdirs.append(d)
        f = os.path.join(d, "a.bin")
        with open(f, "wb") as fh:
            fh.write(b"x" * 64)
        cp = os.path.join(d, "cc.json")
        key = m.content_cache_key(f)                 # 先取键：文件删了就取不到
        m.save_content_cache(cp, {key: "deadbeef"})
        self.assertEqual(m.load_content_cache(cp), {key: "deadbeef"})
        os.remove(f)
        m.save_content_cache(cp, {key: "deadbeef"})
        self.assertEqual(m.load_content_cache(cp), {}, "文件没了应被剔除")
        # 畸形键（上游 stat 失败产出 None / 任意垃圾串）同样该被丢掉，
        # 且不拖垮同批的正常条目——早先一个毒键会让整个保存中止
        f2 = os.path.join(d, "b.bin")
        with open(f2, "wb") as fh:
            fh.write(b"y" * 64)
        k2 = m.content_cache_key(f2)
        m.save_content_cache(cp, {None: "x", "garbage": "y", "": "z", k2: "ok"})
        self.assertEqual(m.load_content_cache(cp), {k2: "ok"})
        self.assertEqual(m.load_content_cache(os.path.join(d, "nope.json")), {})

    def test_scan_level_reuse(self):
        d = self.make_dir(big=10, same_name=0)
        r1 = m.scan_folder(d, **self.ARGS)
        self.assertTrue(os.path.exists(m.content_cache_path()))
        calls = {"n": 0}
        orig = m.read_hash

        def counting(path, limit=None, stop=None, cache=None):
            if limit is None and cache is not None:
                key = m.content_cache_key(path)
                if key and cache.get(key):
                    calls["n"] += 1
            return orig(path, limit, stop, cache)

        core.read_hash = counting
        try:
            r2 = m.scan_folder(d, **self.ARGS)
        finally:
            core.read_hash = orig
        self.assertEqual(self.groups_of(r1), self.groups_of(r2))
        self.assertGreater(calls["n"], 0, "第二次扫描应有缓存命中")


class CheckpointTest(_ToolDirCase):
    """检查点：中断存档、续扫一致性、清单变更、版本/损坏、分组形状。"""

    def _interrupted_scan(self, d):
        """名字阶段停住 → 返回（结果, 存档）。"""
        gate = m.ScanGate()
        fired = []

        def status(msg):
            if "正在校验同名文件的内容" in msg and not fired:
                fired.append(1)
                gate.set()

        res = m.scan_folder(d, status=status, stop=gate, **self.ARGS)
        return res, m.load_checkpoint()

    def test_interrupt_writes_checkpoint_and_resume_matches(self):
        d = self.make_dir()
        base = m.scan_folder(d, **self.ARGS)
        self.assertFalse(os.path.exists(m.checkpoint_path()),
                         "正常完成后检查点应被清除")

        res_stop, ckpt = self._interrupted_scan(d)
        self.assertTrue(res_stop.stopped)
        self.assertIsNotNone(ckpt)
        self.assertIn("content", ckpt["phases_done"])
        self.assertNotIn("name", ckpt["phases_done"])

        res_resume = m.scan_folder(d, resume=ckpt, **self.ARGS)
        self.assertFalse(res_resume.stopped)
        self.assertEqual(self.groups_of(res_resume), self.groups_of(base),
                         "续扫结果与一次跑完不一致")
        self.assertFalse(os.path.exists(m.checkpoint_path()),
                         "续扫完成后检查点应被清除")

    def test_manifest_change_discards_groups(self):
        d = self.make_dir()
        base = m.scan_folder(d, **self.ARGS)
        _, ckpt = self._interrupted_scan(d)
        self.assertIsNotNone(ckpt)
        with open(os.path.join(d, "intruder.bin"), "wb") as fh:
            fh.write(os.urandom(256 * 1024))     # 清单变了
        messages = []
        res = m.scan_folder(d, resume=ckpt,
                            status=lambda msg: messages.append(msg), **self.ARGS)
        self.assertTrue(any("不一致" in x for x in messages),
                        f"应提示存档作废: {messages}")
        self.assertEqual(self.groups_of(res), self.groups_of(base),
                         "清单变更后全量重算结果应与基线一致")

    def test_version_and_corruption(self):
        p = m.checkpoint_path()
        with open(p, "w", encoding="utf-8") as fh:
            json.dump({"version": 999, "phases_done": ["content"]}, fh)
        self.assertIsNone(m.load_checkpoint())
        with open(p, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        self.assertIsNone(m.load_checkpoint())
        os.remove(p)

    def test_groups_shape_roundtrip(self):
        d = self.make_dir()
        r = m.scan_folder(d, **self.ARGS)
        payload = m.groups_to_checkpoint(r)
        text = json.dumps(payload, ensure_ascii=False)   # tuple 键不能炸
        res2 = m.ScanResult()
        m.groups_from_checkpoint(json.loads(text), res2)
        self.assertEqual(res2.content_groups, r.content_groups)
        self.assertEqual(res2.name_groups, r.name_groups)
        self.assertTrue(all(isinstance(f, tuple)
                            for g in res2.content_groups for f in g))

    def test_manifest_of_stable_and_sensitive(self):
        files = [("b", 2, "b"), ("a", 1, "a")]
        self.assertEqual(m.manifest_of(files), m.manifest_of(list(reversed(files))),
                         "摘要不应依赖枚举顺序")
        self.assertNotEqual(m.manifest_of(files),
                            m.manifest_of(files + [("c", 3, "c")]))


class LastResultTest(_ToolDirCase):
    """上次扫描结果：正常完成自动落盘、离线装载、个别文件被删不拖垮整份结果。"""

    def test_completed_scan_saves_and_roundtrips(self):
        d = self.make_dir(big=8, same_name=2)
        r = m.scan_folder(d, **self.ARGS)
        data = m.load_last_result()
        self.assertIsNotNone(data, "正常跑完应写上次结果存档")
        self.assertEqual(data["root"], d)
        got = m.last_result_to_scan(data)
        self.assertIsNotNone(got)
        self.assertEqual(got.root, d)
        self.assertEqual(got.scanned, r.scanned)
        self.assertEqual(self.groups_of(got), self.groups_of(r))
        self.assertTrue(got.options.get("need_content"), "结果应自带本次功能开关")
        self.assertTrue(all(isinstance(f, tuple)
                            for g in got.content_groups for f in g),
                        "装载后应恢复内部元组形状")

    def test_stopped_scan_does_not_overwrite_good_result(self):
        d = self.make_dir(big=4, same_name=0)
        m.scan_folder(d, **self.ARGS)
        before = m.load_last_result()
        self.assertIsNotNone(before)
        gate = m.ScanGate()
        gate.set()                              # 一进遍历就停
        res = m.scan_folder(d, stop=gate, **self.ARGS)
        self.assertTrue(res.stopped)
        after = m.load_last_result()
        self.assertEqual(after["saved_at"], before["saved_at"],
                         "中途停止不应覆盖上一次完整结果")

    def test_deleted_member_only_prunes_itself(self):
        d = self.make_dir(big=8, same_name=2)
        r = m.scan_folder(d, **self.ARGS)
        self.assertTrue(r.content_groups)
        victim = r.content_groups[0][0][0]
        total_before = len(r.content_groups)
        os.remove(victim)
        got = m.last_result_to_scan(m.load_last_result())
        missing = m.prune_missing_files(got)
        self.assertEqual(missing, [victim])
        self.assertEqual(got.scanned, r.scanned,
                         "删个别文件不应把「扫描文件数」改小")
        self.assertEqual(len(got.content_groups), total_before - 1,
                         "只应消失含该文件的那一组，其他组照常")
        self.assertFalse(any(p == victim for g in got.content_groups for p, _s, _n in g))

    def test_meta_video_and_aux_roundtrip(self):
        d = tempfile.mkdtemp(prefix="df_last_")
        self._tmpdirs.append(d)
        clip = os.path.join(d, "片段.mp4")
        comp = os.path.join(d, "合集.mp4")
        r = m.ScanResult()
        r.root = d
        r.options = {"need_meta": True, "need_similar": True, "video_contain": True}
        r.scanned, r.seconds, r.phase = 9, 12.5, "扫描完成"
        r.meta_groups = [{"name": "x.mp4", "size": 1000, "dur": 20.0,
                          "paths": [clip, comp], "verified": "different",
                          "approx": "x"}]
        r.meta_map = {clip: {"dur": 20.0, "w": 1920, "h": 1080, "fps": 30.0}}
        r.hash_map = {clip: "aa", comp: "bb"}
        r.inode_map = {clip: (7, 99)}
        hit = {"start": 6.0, "coverage": 0.5, "matched": 1.0}
        r.video_groups = [{
            "items": [{"path": comp, "name": "合集.mp4", "size": 1000, "dur": 20.0,
                        "w": 1920, "h": 1080, "sim": 99.7, "relation": "container"},
                       {"path": clip, "name": "片段.mp4", "size": 100, "dur": 5.0,
                        "w": 1280, "h": 720, "sim": 99.0, "relation": "contained"}],
            "dur": 20.0, "avg_sim": 99.7, "kind": "contains",
            "contains": {(clip, comp): hit},
            "edges": [(clip, comp, 0.997)],
        }]
        path = os.path.join(d, "last.json")
        self.assertTrue(m.save_last_result(r, path=path))
        got = m.last_result_to_scan(m.load_last_result(path))
        self.assertEqual(got.meta_groups[0]["approx"], "x")
        self.assertEqual(got.meta_groups[0]["verified"], "different")
        self.assertEqual(got.meta_map[clip]["w"], 1920)
        self.assertEqual(got.hash_map, r.hash_map)
        self.assertEqual(got.inode_map, {clip: (7, 99)})
        g = got.video_groups[0]
        self.assertEqual(g["contains"][(clip, comp)]["start"], 6.0)
        self.assertEqual(g["contains"][(clip, comp)]["coverage"], 0.5)
        self.assertEqual(g["edges"], [(clip, comp, 0.997)])
        self.assertEqual({row["relation"] for row in g["items"]},
                         {"container", "contained"})

    def test_missing_corrupt_and_old_version(self):
        p = m.last_result_path()
        with open(p, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        self.assertIsNone(m.load_last_result())
        with open(p, "w", encoding="utf-8") as fh:
            json.dump({"version": m.LAST_RESULT_VERSION + 1, "groups": {}}, fh)
        self.assertIsNone(m.load_last_result())
        os.remove(p)
        self.assertIsNone(m.load_last_result())

    def test_one_bad_group_does_not_kill_the_rest(self):
        raw = {"version": m.LAST_RESULT_VERSION, "groups": {
            "meta_groups": [{"bad": 1}],
            "content_groups": [[["a", 1, "a"], ["b", 2, "b"]], "junk",
                               [["only", 1, "only"]]],
            "name_groups": [[["c", 3, "c"], ["d", 4, "d"]]],
            "video_groups": [{"items": [{"path": "v1"}], "kind": "same"}],
            "inode_map": {"a": [1, 2], "broken": "x"},
        }}
        got = m.last_result_to_scan(raw)
        self.assertEqual(len(got.content_groups), 1)
        self.assertEqual(len(got.name_groups), 1)
        self.assertEqual(got.meta_groups, [], "坏三同组只丢自己")
        self.assertEqual(got.video_groups, [], "成员不足的视频组只丢自己")
        self.assertEqual(got.inode_map, {"a": (1, 2)})


class GuiPauseTest(_ToolDirCase):
    """GUI 无头验证（root.withdraw()，不弹窗）：暂停按钮状态机。"""

    def setUp(self):
        super().setUp()
        self.root = tk.Tk()
        self.root.withdraw()
        self.app = m.App(self.root)
        _TK_KEEP.append((self.root, self.app))   # 钉住，防 worker 线程 GC 崩溃

    def tearDown(self):
        # 不 destroy：钉住的就是活解释器。销毁后 pending 的 after 回调会报
        # 「invalid command name」，扫描 worker 线程再碰已销毁解释器的 tk 对象
        # 就是 Tcl_AsyncDelete 杀进程（跑全套时偶发，表现为无汇总退出）。
        super().tearDown()

    @staticmethod
    def _state(app):
        return (str(app.btn_start.cget("state")),
                str(app.btn_pause.cget("state")),
                app.btn_pause.cget("text"),
                str(app.btn_stop.cget("state")))

    def _pump(self, until, timeout=30):
        t0 = time.time()
        while time.time() - t0 < timeout:
            self.root.update()
            if until():
                return True
            time.sleep(0.05)
        return False

    def test_state_machine(self):
        # 空闲态
        self.assertEqual(self._state(self.app),
                         ("normal", "disabled", "暂停", "disabled"))
        d = self.make_dir(big=120, same_name=0)
        self.app.folder_var.set(d)
        self.app.meta_var.set(False)
        self.app.similar_var.set(False)
        self.app.dense_var.set(False)
        self.app.start_scan()
        self.root.update()
        # 扫描中
        self.assertEqual(self._state(self.app),
                         ("disabled", "normal", "暂停", "normal"))
        # 暂停 -> 按钮变「继续」
        self.app.toggle_pause()
        self.assertTrue(self.app.gate.paused)
        self.assertEqual(self._state(self.app)[1:3], ("normal", "继续"))
        # 继续 -> 按钮回「暂停」
        self.app.toggle_pause()
        self.assertFalse(self.app.gate.paused)
        self.assertEqual(self._state(self.app)[1:3], ("normal", "暂停"))
        # 等自然结束 -> 复位
        self.assertTrue(self._pump(
            lambda: str(self.app.btn_start.cget("state")) == "normal"))
        self.assertEqual(self._state(self.app),
                         ("normal", "disabled", "暂停", "disabled"))

    def test_stop_and_stop_while_paused(self):
        d = self.make_dir(big=120, same_name=0)
        self.app.folder_var.set(d)
        self.app.meta_var.set(False)
        self.app.similar_var.set(False)
        self.app.dense_var.set(False)
        self.app.start_scan()
        self.root.update()
        self.app.stop_scan()
        self.assertTrue(self._pump(
            lambda: str(self.app.btn_start.cget("state")) == "normal"))
        self.assertEqual(self._state(self.app),
                         ("normal", "disabled", "暂停", "disabled"))

        # 暂停中点停止
        self.app.start_scan()
        self.root.update()
        self.app.toggle_pause()
        self.app.stop_scan()
        self.assertTrue(self._pump(
            lambda: str(self.app.btn_start.cget("state")) == "normal"),
            "暂停中停止后应能收尾退出")
        self.assertEqual(self._state(self.app),
                         ("normal", "disabled", "暂停", "disabled"))

    def test_scan_after_stop_while_paused_completes(self):
        """「暂停中点停止」后再开一次扫描，必须能自然跑完。

        闸门的暂停位若不在 stop/完成时复位，新扫描会在第一个检查点被
        永久闸住——而按钮文字已被重置成「暂停」，用户点第一下实际执行
        的是恢复，状态完全对不上。这个用例就是钉那个不变式的。
        """
        d = self.make_dir(big=120, same_name=0)
        self.app.folder_var.set(d)
        self.app.meta_var.set(False)
        self.app.similar_var.set(False)
        self.app.dense_var.set(False)
        self.app.start_scan()
        self.root.update()
        self.app.toggle_pause()
        self.app.stop_scan()
        self.assertTrue(self._pump(
            lambda: str(self.app.btn_start.cget("state")) == "normal"))
        self.assertFalse(self.app.gate.paused, "停止后暂停位必须复位")

        self.app.start_scan()
        self.root.update()
        self.assertFalse(self.app.gate.paused, "新扫描开局不应处于暂停态")
        self.assertTrue(self._pump(
            lambda: str(self.app.btn_start.cget("state")) == "normal"),
            "停止-暂停后的新扫描应能自然完成（闸门未复位就会挂死到超时）")


class GuiCachedResultTest(_ToolDirCase):
    """GUI 无头验证：「读取缓存」把上次结果摊回主表，个别文件被删也不炸。"""

    ARGS = GuiPauseTest.ARGS

    def setUp(self):
        super().setUp()
        self.root = tk.Tk()
        self.root.withdraw()
        self.app = m.App(self.root)
        _TK_KEEP.append((self.root, self.app))

    def tearDown(self):
        super().tearDown()

    def test_load_shows_last_result_and_skips_deleted_file(self):
        d = self.make_dir(big=8, same_name=2)
        r = m.scan_folder(d, **self.ARGS)
        self.assertTrue(r.content_groups)
        victim = r.content_groups[0][0][0]
        os.remove(victim)
        self.app.load_cached_result()
        self.assertIsNotNone(self.app.result, "应载入上次结果而不是报错")
        self.assertIn("已载入上次扫描结果", self.app.status_var.get())
        self.assertIn("1 个文件已不存在", self.app.status_var.get())
        self.assertGreater(len(self.app.tree.get_children()), 0, "主表应有分区行")
        # 被删文件不应出现在任何文件行里，其他文件照常显示
        shown = set(self.app._full_path.values())
        self.assertNotIn(victim, shown)
        self.assertGreater(len(shown), 0, "其他成员应照常显示")

    def test_no_saved_result_is_graceful(self):
        shown = []
        orig = m.messagebox.showinfo
        m.messagebox.showinfo = lambda *a, **k: shown.append(a)
        try:
            self.app.load_cached_result()
        finally:
            m.messagebox.showinfo = orig
        self.assertTrue(shown, "没有上次结果时应提示，而不是静默失败")
        self.assertIn("没有可用", self.app.status_var.get())
        self.assertIsNone(self.app._cache_win, "连缓存也没有时不要弹空窗")


class GuiResumeTest(_ToolDirCase):
    """GUI 无头验证：续扫横幅出现/继续/丢弃、参数回填、关窗收尾。"""

    def setUp(self):
        super().setUp()
        self.root = tk.Tk()
        self.root.withdraw()
        self.app = m.App(self.root)
        _TK_KEEP.append((self.root, self.app))   # 钉住，防 worker 线程 GC 崩溃

    def tearDown(self):
        # 不 destroy：见 GuiPauseTest.tearDown 的说明（钉住就不销毁）。
        super().tearDown()

    def _pump(self, until, timeout=30):
        t0 = time.time()
        while time.time() - t0 < timeout:
            try:
                self.root.update()
            except tk.TclError:
                return False
            if until():
                return True
            time.sleep(0.05)
        return False

    def _make_interrupted(self, d):
        gate = m.ScanGate()
        fired = []

        def status(msg):
            if "正在校验同名文件的内容" in msg and not fired:
                fired.append(1)
                gate.set()

        m.scan_folder(d, status=status, stop=gate, **GuiResumeTest.ARGS)
        self.assertTrue(fired)

    ARGS = GuiPauseTest.ARGS

    def test_banner_resume_and_discard(self):
        d = self.make_dir()
        base = m.scan_folder(d, **self.ARGS)
        self._make_interrupted(d)
        self.assertTrue(os.path.exists(m.checkpoint_path()))

        app2 = m.App(self.root) if False else None      # 占位避免误用
        # 重新触发横幅（App 已在 setUp 构造，当时还没有存档）
        self.app._offer_resume()
        self.assertNotEqual(self.app.resume_bar.winfo_manager(), "",
                            "应显示续扫横幅")
        label = self.app.resume_label.cget("text")
        self.assertIn(d, label)
        self.assertIn("内容查重", label)

        # 继续上次扫描：参数回填 + 真续扫 + 完成清存档
        self.app._resume_scan()
        self.assertEqual(self.app.folder_var.get(), d, "文件夹应回填")
        self.assertFalse(self.app.meta_var.get())
        self.assertFalse(self.app.similar_var.get())
        self.assertTrue(self._pump(
            lambda: str(self.app.btn_start.cget("state")) == "normal"),
            "续扫应在超时内完成")
        self.assertIsNotNone(self.app.result)
        self.assertFalse(self.app.result.stopped)
        self.assertEqual(GuiPauseTest.groups_of(self.app.result),
                         GuiPauseTest.groups_of(base), "续扫结果应与基线一致")
        self.assertFalse(os.path.exists(m.checkpoint_path()))
        self.assertEqual(self.app.resume_bar.winfo_manager(), "",
                         "完成后横幅应隐藏")

        # 丢弃流程
        self._make_interrupted(d)
        self.app._offer_resume()
        self.assertNotEqual(self.app.resume_bar.winfo_manager(), "")
        self.app._discard_checkpoint()
        self.assertFalse(os.path.exists(m.checkpoint_path()))
        self.assertEqual(self.app.resume_bar.winfo_manager(), "")

    def test_options_changed_falls_back_to_fresh_scan(self):
        d = self.make_dir()
        self._make_interrupted(d)
        self.app._offer_resume()
        # 回填会把界面刷成存档参数，所以「选项变更」的真实可达路径是
        # **不在存档里**的选项：skip_empty 关掉后，同样的 min_kb 回填值
        # 算出的 min_size 从 1 变 0，与存档对不上 → 降级为全新扫描
        self.app.skip_empty_var.set(False)
        self.app.start_scan(resume=self.app._resume_ckpt)
        self.assertIn("选项已与存档不同", self.app.status_var.get())
        self.assertTrue(self._pump(
            lambda: str(self.app.btn_start.cget("state")) == "normal"))
        self.assertFalse(os.path.exists(m.checkpoint_path()))

    def test_close_during_scan_finishes_and_destroys(self):
        d = self.make_dir(big=120, same_name=0)
        # 被测对象是「扫描进行中关窗」：120 个小文件几十毫秒就扫完，睡 0.2 秒后
        # worker 可能已经自然退出，断言 alive 等于跟机器速度赌运气（副本环境实测
        # 复现过）。给内容哈希每条加 8ms，把扫描稳定撑到 1 秒左右，行为变确定。
        real_read_hash = m.read_hash

        def slow_read_hash(path, *a, **k):
            time.sleep(0.008)
            return real_read_hash(path, *a, **k)

        core.read_hash = slow_read_hash
        self.addCleanup(setattr, core, "read_hash", real_read_hash)
        self.app.folder_var.set(d)
        self.app.meta_var.set(False)
        self.app.similar_var.set(False)
        self.app.dense_var.set(False)
        self.app.start_scan()
        self.root.update()
        time.sleep(0.2)
        self.assertTrue(self.app.worker.is_alive())
        self.app._on_close()
        self.assertTrue(self.app._closing)
        self.assertTrue(self.app.gate.is_set(), "关窗应触发停止收尾")
        t0 = time.time()
        while time.time() - t0 < 25:
            try:
                if not self.root.winfo_exists():
                    break
                self.root.update()
            except tk.TclError:
                break
            time.sleep(0.05)
        try:
            alive = bool(self.root.winfo_exists())
        except tk.TclError:
            alive = False
        self.assertFalse(alive, "收尾后窗口应已销毁")


if __name__ == "__main__":
    unittest.main(verbosity=2)
