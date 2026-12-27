# -*- coding: utf-8 -*-
"""图形界面：主题设计系统 + App 主窗口（含删除/导出/缓存弹窗）。

tkinter 只在本模块导入；入口 duplicate_finder.py 打开界面时才加载，
命令行模式（--version/--selftest）不依赖它。
"""
from __future__ import annotations

import csv
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from collections import Counter

if sys.platform == "win32":  # 让窗口在高分屏上不发虚
    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass

import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from tkinter import font as tkfont

from cache import (
    CACHE_STATUS_BADKEY, CACHE_STATUS_CHANGED, CACHE_STATUS_DEAD,
    CACHE_STATUS_OK, CACHE_STATUS_PARTIAL, CACHE_STATUS_STALE, _fmt_cache_mtime,
    cache_inventory, checkpoint_path, clear_checkpoint, content_cache_path,
    last_result_path, load_checkpoint, load_last_result, save_last_result,
    video_cache_path,
)
from common import (
    APP_DIR, APP_TITLE, DEFAULT_DIST, DEFAULT_DURATION_TOL, DEFAULT_FRAMES,
    DEFAULT_MIN_SECONDS, LAZY_GROUP_LIMIT, ScanGate, csv_safe, human_size,
    lower_thread_priority,
)
from core import (
    NAME_HASH_LIMIT, ScanResult, last_result_to_scan, prune_missing_files,
    prune_result, scan_folder,
)
from video import DECODE_HINTS, DECODE_MODES, find_ffmpeg, load_cv2, mmss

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
# 主题：设计 token、clam 扁平主题装配、结果表列定义
#
# 三条在本机（Tk 8.6.15 / Win11）实测出的约束决定了这套外观的形状，
# 改配色或加控件前先读一遍，否则纸面好看、实现端必然失真：
#   1. 只有 clam/alt/default 吃自定义配色，vista 一律忽略 —— 所以基底换成 clam；
#   2. Treeview 的 tag 不支持逐单元格颜色（-foreground 传按列列表会报 unknown color
#      name），所以「结论」只能整行上色 + 符号/文字双编码；
#   3. 没有圆角/阴影/渐变，也没有 font-feature-settings —— 层级只能靠描边、留白、
#      字重，等宽数字必须换字体族（Cascadia Mono），图标只能用 UI 字体里就有的
#      Unicode 符号（✓ ★ ◇ ? ≡ ⊂），不能用 Segoe Fluent Icons 的私用区字形。
# 每个前景/背景配对的对比度都按 WCAG 实算过，数值标在注释里，改值请复核。
# --------------------------------------------------------------------------
LIGHT = {
    "name": "light",
    "window": "#F4F5F7",        # 应用底色（所有分区卡片所在的场）
    "surface": "#FFFFFF",       # 表格 / 摘要条
    "surface_alt": "#FAFBFC",   # 表头 / 进度槽
    "field": "#FFFFFF",         # 输入框
    "border": "#E2E5EA",        # 装饰性描边、分隔线
    "border_strong": "#8A94A3",  # 控件描边：对白底 3.07:1，满足 WCAG 1.4.11
    "text1": "#111827",         # 17.74:1 AAA
    "text2": "#4B5563",         #  7.56:1 AAA
    "text3": "#5F6B7C",         #  5.41:1（旧值 #6B7280 在 window 底色上只有 4.43，不达标）
    "disabled": "#9AA3AF",
    "accent": "#2563EB",        # 主按钮底：白字 5.17:1
    "accent_hover": "#1D4ED8",
    "link": "#1D4ED8",
    "sel_bg": "#DBEAFE", "sel_text": "#111827",   # 14.54:1
    "hit_bg": "#FEF3C7", "hit_text": "#111827",   # 15.93:1
    "ok": "#15803D", "ok_bg": "#ECFDF5",          #  5.02:1
    "info": "#1D4ED8", "info_bg": "#EFF6FF",
    "warn": "#B45309", "warn_bg": "#FFFBEB",      #  5.02:1
    "danger": "#DC2626", "danger_bg": "#FEF2F2",  #  4.83:1
    "thumb": "#C3CAD4", "thumb_hover": "#A5AEBB",
    "titlebar_dark": False,
}
DARK = {
    "name": "dark",
    "window": "#0F1115",
    "surface": "#171A21",
    "surface_alt": "#1C2028",
    "field": "#12151B",         # 输入框下陷：用明度台阶分担描边的表达任务
    "border": "#2A2F3A",
    "border_strong": "#6B7482",  # 对 surface 3.69:1（合规值，比多数暗色主题偏亮）
    "text1": "#E6EAF2",         # 14.44:1
    "text2": "#A7B0C0",         #  7.97:1
    "text3": "#8A94A6",         #  5.69:1
    "disabled": "#5C6572",
    "accent": "#2563EB",        # 与亮色同值，保持品牌一致；白字 5.17:1
    "accent_hover": "#3B82F6",
    "link": "#7FA9F5",
    "sel_bg": "#1E3A5F", "sel_text": "#E6EAF2",   #  9.54:1
    "hit_bg": "#4A3A0F", "hit_text": "#E6EAF2",   #  9.15:1
    "ok": "#4ADE80", "ok_bg": "#10231A",          #  9.99:1
    "info": "#7FA9F5", "info_bg": "#101A2E",
    "warn": "#FBBF24", "warn_bg": "#2A2109",      # 10.43:1
    "danger": "#F87171", "danger_bg": "#2A1416",  #  6.29:1
    "thumb": "#3D4451", "thumb_hover": "#4F5867",
    "titlebar_dark": True,
}
THEMES = {"light": LIGHT, "dark": DARK}
THEME_MODES = (("跟随系统", "system"), ("亮色", "light"), ("暗色", "dark"))
DENSITY = (("紧凑", 22), ("标准", 26), ("宽松", 30))
DEFAULT_DENSITY = 26
UI_PREFS_FILE = "ui_prefs.json"

# 结果表列模型：显示顺序 == values 元组顺序（Treeview 按位置映射，中途不可重排）。
# 测试用 COL_IDX 取列，不要再写死下标。
COLUMNS = ("verdict", "size", "bytes", "meta", "path")
COL_IDX = {c: i for i, c in enumerate(COLUMNS)}
BLANK_ROW = ("",) * len(COLUMNS)

# 「结论」列的取值：符号 + 文字双编码，颜色只是第三重冗余（TK 不能逐单元格上色，
# 而且色觉障碍用户必须也能读懂）。
V_IDENTICAL = "✓ 逐字节相同"
V_ALSO_SAME = "✓ 内容也完全相同"
V_DIFFERENT = "◇ 内容不同"
V_UNCHECKED = "? 未校验内容"
V_HARDLINK = "≡ 硬链接"
V_KEEP = "★ 建议保留"
V_SAFE = "✓ 可安全删除"
V_JUDGE = "◇ 需人工判断"
V_PERCEPTUAL = "≈ 同内容·不同版本"      # 功能二：感知同一内容，只是分辨率/码率/名字不同
V_CONTAIN = "⊂ 合集收录"
V_CONTAINER = "⊃ 合集"
V_PART = "⊂ 被收录"

# 组行 tag → 行首 3px 色条的图片键（见 ensure_bar_images）
BAR_BY_TAG = {"section": "section", "v_ok": "ok", "v_warn": "warn",
              "v_info": "info", "v_plain": "plain"}

COLUMN_DEFS = {
    "verdict": ("结论", "w"), "size": ("大小", "e"), "bytes": ("字节数", "e"),
    "meta": ("分辨率 · 时长 · 相似度", "w"), "path": ("完整路径", "w"),
}
# 1338px 窗口下不产生横向滚动的分配；只有「完整路径」吸收富余宽度
COLUMN_WIDTHS = {"verdict": 172, "size": 88, "bytes": 104, "meta": 224, "path": 340}
TREE_ROOT_WIDTH = 360
# Treeview 没有单元格内边距：右对齐列的文本会贴着列边界，和下一列的左对齐文本贴死。
# 所以左对齐的三列在显示值前面补一个 gutter —— 只影响显示，复制/导出走的是原始数据。
CELL_INSET = "  "


def row_values(verdict: str = "", size: str = "", bytes_: str = "",
               meta: str = "", path: str = "") -> tuple:
    """按 COLUMNS 顺序拼一行的显示值（顺带补 gutter）。集中一处，免得漏掉。"""
    return (CELL_INSET + verdict if verdict else "", size, bytes_,
            CELL_INSET + meta if meta else "", CELL_INSET + path if path else "")


def heading_label(cid: str, arrow: str = "") -> str:
    """表头要和单元格对齐：左对齐列补同样的左内缩（否则表头比内容靠左 8px，看着就是错位），
    右对齐列在尾部留 gutter（否则「字节数」和下一列表头贴死）。Treeview 没有单元格内边距，
    只能把间隙画进文字里。"""
    text, anchor = COLUMN_DEFS[cid]
    return text + arrow + " " if anchor == "e" else CELL_INSET + text + arrow


def ui_prefs_path() -> str:
    return os.path.join(APP_DIR, UI_PREFS_FILE)


def load_ui_prefs() -> dict:
    """读界面偏好（主题模式 / 密度）。读不到或坏了就用默认值，绝不因此启动失败。"""
    try:
        with open(ui_prefs_path(), "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def save_ui_prefs(prefs: dict) -> None:
    try:
        with open(ui_prefs_path(), "w", encoding="utf-8") as fh:
            json.dump(prefs, fh, ensure_ascii=False, indent=1)
    except OSError:
        pass          # 只影响下次启动的默认值，本次照常运行


def system_wants_dark() -> bool:
    """读 Windows 的 AppsUseLightTheme。非 Windows 或读不到一律按亮色。"""
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as key:
            return winreg.QueryValueEx(key, "AppsUseLightTheme")[0] == 0
    except Exception:
        return False


def resolve_dark(mode: str) -> bool:
    return system_wants_dark() if mode == "system" else mode == "dark"


def apply_titlebar(widget, dark: bool) -> None:
    """把系统标题栏染成深色（Tk 管不到标题栏，只能走 DWM）。失败无副作用。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        hwnd = ctypes.windll.user32.GetParent(widget.winfo_id())
        if not hwnd:
            return
        value = ctypes.c_int(1 if dark else 0)
        dwm = ctypes.windll.dwmapi
        # 20 = DWMWA_USE_IMMERSIVE_DARK_MODE（Win10 1809+；更早的 17763 是 19）
        for attr in (20, 19):
            if dwm.DwmSetWindowAttribute(ctypes.c_void_p(hwnd), ctypes.c_int(attr),
                                         ctypes.byref(value), ctypes.sizeof(value)) == 0:
                break
    except Exception:
        pass


def build_fonts(root) -> dict:
    """字族按存在与否回退；Tk 没有 font-feature-settings，等宽数字只能换字体族。"""
    try:
        families = set(tkfont.families(root))
    except tk.TclError:
        families = set()

    def pick(candidates: tuple, size: int, weight="normal"):
        fam = next((c for c in candidates if not families or c in families),
                   candidates[-1])
        return tkfont.Font(root=root, family=fam, size=size, weight=weight)

    ui = ("Microsoft YaHei UI", "Segoe UI", "TkDefaultFont")
    mono = ("Cascadia Mono", "Consolas", "TkFixedFont")
    return {
        "ui": pick(ui, 10), "ui_b": pick(ui, 10, "bold"),
        "sm": pick(ui, 9), "sm_b": pick(ui, 9, "bold"),
        "head": pick(ui, 9, "bold"), "sec": pick(ui, 11, "bold"),
        "h1": pick(ui, 15, "bold"), "sub": pick(ui, 9),
        "mono": pick(mono, 9), "mono_b": pick(mono, 9, "bold"),
        "stat": pick(mono, 17, "bold"),
    }


def paint_check_images(imgs: dict, t: dict, size: int = 16, gap: int = 8) -> None:
    """现画勾选框三帧。clam 自带的对勾在 16px 下看着像个 ✗（「否」的形状），语义正好反了，
    而它是这个界面出现次数最多的控件。未选 = 描边空框；选中 = accent 实底 + 白色对勾；
    禁用 = 灰底灰边，和灰掉的文字配成一套。

    图标与文字之间的间隙**画进图里**（右侧留 gap 像素底色）：element 的 -padding 实测
    撑不出这段距离，框和文字还是会贴死。"""
    wide = size + gap

    def paint(img, fill, edge, mark=None):
        img.put(t["window"], to=(0, 0, wide, size))     # 整条先铺窗口色，右侧就是间隙
        img.put(fill, to=(0, 0, size, size))
        for x in range(size):
            img.put(edge, to=(x, 0, x + 1, 1))
            img.put(edge, to=(x, size - 1, x + 1, size))
        for y in range(size):
            img.put(edge, to=(0, y, 1, y + 1))
            img.put(edge, to=(size - 1, y, size, y + 1))
        if mark:
            for (x0, y0), (x1, y1) in zip([(4, 8), (7, 11), (13, 4)], [(7, 11), (13, 4)]):
                steps = max(abs(x1 - x0), abs(y1 - y0), 1)
                for i in range(steps + 1):
                    x = x0 + (x1 - x0) * i // steps
                    y = y0 + (y1 - y0) * i // steps
                    img.put(mark, to=(max(0, x - 1), max(0, y - 1),
                                      min(size, x + 1), min(size, y + 1)))

    paint(imgs["off"], t["field"], t["border_strong"])
    paint(imgs["on"], t["accent"], t["accent"], "#FFFFFF")
    paint(imgs["dis"], t["surface_alt"], t["border"], t["disabled"])


def ensure_check_element(style, root, t: dict, size: int = 16, gap: int = 8) -> None:
    """把上面几帧挂成一个自定义 indicator element（每个 root 只建一次）。
    缓存挂在 root 上而不是 Style 上：ttk.Style 无参构造会沿用上一个解释器的样式表，
    图片却建在当前解释器里，跨过去就是死图。"""
    wide = size + gap                   # 图标与文字的间隙画进图里（element 的 -padding 撑不出来）
    imgs = getattr(root, "_uix_check", None)
    if imgs is None:
        # 图片和 Style 必须绑同一个解释器：Style 无参构造会沿用上一个 root 的
        # ttk::style，图片却建在当前 root 里，element_create 就报 image doesn't exist。
        imgs = {k: tk.PhotoImage(master=root, width=wide, height=size)
                for k in ("off", "on", "dis")}
        root._uix_check = imgs          # 必须持有引用，否则被 GC 掉图标就空了
        style.element_create("Uix.Check.indicator", "image", imgs["off"].name,
                             ("disabled", imgs["dis"].name),
                             ("selected", imgs["on"].name),
                             border=0, sticky="w", width=wide, height=size)
        # 两处 sticky 都不能带 n/s：image element 被拉高后会把图**纵向平铺成两瓣**。
        # 实测只有 element 与 layout item 都收着（sticky="w"）时才画一份并垂直居中。
        # indicator 也必须是 focus/label 的「兄弟」而不是父节点：当容器时图会铺满整块，
        # 实测结果是一条蓝底把整行文字糊掉。
        style.layout("TCheckbutton", [("Checkbutton.padding", {
            "side": "left", "sticky": "nswe", "children": [
                ("Uix.Check.indicator", {"side": "left", "sticky": "w"}),
                ("Checkbutton.focus", {"side": "left", "sticky": "nswe", "children": [
                    ("Checkbutton.label", {"side": "left", "sticky": "nswe"})]})]})])
    paint_check_images(imgs, t, size, gap)


def ensure_bar_images(root, t: dict) -> dict:
    """v0.4.0：组行 / 分区行左侧 3px 语义色条。

    Treeview 不能逐单元格着色，但行首 image 是合法的：用一张 6×16 的透明图，
    只在左 3px 上色。文字不动、tag 不动、测试钩子一个不碰。
    图片跟勾选框一样挂在 root 上，换主题时原地重画（不能换对象，否则旧行会拿到死图）。
    """
    imgs = getattr(root, "_uix_bars", None)
    if imgs is None:
        imgs = {k: tk.PhotoImage(master=root, width=6, height=16)
                for k in ("section", "ok", "warn", "info", "plain")}
        root._uix_bars = imgs
    colors = {"section": t["accent"], "ok": t["ok"], "warn": t["warn"],
              "info": t["info"], "plain": t["border"]}
    for key, img in imgs.items():
        img.blank()
        img.put(colors[key], to=(0, 0, 3, 16))
    return imgs


def _flat_layouts(style) -> None:
    """重排 element 链，去掉 clam 默认的 3D 凹凸层（border / 双 arrow）。
    配色靠 lightcolor/darkcolor/bordercolor 三色同值来压平成 1px 描边。"""
    style.layout("TButton", [("Button.button", {"sticky": "nswe", "children": [
        ("Button.focus", {"sticky": "nswe", "children": [
            ("Button.padding", {"sticky": "nswe", "children": [
                ("Button.label", {"sticky": "nswe"})]})]})]})])
    style.layout("TEntry", [("Entry.field", {"sticky": "nswe", "children": [
        ("Entry.padding", {"sticky": "nswe", "children": [
            ("Entry.textarea", {"sticky": "nswe"})]})]})])
    # TCombobox 的 layout 也**不改**：把 downarrow 挪进 field 内部后，箭头会画到
    # 边框外面（实测），默认结构才是箭头贴着输入框右侧连成一体。只换色。
    # TSpinbox 保留 clam 的**结构**（一个 null 容器把上下箭头包成右侧一列），只改 sticky：
    # 默认 null 是 sticky=""、箭头是 sticky="e"，于是箭头列又小又缩在中间，不贴边框。
    # 改成 null 撑满高度、两个箭头各占一半并 nswe，才和输入框上下边齐平。
    # （把两个箭头拆成 field 的直接子元素是错的：它们会被各自钉到对角，中间空一大截。）
    style.layout("TSpinbox", [("Spinbox.field", {"side": "top", "sticky": "nswe", "children": [
        ("null", {"side": "right", "sticky": "ns", "children": [
            ("Spinbox.uparrow", {"side": "top", "sticky": "nswe"}),
            ("Spinbox.downarrow", {"side": "bottom", "sticky": "nswe"})]}),
        ("Spinbox.padding", {"sticky": "nswe", "children": [
            ("Spinbox.textarea", {"sticky": "nswe"})]})]})])
    style.layout("Treeview", [("Treeview.field", {"children": [
        ("Treeview.border", {"children": [
            ("Treeview.treearea", {"sticky": "nswe"})]})]})])
    # 滚动条去掉上下箭头，只留一条可拖的 thumb
    style.layout("Vertical.TScrollbar", [("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [
        ("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]})])
    style.layout("Horizontal.TScrollbar", [("Horizontal.Scrollbar.trough", {"sticky": "we", "children": [
        ("Horizontal.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]})])
    style.layout("Horizontal.TProgressbar", [("Horizontal.Progressbar.trough", {"sticky": "we", "children": [
        ("Horizontal.Progressbar.pbar", {"sticky": "we"})]})])


def apply_theme(style, root, t: dict, fnt: dict, rowheight: int) -> None:
    """把 token 灌进 ttk。基底必须是 clam：vista 下这些自定义色一律不生效。"""
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass
    _flat_layouts(style)

    edge, fill = t["border_strong"], t["window"]
    style.configure(".", font=fnt["ui"], background=fill, foreground=t["text1"],
                    fieldbackground=t["field"], bordercolor=edge, lightcolor=edge,
                    darkcolor=edge, troughcolor=t["surface_alt"], focuscolor=t["accent"],
                    relief="flat", borderwidth=1)
    style.configure("TFrame", background=fill)
    style.configure("TLabel", background=fill, foreground=t["text1"])
    style.configure("Muted.TLabel", background=fill, foreground=t["text3"], font=fnt["sm"])
    style.configure("Warn.TLabel", background=fill, foreground=t["warn"], font=fnt["sm"])
    style.configure("Ok.TLabel", background=fill, foreground=t["ok"], font=fnt["sm"])
    style.configure("Head.TLabel", background=fill, foreground=t["text1"], font=fnt["ui_b"])
    style.configure("Pct.TLabel", background=fill, foreground=t["text2"], font=fnt["mono_b"])
    # v0.4.0：选项卡标题（层级只靠字重，Tk 没有圆角与阴影）。
    # 页头 H1 / 副标题用经典 tk.Label 并在 _repaint 里显式刷色，避免换主题残留亮底。
    style.configure("Card.TLabelframe", background=fill, bordercolor=t["border"],
                    lightcolor=t["border"], darkcolor=t["border"], borderwidth=1)
    style.configure("Card.TLabelframe.Label", background=fill, foreground=t["text1"],
                    font=fnt["sec"])

    # —— 按钮三层：主（accent 实底）/ 次（描边）/ 危险（红实底）——
    style.configure("TButton", font=fnt["ui"], padding=(12, 5), borderwidth=1,
                    background=t["surface"], foreground=t["text1"],
                    bordercolor=edge, lightcolor=edge, darkcolor=edge)
    style.map("TButton",
              background=[("disabled", t["surface_alt"]), ("pressed", t["sel_bg"]),
                          ("active", t["surface_alt"])],
              foreground=[("disabled", t["disabled"])],
              bordercolor=[("disabled", t["border"])],
              lightcolor=[("disabled", t["border"])],
              darkcolor=[("disabled", t["border"])])

    def solid(suffix: str, bg: str, hover: str, fg: str = "#FFFFFF"):
        name = f"{suffix}.TButton"
        style.configure(name, background=bg, foreground=fg, bordercolor=bg,
                        lightcolor=bg, darkcolor=bg, padding=(14, 5), font=fnt["ui_b"])
        style.map(name,
                  background=[("disabled", t["surface_alt"]), ("pressed", hover),
                              ("active", hover)],
                  foreground=[("disabled", t["disabled"])],
                  bordercolor=[("disabled", t["border"])],
                  lightcolor=[("disabled", t["border"])],
                  darkcolor=[("disabled", t["border"])])

    solid("Accent", t["accent"], t["accent_hover"])
    solid("Danger", t["danger"], t["danger"])
    # v0.4.0：破坏性动作降为「红描边 + 红字」，页面唯一的高饱和填充留给主按钮
    style.configure("DangerOutline.TButton", font=fnt["ui_b"], padding=(14, 5),
                    background=t["surface"], foreground=t["danger"],
                    bordercolor=t["danger"], lightcolor=t["danger"], darkcolor=t["danger"],
                    borderwidth=1)
    style.map("DangerOutline.TButton",
              background=[("disabled", t["surface_alt"]), ("active", t["danger_bg"]),
                          ("pressed", t["danger_bg"])],
              foreground=[("disabled", t["disabled"])],
              bordercolor=[("disabled", t["border"])],
              lightcolor=[("disabled", t["border"])],
              darkcolor=[("disabled", t["border"])])
    # 工具条 5 个按钮要全部常驻且不把窗口撑破：小一号的字与内距，层级仍是次按钮
    style.configure("Tool.TButton", font=fnt["sm"], padding=(8, 4),
                    background=t["surface"], foreground=t["text1"],
                    bordercolor=edge, lightcolor=edge, darkcolor=edge)
    style.map("Tool.TButton",
              background=[("disabled", t["surface_alt"]), ("pressed", t["sel_bg"]),
                          ("active", t["surface_alt"])],
              foreground=[("disabled", t["disabled"])])
    style.configure("Ghost.TButton", background=fill, foreground=t["text2"],
                    bordercolor=fill, lightcolor=fill, darkcolor=fill, borderwidth=0)
    style.map("Ghost.TButton", background=[("active", t["surface_alt"]), ("pressed", t["sel_bg"])],
              bordercolor=[("active", t["surface_alt"])],
              lightcolor=[("active", t["surface_alt"])],
              darkcolor=[("active", t["surface_alt"])],
              foreground=[("disabled", t["disabled"])])

    ensure_check_element(style, root, t)
    style.configure("TCheckbutton", background=fill, foreground=t["text1"], font=fnt["ui"],
                    padding=(2, 3))
    style.map("TCheckbutton", background=[("active", fill)],
              foreground=[("disabled", t["disabled"])])
    style.configure("Sub.TCheckbutton", indent=24)

    style.configure("TRadiobutton", background=fill, foreground=t["text1"], font=fnt["ui"])
    style.configure("TLabelframe", background=fill, bordercolor=t["border"],
                    lightcolor=t["border"], darkcolor=t["border"], borderwidth=1)
    style.configure("TLabelframe.Label", background=fill, foreground=t["text2"],
                    font=fnt["sm_b"])
    style.configure("TSeparator", background=t["border"])
    style.configure("TSizegrip", background=fill)

    style.configure("TNotebook", background=fill, bordercolor=t["border"], borderwidth=1)
    style.configure("TNotebook.Tab", font=fnt["ui"], padding=(14, 6), borderwidth=1,
                    background=t["surface_alt"], foreground=t["text2"],
                    bordercolor=t["border"], lightcolor=t["surface_alt"],
                    darkcolor=t["border"])
    style.map("TNotebook.Tab",
              background=[("selected", t["surface"])],
              foreground=[("selected", t["text1"])],
              lightcolor=[("selected", t["surface"])],
              expand=[("selected", (1, 1, 1, 0))])

    style.configure("TEntry", font=fnt["ui"], padding=(6, 4), borderwidth=1,
                    fieldbackground=t["field"], background=t["field"], foreground=t["text1"],
                    insertcolor=t["text1"], bordercolor=edge, lightcolor=edge,
                    darkcolor=edge, focuscolor=t["accent"])
    style.map("TEntry",
              bordercolor=[("focus", t["accent"])], lightcolor=[("focus", t["accent"])],
              darkcolor=[("focus", t["accent"])], fieldbackground=[("disabled", t["surface_alt"])],
              foreground=[("disabled", t["disabled"])])

    style.configure("TCombobox", font=fnt["ui"], padding=(6, 4), arrowsize=16,
                    fieldbackground=t["field"], background=t["field"], foreground=t["text1"],
                    arrowcolor=t["text2"], bordercolor=edge, lightcolor=edge, darkcolor=edge)
    style.map("TCombobox",
              fieldbackground=[("readonly", t["field"]), ("disabled", t["surface_alt"])],
              selectbackground=[("readonly", t["field"])],
              selectforeground=[("readonly", t["text1"])],
              arrowcolor=[("disabled", t["disabled"]), ("active", t["link"])])

    style.configure("TSpinbox", font=fnt["mono"], padding=(4, 3), arrowsize=16,
                    fieldbackground=t["field"], background=t["field"], foreground=t["text1"],
                    arrowcolor=t["text2"], bordercolor=edge, lightcolor=edge, darkcolor=edge)
    style.map("TSpinbox",
              arrowcolor=[("active", t["link"])],
              fieldbackground=[("readonly", t["field"])])

    style.configure("Horizontal.TProgressbar", thickness=8, borderwidth=1,
                    troughcolor=t["surface_alt"], background=t["accent"],
                    bordercolor=t["border"], lightcolor=t["accent"], darkcolor=t["accent"],
                    troughrelief="flat")
    style.configure("Vertical.TScrollbar", width=12, borderwidth=0,
                    troughcolor=fill, background=t["thumb"], bordercolor=fill,
                    lightcolor=t["thumb"], darkcolor=t["thumb"], arrowsize=0)
    style.configure("Horizontal.TScrollbar", height=12, borderwidth=0,
                    troughcolor=fill, background=t["thumb"], bordercolor=fill,
                    lightcolor=t["thumb"], darkcolor=t["thumb"], arrowsize=0)
    for orient in ("Vertical", "Horizontal"):
        style.map(f"{orient}.TScrollbar",
                  background=[("active", t["thumb_hover"]), ("disabled", fill)],
                  lightcolor=[("active", t["thumb_hover"]), ("disabled", fill)],
                  darkcolor=[("active", t["thumb_hover"]), ("disabled", fill)])

    # —— 结果表：行分隔线取代斑马纹（Tk 8.6.10+ 才有 rowseparators）——
    style.configure("Treeview", font=fnt["ui"], rowheight=rowheight, indent=22,
                    background=t["surface"], fieldbackground=t["surface"],
                    foreground=t["text1"], bordercolor=t["border"],
                    lightcolor=t["border"], darkcolor=t["border"],
                    rowseparators=t["border"], borderwidth=1)
    style.map("Treeview",
              background=[("selected", t["sel_bg"])],
              foreground=[("selected", t["sel_text"])])
    style.configure("Treeview.Heading", font=fnt["head"], padding=(8, 8), borderwidth=1,
                    relief="flat", background=t["surface_alt"], foreground=t["text2"],
                    bordercolor=t["border_strong"], lightcolor=t["border_strong"],
                    darkcolor=t["border_strong"])
    style.map("Treeview.Heading",
              background=[("active", t["sel_bg"])],
              foreground=[("active", t["link"])],
              lightcolor=[("active", t["sel_bg"])], darkcolor=[("active", t["sel_bg"])])

    root.configure(bg=fill)
    try:
        root.option_add("*TCombobox*Listbox*Background", t["surface"])
        root.option_add("*TCombobox*Listbox*Foreground", t["text1"])
        root.option_add("*TCombobox*Listbox*selectBackground", t["sel_bg"])
        root.option_add("*TCombobox*Listbox*selectForeground", t["sel_text"])
    except tk.TclError:
        pass


def style_popdown(combobox, t: dict) -> None:
    """Combobox 的下拉是首次点开才建的 tk.Listbox，option_add 够不到，只能事后染色。"""
    try:
        path = f"{combobox._w}.popdown"
        combo = combobox.tk.call("winfo", "children", path)
        if not combo:
            return
        for child in str(combo).split():
            try:
                lb = combobox.tk.call("winfo", "children", f"{path}.{child}")
            except tk.TclError:
                continue
            for name in str(lb).split():
                try:
                    combobox.tk.call(f"{path}.{child}.{name}", "configure",
                                     "-background", t["surface"], "-foreground", t["text1"],
                                     "-selectbackground", t["sel_bg"],
                                     "-selectforeground", t["sel_text"],
                                     "-highlightbackground", t["border_strong"])
                except tk.TclError:
                    pass
    except tk.TclError:
        pass


# --------------------------------------------------------------------------
# 结果表：路径中段省略
# --------------------------------------------------------------------------
def middle_ellipsis(text: str, font, max_px: int, tail_ratio: float = 0.55) -> str:
    """按像素把中间裁掉，保头保尾（尾部是文件名，最该看清）。
    二分查找保留字符数，一次 measure 都不浪费在长路径的逐字符试探上。"""
    if not text or max_px <= 8 or font.measure(text) <= max_px:
        return text
    n = len(text)
    lo, hi = 1, n - 1
    best = "…"
    while lo <= hi:
        mid = (lo + hi) // 2
        keep_tail = max(1, int(mid * tail_ratio))
        keep_head = max(1, mid - keep_tail)
        cand = text[:keep_head] + "…" + text[n - keep_tail:]
        if font.measure(cand) <= max_px:
            best = cand
            lo = mid + 1
        else:
            hi = mid - 1
    return best


# --------------------------------------------------------------------------
# 图形界面
# --------------------------------------------------------------------------
class App:
    def __init__(self, master: tk.Tk | None = None) -> None:
        self.root = master or tk.Tk()
        self.root.title(APP_TITLE)
        self.root.geometry("1320x990")   # v0.4.0：页头 + KPI 概览卡各占一行
        self.root.minsize(980, 720)

        self.queue: queue.Queue = queue.Queue()
        self.gate = ScanGate()          # 停止 + 暂停的统一闸门（duck-type 兼容 Event）
        self.worker: threading.Thread | None = None
        self.menu_item = None
        self.result: ScanResult | None = None
        self.lazy_note = ""                                # 结果集折叠时的提示（拼进摘要）
        self.group_meta: dict[str, tuple[str, int]] = {}   # tree item -> (类型, 组号)
        self._lazy_nodes: dict = {}      # tree item -> 「插入该组文件行」的函数
        self._lazy_paths: dict = {}      # tree item -> 该组路径集合（重绘后恢复选中用）
        self._full_path: dict = {}       # tree item -> 未省略的完整路径（只显示时裁）
        self._group_safe: dict = {}      # 组节点 -> 该组「可安全删除」的副本路径
        self._note: dict = {}            # 行节点 -> 补充说明（悬停提示用，如合集收录位置）
        self._zebra = 0                  # 斑马纹按全表文件行序号取模（组内取模会跨组错乱）
        self._tip = None                 # 悬停提示的 Toplevel
        self._tip_node = ""
        self._tip_job = None
        self._cache_win = None           # 「读取缓存」弹窗（刷新时关旧开新）
        self._cache_paths: tuple = (None, None)   # 弹窗当前看哪对缓存文件（刷新用）
        self._ellipsize_job = None       # 列宽变化后重算省略的去抖句柄

        # 界面偏好：主题模式与密度存 ui_prefs.json，坏了/没有就走默认
        prefs = load_ui_prefs()
        self.theme_mode = prefs.get("theme") if prefs.get("theme") in ("system", "light",
                                                                       "dark") else "system"
        try:
            self.rowheight = int(prefs.get("density", DEFAULT_DENSITY))
        except (TypeError, ValueError):
            self.rowheight = DEFAULT_DENSITY
        self.style = ttk.Style(self.root)   # 必须显式传 root：无参的 Style() 会绑到上一个解释器

        self.fnt = build_fonts(self.root)
        self.t = DARK if resolve_dark(self.theme_mode) else LIGHT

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
        # 外观：主题模式与表格密度（存进 ui_prefs.json，见 save_ui_prefs）
        self.theme_var = tk.StringVar(
            value=next(text for text, code in THEME_MODES if code == self.theme_mode))
        self.density_var = tk.StringVar(
            value=next((text for text, px in DENSITY if px == self.rowheight), "标准"))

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
            self.status_var.set("提示：未检测到 OpenCV（cv2），功能一「名字+大小+时长 三同」与"
                                "功能二「视频内容对比」已禁用；内容查重与同名分组不受影响。"
                                "装上后重启即可启用：pip install opencv-python")

        self._closing = False                  # 关窗收尾中：等 worker 落盘后再退
        self._close_deadline = 0.0
        self._resume_ckpt: dict | None = None  # 当前可用的断点续扫存档
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(100, self._poll_queue)
        self._offer_resume()          # 有未完成的扫描存档就显示继续/丢弃横幅

    # ---------------- 界面搭建 ----------------
    def _build_ui(self) -> None:
        """外观：clam 扁平主题 + 分区卡片式布局。只动表现层，
        所有被测钩子（tree / status_var / group_meta / _lazy_nodes / 各 *_chk、*_var、
        btn_start / btn_stop / progress / decode_box / ffmpeg_hint）保持原名不变。"""
        self._theme_now(repaint=False)
        style = self.style
        base, small = self.fnt["ui"], self.fnt["sm"]

        # 卡片分区靠 Labelframe 的描边与标题；卡片内部与窗口同色，
        # 这样里面的 Label/Checkbutton 不必逐个指定 background 也不会花屏。
        style.configure("TLabelframe", padding=(14, 10))

        # v0.4.0：页面左右安全边距 24px = wrap(16) + 各区(8)，统一 8px 栅格
        wrap = ttk.Frame(self.root)
        wrap.pack(fill="both", expand=True, padx=16, pady=(0, 0))

        # ===== 页头：H1 + 副标题 + 全局外观（与扫描动作彻底分离） =====
        head = ttk.Frame(wrap)
        head.pack(fill="x", padx=8, pady=(10, 8))
        hleft = ttk.Frame(head)
        hleft.pack(side="left")
        self.head_title = tk.Label(hleft, text="重复文件查找", font=self.fnt["h1"],
                                   bg=self.t["window"], fg=self.t["text1"], anchor="w")
        self.head_title.pack(fill="x")
        self.head_sub = tk.Label(
            hleft,
            text="比对视频与文件，标出可安全清理的副本 · 未校验的结论会如实标注",
            font=self.fnt["sub"], bg=self.t["window"], fg=self.t["text3"], anchor="w")
        self.head_sub.pack(fill="x", pady=(2, 0))
        # 右侧用一个 side=left 的子 Frame，保证「密度 · 主题 · 帮助」顺序可控
        hright = ttk.Frame(head)
        hright.pack(side="right")
        ttk.Label(hright, text="密度", style="Muted.TLabel").pack(side="left", padx=(0, 5))
        self.density_box = ttk.Combobox(hright, textvariable=self.density_var, width=6,
                                        state="readonly", values=[x for x, _ in DENSITY])
        self.density_box.pack(side="left", padx=(0, 12))
        self.density_box.bind("<<ComboboxSelected>>", self._on_density)
        ttk.Label(hright, text="主题", style="Muted.TLabel").pack(side="left", padx=(0, 5))
        self.theme_box = ttk.Combobox(hright, textvariable=self.theme_var, width=10,
                                      state="readonly", values=[x for x, _ in THEME_MODES])
        self.theme_box.pack(side="left", padx=(0, 12))
        self.theme_box.bind("<<ComboboxSelected>>", self._on_theme_mode)
        ttk.Separator(hright, orient="vertical").pack(side="left", fill="y", padx=(0, 8))
        ttk.Button(hright, text="? 使用帮助", style="Ghost.TButton",
                   command=self._show_help).pack(side="left")
        ttk.Separator(wrap, orient="horizontal").pack(fill="x", padx=8)

        # ===== 扫描操作条：只放扫描动作，路径框吃掉全部剩余宽度 =====
        top = ttk.Frame(wrap)
        top.pack(fill="x", padx=8, pady=(8, 6))
        ttk.Label(top, text="扫描目录", style="Muted.TLabel").pack(side="left", padx=(0, 8))
        entry = ttk.Entry(top, textvariable=self.folder_var, font=base)
        entry.pack(side="left", fill="x", expand=True, padx=(0, 10))
        ttk.Button(top, text="选择文件夹…", command=self.choose_folder).pack(side="left", padx=(0, 6))
        ttk.Separator(top, orient="vertical").pack(side="left", fill="y", padx=(0, 12))
        self.btn_start = ttk.Button(top, text="开始扫描", command=self.start_scan,
                                    style="Accent.TButton")
        self.btn_start.pack(side="left", padx=(0, 6))
        self.btn_pause = ttk.Button(top, text="暂停", command=self.toggle_pause,
                                    state="disabled")
        self.btn_pause.pack(side="left", padx=(0, 6))
        self.btn_stop = ttk.Button(top, text="停止", command=self.stop_scan, state="disabled")
        self.btn_stop.pack(side="left")

        # ===== 断点续扫横幅：启动时检测到未完成扫描才显示（默认不 pack） =====
        self.resume_bar = ttk.Frame(wrap)
        self.resume_label = ttk.Label(self.resume_bar, text="", style="Muted.TLabel")
        self.resume_label.pack(side="left", fill="x", expand=True)
        ttk.Button(self.resume_bar, text="继续上次扫描",
                   command=self._resume_scan).pack(side="right")
        ttk.Button(self.resume_bar, text="丢弃",
                   command=self._discard_checkpoint).pack(side="right", padx=(0, 6))

        # ===== 选项区：三个功能块各一张卡片，横向排布 =====
        opts = ttk.Frame(wrap)
        self.opts_frame = opts
        opts.pack(fill="x", padx=8, pady=(0, 10))
        opts.columnconfigure(1, weight=1)
        opts.columnconfigure(2, weight=2)

        # —— 卡片 1：扫描范围 ——
        scope = ttk.LabelFrame(opts, text="扫描范围", style="Card.TLabelframe")
        scope.grid(row=0, column=0, sticky="n", padx=(0, 16), pady=0)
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
        feats = ttk.LabelFrame(opts, text="视频比对", style="Card.TLabelframe")
        feats.grid(row=0, column=1, sticky="new", padx=(0, 16))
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

        # —— 卡片 3：比对参数。6 项全部常驻、分两组双列，不折叠不隐藏 ——
        params = ttk.LabelFrame(opts, text="比对参数（功能二）", style="Card.TLabelframe")
        params.grid(row=0, column=2, sticky="new")
        ttk.Label(params,
                  text="整片比对　范围：抽帧 4~48 · 距离 0~32 · 容差 1~50%",
                  style="Muted.TLabel").grid(row=0, column=0, sticky="w",
                                            padx=8, pady=(2, 6))
        basic = ttk.Frame(params)
        basic.grid(row=1, column=0, sticky="w", padx=8)
        basic_specs = (
            ("抽帧数", self.frames_var, 4, 48),
            ("汉明距离 ≤", self.dist_var, 0, 32),
            ("时长容差 %", self.dtol_var, 1, 50),
            ("跳过短于(秒)", self.vmin_var, 0, 600),
        )
        for i, (text, var, lo, hi) in enumerate(basic_specs):
            r, c = divmod(i, 2)
            ttk.Label(basic, text=text, style="Muted.TLabel").grid(
                row=r, column=c * 2, sticky="w", padx=(0, 6), pady=3)
            ttk.Spinbox(basic, from_=lo, to=hi, width=5, textvariable=var,
                        justify="center").grid(row=r, column=c * 2 + 1,
                                              sticky="w", padx=(0, 16), pady=3)
        ttk.Separator(params, orient="horizontal").grid(
            row=2, column=0, sticky="ew", padx=8, pady=(8, 6))
        ttk.Label(params, text="合集收录　勾选「含合集收录」后生效",
                  style="Muted.TLabel").grid(row=3, column=0, sticky="w",
                                            padx=8, pady=(0, 6))
        dense = ttk.Frame(params)
        dense.grid(row=4, column=0, sticky="w", padx=8)
        ttk.Label(dense, text="抽帧间隔(秒)", style="Muted.TLabel").grid(
            row=0, column=0, sticky="w", padx=(0, 6))
        ttk.Spinbox(dense, from_=1, to=10, width=5,
                    textvariable=self.dense_interval_var,
                    justify="center").grid(row=0, column=1, sticky="w", padx=(0, 16))
        ttk.Label(dense, text="逐帧解码", style="Muted.TLabel").grid(
            row=0, column=2, sticky="w", padx=(0, 6))
        self.decode_box = ttk.Combobox(dense, textvariable=self.decode_var,
                                       width=self._fit_combo_width(
                                           [label for label, _ in DECODE_MODES]),
                                       state="readonly",
                                       values=[label for label, _ in DECODE_MODES])
        self.decode_box.grid(row=0, column=3, sticky="w")
        self.decode_box.bind("<<ComboboxSelected>>", lambda _e: self._update_decode_hint())
        self.decode_hint = ttk.Label(params, text="", style="Muted.TLabel", justify="left")
        self.decode_hint.grid(row=5, column=0, sticky="w", padx=8, pady=(8, 0))
        self._update_decode_hint()
        self.ffmpeg_hint = ttk.Label(params, text="", style="Muted.TLabel", justify="left",
                                     wraplength=460)
        self.ffmpeg_hint.grid(row=6, column=0, sticky="w", padx=8, pady=(0, 2))
        ff = find_ffmpeg()
        self.ffmpeg_ok = bool(ff)
        self._update_ffmpeg_hint()

        # ===== 结果区：KPI 概览卡 + 工具条 + 表格 =====
        mid = ttk.Frame(wrap)
        mid.pack(fill="both", expand=True, padx=8, pady=(0, 6))
        mid.columnconfigure(0, weight=1)
        mid.rowconfigure(2, weight=1)

        # —— 三张概览卡：「可释放」是全页唯一视觉焦点，口径直接写在卡内 ——
        self.summary_bar = tk.Frame(mid, highlightthickness=0)
        self.summary_bar.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        for col, weight in enumerate((1, 1, 1, 2)):
            self.summary_bar.columnconfigure(col, weight=weight, uniform="kpi")
        t0 = self.t
        self.kpi_frames, self.kpi_notes = [], []
        self.stat_widgets = []
        kpi_specs = (
            ("free", "可释放", "仅逐字节相同组多出的体积",
             "只统计「内容完全相同」的重复文件里，每组保留一份之后多出来的体积；"
             "功能一与功能二的组不计入"),
            ("groups", "结果组", "四个功能合计", "四个功能加起来的分组总数"),
            ("pending", "待确认组（功能一）", "未校验 / 内容不同，需人工看",
             "功能一里结论是「未校验内容」或「内容不同」的组数 —— 这些不能只留一个，"
             "得人工看"),
        )
        for col, (key, caption, short, tip) in enumerate(kpi_specs):
            card = tk.Frame(self.summary_bar, highlightthickness=1,
                            highlightbackground=t0["border"], bg=t0["surface"])
            card.grid(row=0, column=col, sticky="nsew", padx=(0, 8))
            cap = tk.Label(card, text=caption, font=self.fnt["sm"], anchor="w",
                           bg=t0["surface"], fg=t0["text3"])
            cap.pack(fill="x", padx=12, pady=(6, 0))
            lab = tk.Label(card, text="—", font=self.fnt["stat"], anchor="w",
                           bg=t0["surface"], fg=t0["text1"])
            lab.pack(fill="x", padx=12)
            note = tk.Label(card, text=short, font=self.fnt["sm"], anchor="w",
                            bg=t0["surface"], fg=t0["text3"], justify="left",
                            wraplength=180)
            note.pack(fill="x", padx=12, pady=(0, 6))
            for w in (lab, cap, note):   # 完整口径仍可悬停查看
                w.bind("<Enter>", lambda e, txt=tip: self._show_text_tip(
                    txt, e.x_root, e.y_root))
                w.bind("<Leave>", self._hide_tip)
            self.kpi_frames.append(card)
            self.kpi_notes.append(note)
            self.stat_widgets.append((key, lab, cap, tip))
        self.stat_free, self.stat_groups, self.stat_pending = (
            (w[1], w[2]) for w in self.stat_widgets)

        # —— 操作面板：选中情况 + 两个动作，危险按钮改红描边 ——
        act = tk.Frame(self.summary_bar, highlightthickness=1,
                       highlightbackground=t0["border"], bg=t0["surface"])
        act.grid(row=0, column=3, sticky="nsew")
        self.kpi_frames.append(act)
        self.sel_var = tk.StringVar(value="")
        self.sel_label = tk.Label(act, textvariable=self.sel_var,
                                  font=self.fnt["sm"], anchor="w",
                                  bg=t0["surface"], fg=t0["text3"])
        self.sel_label.pack(fill="x", padx=12, pady=(10, 6))
        self.act_btns = tk.Frame(act, bg=t0["surface"])
        self.act_btns.pack(fill="x", padx=12, pady=(0, 10))
        self.btn_keep = ttk.Button(self.act_btns, text="选中可安全删除的副本",
                                   command=self.select_deletable_copies)
        self.btn_keep.pack(side="left")
        self.btn_del = ttk.Button(self.act_btns, text="移入回收站",
                                  style="DangerOutline.TButton", command=self.menu_delete)
        self.btn_del.pack(side="right")

        toolbar = ttk.Frame(mid)
        toolbar.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(0, 6))
        ttk.Label(toolbar, text="结果内查找", style="Muted.TLabel").pack(side="left", padx=(0, 6))
        self.filter_var = tk.StringVar()
        self.filter_entry = ttk.Entry(toolbar, textvariable=self.filter_var, width=20)
        self.filter_entry.pack(side="left")
        self.filter_entry.bind("<KeyRelease>", lambda _e: self.apply_filter())
        self.filter_entry.bind("<Escape>", lambda _e: (self.filter_var.set(""),
                                                        self.apply_filter()))
        ttk.Label(toolbar, text="排序", style="Muted.TLabel").pack(side="left", padx=(16, 6))
        sort_box = ttk.Combobox(toolbar, textvariable=self.sort_var, width=17, state="readonly",
                                values=["大小降序（大 → 小）", "大小升序（小 → 大）"])
        sort_box.pack(side="left")
        sort_box.bind("<<ComboboxSelected>>", lambda _e: self.render())
        self.filter_hint = ttk.Label(toolbar, text="（表头可排序）",
                                     style="Muted.TLabel")
        self.filter_hint.pack(side="left", padx=(8, 0))
        # 5 个按钮全部常驻；只按语义分两组 + 一条竖线，不收进「更多」
        right = ttk.Frame(toolbar)
        right.pack(side="right")
        for text, cmd in (("导出报告(CSV)", self.export_csv),
                          ("复制结果", self.copy_report)):
            ttk.Button(right, text=text, command=cmd, style="Tool.TButton").pack(
                side="left", padx=(0, 4))
        ttk.Separator(right, orient="vertical").pack(side="left", fill="y", padx=4)
        for text, cmd in (("读取缓存", self.load_cached_result),
                          ("缓存清单", self.show_cache),
                          ("清空缓存", self.clear_cache)):
            ttk.Button(right, text=text, command=cmd, style="Tool.TButton").pack(
                side="left", padx=(0, 4))

        self.tree = ttk.Treeview(mid, columns=COLUMNS, show="tree headings",
                                 selectmode="extended")
        self.tree.heading("#0", text="文件 / 分组", anchor="w")
        self._column_defs = COLUMN_DEFS
        for cid in COLUMNS:
            text, anchor = COLUMN_DEFS[cid]
            self.tree.heading(cid, text=heading_label(cid), anchor=anchor,
                              command=lambda c=cid: self.sort_by_column(c))
            self.tree.column(cid, width=COLUMN_WIDTHS[cid], anchor=anchor,
                             stretch=(cid == "path"),
                             minwidth=120 if cid == "path" else 60)
        self.tree.column("#0", width=TREE_ROOT_WIDTH, minwidth=200, stretch=False)

        vsb = ttk.Scrollbar(mid, orient="vertical", command=self.tree.yview)
        hsb = ttk.Scrollbar(mid, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.tree.grid(row=2, column=0, sticky="nsew")
        vsb.grid(row=2, column=1, sticky="ns")
        hsb.grid(row=3, column=0, sticky="ew")
        mid.rowconfigure(2, weight=1)
        mid.columnconfigure(0, weight=1)

        # 行的 tag 配色全部由 _repaint() 按当前主题下发（换主题时要整批重下）

        self.tree.bind("<Double-1>", self.on_double_click)
        self.tree.bind("<Button-3>", self.on_right_click)
        self.tree.bind("<<TreeviewOpen>>", self._on_tree_open)   # 懒加载的触发点
        self.tree.bind("<Prior>", self._key_expand)
        self.tree.bind("<Next>", self._key_expand)
        self.tree.bind("<Delete>", lambda _e: self.menu_delete())
        self.tree.bind("<Return>", lambda _e: self.menu_open())
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self._update_del_count())
        self.tree.bind("<Motion>", self._on_tree_motion)
        self.tree.bind("<Leave>", self._hide_tip)
        self.tree.bind("<Button-1>", lambda _e: self._hide_tip(), add="+")
        self.tree.bind("<MouseWheel>", lambda _e: self._hide_tip(), add="+")
        self.tree.bind("<Configure>", self._on_tree_configure)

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

        # ===== 底部：一行状态栏（语义点 + 状态文字 + 进度），帮助移到页头 =====
        bottom = ttk.Frame(wrap)
        bottom.pack(fill="x", padx=8, pady=(0, 8))
        self.progress = ttk.Progressbar(bottom, mode="determinate", length=200, maximum=100,
                                        value=0)
        self.progress.pack(side="right", padx=(8, 0))
        self.pct_var = tk.StringVar(value="")
        self.pct_label = ttk.Label(bottom, textvariable=self.pct_var, style="Pct.TLabel",
                                   width=5, anchor="e")
        self.pct_label.pack(side="right", padx=(0, 8))
        self.rescan_btn = ttk.Button(bottom, text="全部用 OpenCV 重扫",
                                     style="Tool.TButton",
                                     command=self._rescan_with_opencv)
        self.rescan_btn.pack(side="right", padx=(0, 8))
        self.rescan_btn.pack_forget()
        self.status_dot = tk.Label(bottom, text="●", font=self.fnt["sm"],
                                   bg=self.t["window"], fg=self.t["text3"])
        self.status_dot.pack(side="left", padx=(0, 6))
        ttk.Label(bottom, textvariable=self.status_var, anchor="w", justify="left",
                  style="Muted.TLabel", wraplength=1000).pack(side="left", fill="x",
                                                              expand=True)

        # 帮助内容一条不删，改成页头「? 使用帮助」按需查看；不再常驻占一行
        self.tip_label = ttk.Label(
            wrap,
            text="提示：双击打开文件 · 右键打开所在文件夹 / 复制 / 删除 · 点表头排序 · "
                 "「结果内查找」过滤 · Ctrl+C 复制 · Delete 删除 · "
                 "PageUp/PageDown 整组展开 · 悬停 0.4 秒看完整路径",
            style="Muted.TLabel", justify="left", wraplength=1290,
        )
        self.status_var.trace_add("write", self._sync_status_dot)
        self._repaint()

    # ---------------- 主题 ----------------
    def _theme_now(self, repaint: bool = True) -> None:
        self.t = DARK if resolve_dark(self.theme_mode) else LIGHT
        apply_theme(self.style, self.root, self.t, self.fnt, self.rowheight)
        apply_titlebar(self.root, self.t["titlebar_dark"])
        if repaint:
            self._repaint()

    def _repaint(self) -> None:
        """样式表覆盖不到的部分：经典 tk 控件（摘要条、右键菜单）与 Treeview tag。
        换主题时整段重跑一遍，所以颜色不能写死在别处。"""
        t, fnt = self.t, self.fnt
        if not hasattr(self, "tree"):
            return                       # _build_ui 还没搭完，搭完会再调一次
        self.menu.configure(bg=t["surface"], fg=t["text1"], activebackground=t["sel_bg"],
                            activeforeground=t["sel_text"], selectcolor=t["surface"],
                            borderwidth=0, relief="flat", font=fnt["ui"])
        self.summary_bar.configure(bg=t["window"])
        self.head_title.configure(bg=t["window"], fg=t["text1"])
        self.head_sub.configure(bg=t["window"], fg=t["text3"])
        for frame in getattr(self, "kpi_frames", ()):
            frame.configure(bg=t["surface"], highlightbackground=t["border"])
        for note in getattr(self, "kpi_notes", ()):
            note.configure(bg=t["surface"], fg=t["text3"])
        if hasattr(self, "act_btns"):
            self.act_btns.configure(bg=t["surface"])
        for _key, lab, cap, _tip in self.stat_widgets:
            lab.configure(bg=t["surface"], fg=t["text1"], font=fnt["stat"])
            cap.configure(bg=t["surface"], fg=t["text3"], font=fnt["sm"])
        self.sel_label.configure(bg=t["surface"], fg=t["text3"], font=fnt["sm"])
        # 0 项待确认是「正常」，不该挂警告色；>0 才提示需要人工判断
        pv = self.stat_pending[0].cget("text")
        self.stat_pending[0].configure(fg=t["warn"] if pv not in ("0", "—") else t["text1"])
        # 行首语义色条：原地重画，不能换 PhotoImage 对象（旧行会拿到死图）
        self._bar_imgs = ensure_bar_images(self.root, t)
        self._sync_status_dot()
        self._update_ffmpeg_hint()
        self.tree.tag_configure("section", font=fnt["sec"], background=t["surface_alt"],
                                foreground=t["text1"])
        for tag in ("file", "file_alt"):
            self.tree.tag_configure(tag, font=fnt["ui"], foreground=t["text1"])
        self.tree.tag_configure("file_alt", font=fnt["ui"], foreground=t["text1"],
                                background=t["surface_alt"])
        self.tree.tag_configure("matched", font=fnt["ui"], background=t["hit_bg"],
                                foreground=t["hit_text"])
        self.tree.tag_configure("dim", font=fnt["ui"], foreground=t["disabled"])
        # v0.4.0 状态色收敛：组行只留「极浅语义底 + 行首 3px 色条 + 结论列符号」，
        # 整行文字一律用主文本色。此前整行染绿/染蓝会把每一行的决策权重都拉平，
        # 而且 Treeview 本来就不能逐单元格着色，整行彩色是拿可读性换装饰。
        for tag, bg in (("v_ok", "ok_bg"), ("v_warn", "warn_bg"),
                        ("v_info", "info_bg"), ("v_plain", "surface")):
            self.tree.tag_configure(tag, font=fnt["ui_b"], background=t[bg],
                                    foreground=t["text1"])
        self.tree.tag_configure("v_hit", font=fnt["ui_b"], background=t["hit_bg"],
                                foreground=t["hit_text"])
        for box in (self.theme_box, self.density_box, self.decode_box):
            style_popdown(box, t)

    def _on_theme_mode(self, _event=None) -> None:
        code = dict(THEME_MODES).get(self.theme_var.get(), "system")
        self.theme_mode = code
        save_ui_prefs({"theme": code, "density": self.rowheight})
        self._theme_now()

    def _on_density(self, _event=None) -> None:
        px = dict(DENSITY).get(self.density_var.get(), DEFAULT_DENSITY)
        self.rowheight = px
        save_ui_prefs({"theme": self.theme_mode, "density": px})
        self.style.configure("Treeview", rowheight=px)

    def _update_ffmpeg_hint(self) -> None:
        if not hasattr(self, "ffmpeg_hint"):
            return
        if self.ffmpeg_ok:
            self.ffmpeg_hint.configure(
                style="Ok.TLabel",
                text="✓ 已找到 ffmpeg.exe：顺序解码提速、低优先级不抢前台")
        else:
            self.ffmpeg_hint.configure(
                style="Warn.TLabel",
                text="⚠ 未找到 ffmpeg.exe：把它放到本工具同目录，可大幅提速并降低 CPU 占用")

    def _update_decode_hint(self) -> None:
        if hasattr(self, "decode_hint"):
            self.decode_hint.configure(
                text="· " + DECODE_HINTS.get(self._decode_code(), ""))

    def _show_help(self) -> None:
        """v0.4.0：底部那行快捷键提示内容一条没删，改成页头按需查看。"""
        messagebox.showinfo("使用帮助", self.tip_label.cget("text"), parent=self.root)

    def _sync_status_dot(self, *_args) -> None:
        """状态栏语义点：按状态文字里的关键词上色，纯表现层，不碰状态机。"""
        if not hasattr(self, "status_dot"):
            return
        s, t = self.status_var.get(), self.t
        color = (t["danger"] if any(k in s for k in ("失败", "错误", "无法")) else
                 t["ok"] if any(k in s for k in ("完成", "已选中", "已选")) else
                 t["accent"] if any(k in s for k in ("扫描", "正在", "继续", "暂停")) else
                 t["text3"])
        self.status_dot.configure(foreground=color, background=t["window"])

    # ---------------- 结果表：路径省略与悬停提示 ----------------
    def _fit_combo_width(self, texts, extra: int = 4) -> int:
        """ttk 的 width 单位是「字体里 0 的宽度」，中文选项按它算必然不够宽（v0.2.2 起
        「逐帧解码」的长选项一直被裁）。用真实像素量一遍再换算，多留箭头和余量。"""
        f = self.fnt["ui"]
        unit = max(1, f.measure("0"))
        widest = max((f.measure(x) for x in texts), default=0)
        return max(6, (widest + 8) // unit + extra)

    def _path_cell(self, path: str, width: int | None = None) -> str:
        return middle_ellipsis(path, self.fnt["ui"],
                               (width or self.tree.column("path", "width")) - 16)

    def _set_path_cell(self, node: str, width: int | None = None) -> None:
        full = self._full_path.get(node)
        if not full or not self.tree.exists(node):
            return
        vals = list(self.tree.item(node, "values"))
        vals[COL_IDX["path"]] = self._path_cell(full, width)
        self.tree.item(node, values=vals)

    def _on_tree_configure(self, _event=None) -> None:
        """拖动列宽时只在停下后重算一次，且只重算视口里看得见的行。"""
        if self._ellipsize_job:
            self.root.after_cancel(self._ellipsize_job)
        self._ellipsize_job = self.root.after(200, self._reellipsize_visible)

    def _reellipsize_visible(self) -> None:
        self._ellipsize_job = None
        if not hasattr(self, "tree"):
            return
        width = self.tree.column("path", "width")
        nodes = list(self._full_path)
        # bbox 全拿不到 = 窗口还没映射，此时「看得见」这件事无从判断，就全部重算；
        # 真正在用的时候窗口必然已映射，走下面的只算视口内行的快路径。
        visible = [n for n in nodes if self.tree.bbox(n) is not None]
        for node in (visible or nodes):
            self._set_path_cell(node, width)

    def _hide_tip(self, _event=None) -> None:
        if self._tip_job:
            self.root.after_cancel(self._tip_job)
            self._tip_job = None
        if self._tip is not None:
            try:
                self._tip.destroy()
            except tk.TclError:
                pass
            self._tip = None

    def _on_tree_motion(self, event) -> None:
        node = self.tree.identify_row(event.y)
        if self._tip_job:
            self.root.after_cancel(self._tip_job)
            self._tip_job = None
        if not node or (self._tip is not None and self._tip_node == node):
            return
        self._tip_node = node
        self._tip_job = self.root.after(400, lambda: self._show_tip(node, event))

    def _tip_text(self, node: str) -> str:
        """文件行给完整路径（外加收录位置等补充说明）；组行给被拆出去的那句解释；
        分区行不提示。"""
        vals = self.tree.item(node, "values")
        parts = []
        full = self._full_path.get(node)
        if full:
            parts.append(full)
        elif vals and vals[COL_IDX["path"]]:
            parts.append(str(vals[COL_IDX["path"]]).strip())
        if self._note.get(node):
            parts.append(self._note[node])
        return "\n".join(parts)

    def _show_tip(self, node: str, event) -> None:
        self._tip_job = None
        if not self.tree.exists(node):
            return
        text = self._tip_text(node)
        if not text:
            return
        self._show_text_tip(text, event.x_root, event.y_root)

    def _show_text_tip(self, text: str, x_root: int, y_root: int) -> None:
        self._hide_tip()
        top = tk.Toplevel(self.root)
        top.wm_overrideredirect(True)
        top.wm_geometry(f"+{x_root + 14}+{y_root + 18}")
        t = self.t
        tk.Label(top, text=text, justify="left", background=t["surface_alt"],
                 foreground=t["text1"], font=self.fnt["sm"], padx=8, pady=4,
                 borderwidth=1, relief="solid", highlightbackground=t["border_strong"],
                 wraplength=460).pack()
        self._tip = top

    # ---------------- 摘要条与批量选择 ----------------
    def _update_summary(self) -> None:
        res = self.result
        if res is None:
            free, groups, pending = "—", "—", "—"
        else:
            free = human_size(res.wasted_bytes)
            groups = str(len(res.meta_groups) + len(res.content_groups)
                         + len(res.name_groups) + len(res.video_groups))
            pending = str(sum(1 for g in res.meta_groups if g["verified"] != "identical"))
        self.stat_free[0].configure(text=free)
        self.stat_groups[0].configure(text=groups)
        self.stat_pending[0].configure(text=pending)
        self._sync_rescan_button()
        self._update_del_count()

    def _sync_rescan_button(self) -> None:
        if not hasattr(self, "rescan_btn"):
            return
        stats = (self.result.video_stats if self.result else None) or {}
        show = bool(stats.get("incomparable"))
        if show and not self.rescan_btn.winfo_manager():
            self.rescan_btn.pack(side="right", padx=(0, 8))
        elif not show and self.rescan_btn.winfo_manager():
            self.rescan_btn.pack_forget()

    def _rescan_with_opencv(self) -> None:
        for text, code in DECODE_MODES:
            if code == "cv":
                self.decode_var.set(text)
                break
        self._update_decode_hint()
        self.start_scan()

    def _update_del_count(self) -> None:
        """右侧红色按钮上的 N，和中间那句「Delete 现在会作用于什么」——两处必须同一个口径。"""
        if not hasattr(self, "tree"):
            return
        paths = self._selected_paths()
        sizes = {}
        for item, meta in self.group_meta.items():
            if len(meta) == 3 and self.tree.exists(item):
                raw = str(self.tree.item(item, "values")[COL_IDX["bytes"]]).replace(",", "")
                try:
                    sizes[meta[2]] = int(raw)
                except ValueError:
                    pass
        total = sum(sizes.get(p, 0) for p in paths)
        self.btn_del.configure(text=f"移入回收站 ({len(paths)})" if paths else "移入回收站")
        if not paths:
            self.sel_var.set("未选中任何行")
        else:
            self.sel_var.set(f"已选 {len(paths)} 个文件 · {human_size(total)}"
                             "　Delete 或右侧按钮即作用于这些（移入回收站，会先弹确认）")

    def select_deletable_copies(self) -> None:
        """每组只保留体积最大的一份，选中其余 —— 且只对「逐字节相同」的组动手。
        内容不同或未校验的组一律不碰，那种判断得由人来做。

        同一个文件经常同时出现在功能一组和内容重复组里（同一份数据的两种说法），
        所以必须按**路径**去重：不然一个文件被算成两个副本，摘要里的可释放体积直接翻倍。"""
        nodes: list[str] = []
        seen: set[str] = set()
        for group, paths in list(self._group_safe.items()):
            if not paths or not self.tree.exists(group):
                continue
            self._paths_of(group)          # 懒加载：先把这一组的文件行补插出来
            want = set(paths)
            for child in self.tree.get_children(group):
                meta = self.group_meta.get(child)
                if not meta or len(meta) != 3 or meta[2] not in want or meta[2] in seen:
                    continue
                seen.add(meta[2])
                nodes.append(child)
        if not nodes:
            self.status_var.set("没有「逐字节相同」的多余副本可以自动选中；"
                                "内容不同或未校验的组需要人工判断")
            return
        self.tree.selection_set(nodes)
        self._update_del_count()
        total = sum(int(str(self.tree.item(n, "values")[COL_IDX["bytes"]]).replace(",", "") or 0)
                    for n in nodes)
        self.status_var.set(f"已选中 {len(nodes)} 个可安全删除的副本"
                            f"（每组保留最大者，共 {human_size(total)}）；"
                            "确认无误后按 Delete 或点「移入回收站」")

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

        def sortval(node):
            if key == "path":
                # 显示用的是中段省略后的串，排序必须按原始完整路径，否则顺序会漂
                return (1, self._full_path.get(node, "").casefold())
            vals = self.tree.item(node, "values")
            idx = COL_IDX[key]
            raw = vals[idx] if len(vals) > idx else ""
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
        anchor = self._column_defs[col][1]
        self.tree.heading(col, text=heading_label(col, arrow), anchor=anchor)

    def _reset_headings(self) -> None:
        for cid, (_text, anchor) in self._column_defs.items():
            self.tree.heading(cid, text=heading_label(cid), anchor=anchor)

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
                   + self._full_path.get(node, str(vals[-1] if vals else ""))).casefold()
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
        """把界面上的「逐帧解码」标签换成内部代码（auto/gpu/cpu/cv）。"""
        label = self.decode_var.get()
        for text, code in DECODE_MODES:
            if text == label:
                return code
        return "auto"

    def start_scan(self, resume: dict | None = None) -> None:
        if self.worker and self.worker.is_alive():
            return

        if resume is not None:
            # 继续上次扫描：先把存档参数回填到界面控件，再按控件建参数——
            # 否则界面上显示的选项会和实际扫描口径不一致，用户会被误导。
            # （校验放在回填之后：续扫的文件夹来自存档，不是当前输入框）
            self._apply_resume_args(resume.get("args") or {})

        folder = self.folder_var.get().strip().strip('"')
        if not folder or not os.path.isdir(folder):
            if resume is not None:
                messagebox.showwarning(APP_TITLE, "存档指向的文件夹已不存在，无法继续扫描。")
                self._discard_checkpoint()
            else:
                messagebox.showwarning(APP_TITLE, "请先选择一个存在的文件夹。")
            return

        opts = dict(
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
        )

        note = ""
        if resume is not None:
            if opts != (resume.get("args") or {}):
                # 选项与存档不一致：分组是在旧选项下算的，不能沿用（缓存仍有效）
                resume = None
                note = "（选项已与存档不同，按当前选项重扫）"
            else:
                self._hide_resume_bar()

        self.result = None
        self.filter_var.set("")
        self.render()          # 清空树 + 各登记表 + 摘要条，一次做完
        # clear() 只清停止位；暂停位必须一起复位——「暂停中点停止」后闸门
        # 停留在暂停态，下次扫描会在第一个检查点被永久闸住（且按钮文字
        # 已被 finish_controls 重置成「暂停」，状态不一致）
        self.gate.clear()
        self.gate.resume()
        self.btn_start.configure(state="disabled")
        self.btn_stop.configure(state="normal")
        self.btn_pause.configure(state="normal", text="暂停")
        self.progress.config(mode="indeterminate")
        self.progress.start(25)
        self.pct_var.set("")
        self.status_var.set("正在扫描…" + note)

        args = dict(opts,
                    status=lambda msg: self.queue.put(("status", msg)),
                    # 功能一出结果就推一份快照：先显示三同分组，不等后面的抽帧比对
                    partial=lambda snap: self.queue.put(("partial", snap)),
                    stop=self.gate)
        if resume is not None:
            args["resume"] = resume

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
        self.gate.set()
        self.btn_stop.configure(state="disabled")   # 防止重复点击
        self.btn_pause.configure(state="disabled")
        self.status_var.set("正在停止…（当前这一步收尾，通常一两秒内）")

    def toggle_pause(self) -> None:
        """暂停/继续共用同一个按钮：暂停只是把扫描线程闸在检查点上
        （见 ScanGate.wait_if_paused），不取消任何任务，恢复后原样继续。"""
        if self.gate.paused:
            self.gate.resume()
            self.btn_pause.configure(text="暂停")
            if self.worker and self.worker.is_alive():
                self.progress.start(25)
            self.status_var.set("正在扫描…")
        else:
            self.gate.pause()
            self.btn_pause.configure(text="继续")
            self.progress.stop()      # 停跑马灯；保持 indeterminate，恢复时再 start
            self.status_var.set("已暂停（点击「继续」恢复扫描）")

    # ---------------- 断点续扫 ----------------
    def _apply_resume_args(self, a: dict) -> None:
        """把存档参数回填到界面控件。不回填的话，界面上显示的选项会和实际
        扫描口径不一致（比如阈值变了却显示旧值），用户会被误导。"""
        self.folder_var.set(a.get("root", ""))
        self.sub_var.set(bool(a.get("include_sub", True)))
        # min_size 存的是字节；min_kb_var 收 KB（支持小数，_min_size_bytes 会乘 1024）
        self.min_kb_var.set(f"{a.get('min_size', 0) / 1024:g}")
        self.ignore_ext_var.set(bool(a.get("ignore_ext", False)))
        self.dup_var.set(bool(a.get("need_content", True)))
        self.name_var.set(bool(a.get("need_name", True)))
        self.meta_var.set(bool(a.get("need_meta", False)))
        self.meta_fuzzy_var.set(bool(a.get("need_meta_fuzzy", False)))
        self.similar_var.set(bool(a.get("need_similar", False)))
        self.frames_var.set(str(a.get("video_frames", DEFAULT_FRAMES)))
        self.dist_var.set(str(int(a.get("video_threshold", DEFAULT_DIST))))
        self.dtol_var.set(str(int(a.get("video_duration_tol",
                                        DEFAULT_DURATION_TOL) * 100)))
        self.vmin_var.set(str(int(a.get("video_min_seconds", DEFAULT_MIN_SECONDS))))
        self.dense_var.set(bool(a.get("video_contain", False)))
        self.dense_interval_var.set(f"{a.get('video_dense_interval', 2.0):g}")
        code = a.get("video_decode_mode", "auto")
        for text, c in DECODE_MODES:
            if c == code:
                self.decode_var.set(text)
                break

    def _offer_resume(self) -> None:
        """启动时检测未完成的扫描存档，显示「继续/丢弃」横幅。"""
        ckpt = load_checkpoint()
        if not ckpt or not ckpt.get("phases_done"):
            return
        root = (ckpt.get("args") or {}).get("root", "")
        if not root or not os.path.isdir(root):
            clear_checkpoint()      # 存档指向的文件夹没了，留着只会误导
            return
        self._resume_ckpt = ckpt
        names = {"meta": "功能一", "content": "内容查重",
                 "name": "同名分组", "similar": "功能二"}
        phases = "、".join(names.get(p, p) for p in ckpt["phases_done"] if p in names)
        self.resume_label.configure(
            text=f"发现未完成的扫描：{root}（已完成：{phases}，"
                 f"保存于 {ckpt.get('saved_at', '未知时间')}）")
        self.resume_bar.pack(fill="x", padx=8, pady=(0, 6), before=self.opts_frame)

    def _hide_resume_bar(self) -> None:
        self._resume_ckpt = None
        self.resume_bar.pack_forget()

    def _resume_scan(self) -> None:
        ckpt = getattr(self, "_resume_ckpt", None)
        if ckpt:
            self.start_scan(resume=ckpt)

    def _discard_checkpoint(self) -> None:
        clear_checkpoint()
        self._resume_ckpt = None
        self.resume_bar.pack_forget()
        self.status_var.set("已丢弃扫描存档")

    def _on_close(self) -> None:
        """扫描中关窗：先走停止收尾（缓存/检查点落盘）再退，不裸退——
        裸退会让本轮已算出的指纹/哈希/分组白干。"""
        if self.worker and self.worker.is_alive():
            self.stop_scan()
            self._closing = True
            self._close_deadline = time.time() + 20
            self.status_var.set("正在收尾并退出…")
        else:
            self.root.destroy()

    def _poll_queue(self) -> None:
        try:
            while True:
                kind, payload = self.queue.get_nowait()
                try:
                    if kind == "status":
                        # 已请求停止：不再刷新进度数字，否则看起来像“没停下来还在继续”
                        if self.gate.is_set():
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
                        if getattr(self, "_closing", False):
                            self.root.destroy()   # 收尾完成：缓存/检查点已落盘，退出
                    elif kind == "error":
                        self.finish_controls()
                        messagebox.showerror(APP_TITLE, f"扫描出错：\n{payload}")
                        if getattr(self, "_closing", False):
                            self.root.destroy()
                except Exception as exc:      # 单个消息出错不能拖垮轮询
                    self.finish_controls()
                    self.status_var.set(f"处理结果时出错：{type(exc).__name__}: {exc}")
        except queue.Empty:
            pass
        finally:                              # 无论如何都要继续轮询
            if (getattr(self, "_closing", False)
                    and time.time() > getattr(self, "_close_deadline", 0.0)):
                self.root.destroy()           # 收尾超时：不无限等，直接退
            else:
                try:
                    alive = self.root.winfo_exists()
                except tk.TclError:           # 刚被 destroy（关窗收尾路径）
                    alive = False
                if alive:
                    try:
                        self.root.after(100, self._poll_queue)
                    except tk.TclError:
                        # 解释器刚被销毁（关窗收尾路径）：winfo_exists 与
                        # after 之间不会被打断，但 destroy 从回调内部发起时
                        # 窗口路径已失效——安静退出轮询，不刷错误噪音
                        pass

    def finish_controls(self) -> None:
        self.progress.stop()
        # 切回确定模式并归零：跑马灯 stop() 会残留一格绿色，归零后干净
        self.progress.config(mode="determinate", value=0)
        self.pct_var.set("")
        self.btn_start.configure(state="normal")
        self.btn_stop.configure(state="disabled")
        self.btn_pause.configure(state="disabled", text="暂停")
        # 不变式：没有扫描在跑时，闸门不处于暂停态。stop_while_paused 之后
        # _paused 仍是置位的，不在这里清掉，「暂停中点停止 → 再开一次扫描」
        # 会被自己的闸门闸死（start_scan 里也有一道，双保险）
        self.gate.resume()

    def on_result(self, res: ScanResult) -> None:
        self.result = res
        self.render()
        self.finish_controls()
        self.status_var.set("；".join(self._summary_parts(res)))

    def _summary_parts(self, res: ScanResult) -> list:
        parts = [f"共扫描 {res.scanned:,} 个文件，用时 {res.seconds:.1f} 秒"]
        # 读上次结果时界面勾选可能已经改过：优先用结果自带的开关，
        # 否则会把「上次没勾同名」说成「没有发现同名文件」。
        opts = res.options or {}
        need_meta = opts.get("need_meta", self.meta_var.get())
        need_content = opts.get("need_content", self.dup_var.get())
        need_name = opts.get("need_name", self.name_var.get())
        need_similar = (opts.get("need_similar", self.similar_var.get())
                        or opts.get("video_contain", self.dense_var.get()))
        if res.meta_groups:
            n_pending = sum(1 for g in res.meta_groups if g.get("pending"))
            n_id = sum(1 for g in res.meta_groups if g["verified"] == "identical")
            n_df = sum(1 for g in res.meta_groups if g["verified"] == "different")
            n_uc = sum(1 for g in res.meta_groups
                       if g["verified"] == "unchecked" and not g.get("pending"))
            desc = [f"确认相同 {n_id}" if n_id else "",
                    f"不同版本 {n_df}" if n_df else "",
                    f"未校验 {n_uc}" if n_uc else "",
                    (f"{n_pending} 组内容未校验" if res.stopped
                     else f"正在校验 {n_pending} 组内容…") if n_pending else ""]
            desc = " / ".join(x for x in desc if x)
            n_apx = sum(1 for g in res.meta_groups if g.get("approx"))
            parts.append(f"功能一（名字+大小+时长三同）{len(res.meta_groups)} 组"
                         + (f"（含名字近似 {n_apx} 组）" if n_apx else "")
                         + f"（{desc}）")
        elif need_meta and res.phase.startswith("功能一"):
            parts.append(res.phase)
        if res.content_groups:
            dup_files = sum(len(g) for g in res.content_groups)
            parts.append(f"内容重复 {len(res.content_groups)} 组（{dup_files} 个文件）")
            parts.append(f"可清理空间约 {human_size(res.wasted_bytes)}")
        elif need_content:
            parts.append("没有发现内容重复的文件")
        if res.name_groups:
            parts.append(f"同名 {len(res.name_groups)} 组")
        elif need_name:
            parts.append("没有发现同名文件")
        if need_similar:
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
            incomparable = (res.video_stats or {}).get("incomparable") or 0
            if incomparable:
                parts.append(f"有 {incomparable:,} 对候选因解码管线不同未能比较"
                             "（可用「全部用 OpenCV 重扫」）")
        timings = res.timings or {}
        tparts = []
        for key, label in (("walk", "遍历"), ("meta_read", "读容器信息"),
                           ("meta_verify", "三同校验"), ("content", "内容查重"),
                           ("name", "同名"), ("video", "视频检测"),
                           ("cache_write", "写缓存")):
            value = timings.get(key)
            if value:
                tparts.append(f"{label} {value:.1f}s")
        vt = (res.video_stats or {}).get("timings") or {}
        if vt.get("decode"):
            tparts.append(f"抽帧 {vt['decode']:.1f}s"
                          f"（冷 {vt.get('decode_cold', 0.0):.1f}s"
                          f" / 热 {vt.get('decode_warm', 0.0):.1f}s）")
        if vt.get("compare"):
            tparts.append(f"视频比对 {vt['compare']:.1f}s")
        if tparts:
            parts.append("耗时：" + "，".join(tparts))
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
        self._hide_tip()
        sel_paths, sel_groups = self._selection_identity()
        self.tree.delete(*self.tree.get_children())
        self.group_meta.clear()
        self._lazy_nodes.clear()
        self._lazy_paths.clear()
        self._full_path.clear()
        self._group_safe.clear()
        self._note.clear()
        self._zebra = 0
        res = self.result
        if res is None:
            self._update_summary()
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
            total = sum(g["size"] * len(g["paths"]) for g in res.meta_groups)
            sec = self._add_section(
                show_all, "功能一 · 名字+大小+时长 三同", len(res.meta_groups), secs, total,
                "；".join(x for x in (f"名字近似 {n_apx} 组" if n_apx else "",
                                      "≤50MB 自动校验内容") if x))
            groups = sorted(res.meta_groups, key=lambda g: (sgn * g["size"], g["paths"][0]))
            for i, group in enumerate(groups, 1):
                self._insert_meta_group(sec, i, group, lazy=lazy)

        if res.content_groups:
            total = sum(sz for g in res.content_groups for _, sz, _ in g)
            files = sum(len(g) for g in res.content_groups)
            sec = self._add_section(
                show_all, "内容完全相同的重复文件", len(res.content_groups), files, total,
                "BLAKE2b 逐字节校验，每组留一份即可")
            for i, group in enumerate(self._sorted_groups(res.content_groups), 1):
                self._insert_group(sec, "内容重复", i, group, desc, lazy=lazy)

        if res.name_groups:
            files = sum(len(g) for g in res.name_groups)
            total = sum(sz for g in res.name_groups for _, sz, _ in g)
            sec = self._add_section(
                show_all, "文件名相同的文件", len(res.name_groups), files, total,
                "同名文件分散在不同子目录，内容不一定相同")
            for i, group in enumerate(self._sorted_groups(res.name_groups), 1):
                self._insert_group(sec, "同名", i, group, desc, check_identical=True, lazy=lazy)

        if res.video_groups:
            videos = sum(len(g["items"]) for g in res.video_groups)
            total = sum(r["size"] for g in res.video_groups for r in g["items"])
            n_cont = sum(1 for g in res.video_groups if g.get("kind") == "contains")
            head = "功能二 · 视频内容对比" if n_cont else "功能二 · 相同视频 / 不同版本"
            sec = self._add_section(
                show_all, head, len(res.video_groups), videos, total,
                "；".join(x for x in (f"其中合集包含 {n_cont} 组" if n_cont else "",
                                      "感知哈希比对，非逐字节相同") if x))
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
        self._restore_selection(sel_paths, sel_groups)
        self._update_summary()
        if self.filter_var.get().strip():
            self.apply_filter()

    def _bar(self, tag: str):
        """行首语义色条。_bar_imgs 由 _repaint() 建，取不到就返回 None（不带图）。"""
        imgs = getattr(self, "_bar_imgs", None)
        return imgs[BAR_BY_TAG.get(tag, "plain")] if imgs else None

    def _add_section(self, show_all, title, groups, files, total, note) -> str:
        """分区行也落进列网格：组数进「结论」列、体积进大小/字节数列、
        说明进路径列 —— 分区标题不再是一句会被裁切的长文本。"""
        return self.tree.insert(
            "", "end", text=title, image=self._bar("section"),
            values=row_values(verdict=f"{groups} 组", size=human_size(total),
                              bytes_=f"{total:,}", meta=f"{files} 个文件", path=note),
            open=show_all, tags=("section",))

    def _add_file(self, parent, name, *, verdict, size, meta, path, kind, index) -> str:
        """文件行统一入口：斑马纹按全表序号取模（组内取模会跨组错乱成视觉噪声），
        路径只在这里省略一次，完整路径另存 _full_path 供过滤/排序/提示/复制使用。"""
        n = self._zebra
        self._zebra += 1
        child = self.tree.insert(
            parent, "end", text=name,
            values=row_values(verdict=verdict, size=human_size(size), bytes_=f"{size:,}",
                              meta=meta, path=self._path_cell(path)),
            tags=("file" if n % 2 == 0 else "file_alt",),
        )
        self.group_meta[child] = (kind, index, path)
        self._full_path[child] = path
        return child

    def _keeper(self, sized: list) -> str:
        """一组里「该保留的那一个」= 体积最大者，并列时取路径序第一（可复现）。"""
        return sorted(sized, key=lambda ps: (-ps[1], ps[0]))[0][0]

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
        # 结论进「结论」列、长解释进路径列（组行的路径本来就是空的）：
        # 原来这些拼在组标题里，60 多个字符塞进 #0 列，尾部（恰恰是最关键的结论）必被裁掉。
        if kind == "内容重复":
            verdict, vtag, note = V_IDENTICAL, "v_ok", "逐字节校验通过，每组留一份即可"
        elif check_identical:
            sizes = {sz for _, sz, _ in items}
            hashes = {self.result.hash_map.get(p) for p, _, _ in items} if self.result else set()
            if len(sizes) == 1 and None not in hashes and len(hashes) == 1:
                verdict, vtag, note = V_ALSO_SAME, "v_ok", "同名同大小，内容也逐字节相同"
            elif len(sizes) == 1 and any(sz > NAME_HASH_LIMIT for _, sz, _ in items):
                # 只查同名的模式下也走这里：如实说明「没查」，不要让人以为内容不同
                verdict, vtag = V_UNCHECKED, "v_warn"
                note = (f"有文件超过 {human_size(NAME_HASH_LIMIT)}，没做全文比对 —— "
                        "这里只说了同名同大小，没说内容相同")
            else:
                verdict, vtag = V_DIFFERENT, "v_info"
                note = "同名但字节数或内容不同，留哪个得自己看"
        else:
            verdict, vtag, note = "", "v_plain", ""
        node = self.tree.insert(
            parent, "end", text=f"第 {index} 组 · {len(items)} 个文件 · 合计",
            values=row_values(verdict=verdict, size=human_size(total), bytes_=f"{total:,}",
                              meta="大的在前" if desc else "小的在前", path=note),
            image=self._bar(vtag), open=not lazy, tags=(vtag,),
        )
        self.group_meta[node] = (kind, index)
        hardlinks = self._hardlink_paths(items)
        safe = vtag == "v_ok"
        keep = self._keeper([(p, sz) for p, sz, _ in items]) if safe else None
        by_size = sorted(((sz, p) for p, sz, _ in items), key=lambda x: (-x[0], x[1]))
        # 「建议保留」只在最大者严格大于次大者时才标：等大时标谁都是路径序说了算，会误导
        strict_biggest = keep is not None and (len(by_size) < 2 or by_size[0][0] > by_size[1][0])
        self._group_safe[node] = ([p for p, _s, _n in items if p != keep] if safe else [])

        def fill():
            for path, size, name in items:
                if path in hardlinks:
                    mark, extra = V_HARDLINK, "未额外占用空间"
                elif path == keep:
                    mark, extra = (V_KEEP if strict_biggest else ""), ""
                else:
                    mark, extra = (V_SAFE if safe else ""), ""
                self._add_file(node, name, verdict=mark, size=size, meta=extra,
                               path=path, kind=kind, index=index)

        if lazy:
            self._lazy_nodes[node] = fill      # 等用户展开这一组时再插
            self._lazy_paths[node] = {p for p, _s, _n in items}
        else:
            fill()

    def _insert_meta_group(self, parent, index, group, lazy=False):
        """功能一分组：同名 + 同大小 + 同时长；结论与解释拆进各自的列。"""
        paths = group["paths"]
        size, dur = group["size"], group["dur"]
        verdict = {"identical": (V_IDENTICAL, "v_ok", "校验通过，可放心只留一个"),
                   "different": (V_DIFFERENT, "v_info",
                                 "重编码 / 不同版本，需人工取舍"),
                   "unchecked": (V_UNCHECKED, "v_warn",
                                 f"超过 {human_size(NAME_HASH_LIMIT)}，没做全文比对")}[group["verified"]]
        if group["verified"] == "unchecked":
            if group.get("pending"):
                phase = self.result.phase if self.result else ""
                verdict = (V_UNCHECKED, "v_warn",
                           "扫描被停止，内容尚未校验" if "停止" in phase
                           else "正在校验内容…（还没比对完）")
            elif size <= NAME_HASH_LIMIT:
                verdict = (V_UNCHECKED, "v_warn", "内容校验失败，未能确认")
        apx = group.get("approx")
        node = self.tree.insert(
            parent, "end",
            text=f"第 {index} 组 · {len(paths)} 个文件 · 各 {human_size(size)}",
            values=row_values(verdict=verdict[0], size=human_size(size), bytes_=f"{size:,}",
                              meta=f"时长 {mmss(dur)}",
                              path=(f"名字近似（前缀「{apx}」）；" if apx else "")
                                   + verdict[2]),
            image=self._bar(verdict[1]), open=not lazy, tags=(verdict[1],),
        )
        self.group_meta[node] = ("三同", index)
        safe = verdict[1] == "v_ok"
        keep = self._keeper([(p, size) for p in paths]) if safe else None
        self._group_safe[node] = ([p for p in paths if p != keep] if safe else [])

        def fill():
            for path in paths:
                meta = self.result.meta_map.get(path) if self.result else None
                info = f"{meta['w']}×{meta['h']}" if meta and meta.get("w") else ""
                if meta and meta.get("dur"):
                    info += f"　{mmss(meta['dur'])}"
                self._add_file(node, os.path.basename(path),
                               verdict=V_SAFE if (safe and path != keep) else "",
                               size=size, meta=info, path=path, kind="三同", index=index)

        if lazy:
            self._lazy_nodes[node] = fill
            self._lazy_paths[node] = set(paths)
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
        # 结论必须跟「同内容」这个判断一致：功能二的组就是感知上的同一份内容，
        # 只是分辨率/码率/名字不同。写「内容不同」会和左边的「同内容」自相矛盾。
        verdict = V_CONTAIN if kind == "contains" else V_PERCEPTUAL
        note = ("长合集里收录了这些片段，位置见各行「结论」列；感知比对，不是逐字节相同"
                if kind == "contains" else
                "感知哈希判定为同一内容，只是分辨率 / 码率 / 名字不同，不是逐字节相同；"
                "留哪个取决于你要哪个版本")
        total = sum(r["size"] for r in items)
        node = self.tree.insert(
            parent, "end", text=f"第 {index} 组 · {len(items)} 个视频 · {kind_label}",
            values=row_values(verdict=verdict, size=human_size(total),
                              bytes_=f"{total:,}",
                              meta=f"时长约 {mmss(group['dur'])}"
                                   + (f" · 平均相似度 {group['avg_sim']:.1f}%"
                                      if group.get("avg_sim") is not None else ""),
                              path=note),
            image=self._bar("v_info"), open=not lazy, tags=("v_info",),
        )
        self.group_meta[node] = ("相似视频", index)
        # 功能二的组一律不进「一键选中」：同内容 ≠ 可随便删
        self._group_safe[node] = []

        # 反查：某个文件被哪个合集包含、在什么位置
        def location_of(path):
            for (ps, pl), hit in contains.items():
                if ps == path:
                    host = None
                    for r in items:
                        if r["path"] == pl:
                            host = r["name"]
                            break
                    return (f"⊂ 第 {mmss(hit['start'])} 处",
                            f"被「{host or pl}」收录，起于 {mmss(hit['start'])}") if host else (None, None)
            return None, None

        def fill():
            for row in items:
                sim = f"{row['sim']:.1f}%" if row["sim"] is not None else "—"
                relation = row.get("relation", "same")
                loc, loc_note = location_of(row["path"])
                if relation == "container":
                    mark = V_CONTAINER
                elif loc:
                    mark = loc
                elif relation == "contained":
                    mark = V_PART
                elif row is biggest:
                    mark = V_KEEP
                else:
                    mark = ""
                node_id = self._add_file(
                    node, row["name"], verdict=mark, size=row["size"],
                    meta=f"{row['w']}×{row['h']}　{mmss(row['dur'])}　{sim}",
                    path=row["path"], kind="相似视频", index=index)
                if loc_note:
                    self._note[node_id] = loc_note

        if lazy:
            self._lazy_nodes[node] = fill      # 等用户展开这一组时再插
            self._lazy_paths[node] = {row["path"] for row in items}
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

    def _selection_identity(self) -> tuple[set, set]:
        """重绘会清空整棵树：先记下选中的文件路径与组身份，重建后再找回。"""
        paths: set = set()
        groups: set = set()
        for item in self.tree.selection():
            meta = self.group_meta.get(item)
            if meta is None:
                continue
            if len(meta) == 3:
                paths.add(meta[2])
            else:
                groups.add(meta)
        return paths, groups

    def _restore_selection(self, paths: set, groups: set) -> None:
        if not paths and not groups:
            return
        wanted = set(paths)
        for node, fill in list(self._lazy_nodes.items()):
            known = self._lazy_paths.get(node)
            if known and wanted & known:
                self._lazy_nodes.pop(node, None)
                fill()
                self._record_children(node)
                self.tree.item(node, open=True)
        restore = []
        for item, meta in self.group_meta.items():
            if len(meta) == 3:
                if meta[2] in wanted:
                    restore.append(item)
                    wanted.discard(meta[2])
            elif meta in groups:
                restore.append(item)
        if restore:
            self.tree.selection_set(tuple(restore))
            self.tree.see(restore[0])
        self._update_del_count()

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
            total = self.result.scanned
            prune_result(self.result, deleted)
            # scanned 是「上次扫描遍历了多少个」的历史值，删文件不该把它抹成剩余数
            # （离线读上次结果时尤其明显：file 清单没存，prune 会把它算成 0）
            self.result.scanned = total
            self.render()
            # 同步结果存档：下次「读取缓存」不必再对已删文件做一次剔除
            save_last_result(self.result)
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
        """删掉全部「只影响速度」的缓存：视频指纹 + 内容哈希。

        扫描存档（断点续扫的 scan_checkpoint.json）**不是**缓存，不在这里动——
        它是「未完成扫描」的状态，该走横幅上的「丢弃」，语义不同。
        上次扫描结果（last_scan_result.json）也不是缓存，同样保留：
        它回答「上次扫出了什么」，删缓存只影响下次扫描速度。
        """
        paths = [(video_cache_path(), "视频指纹"), (content_cache_path(), "内容哈希")]
        existing: list = []
        total = 0
        for path, _name in paths:
            if os.path.exists(path):
                try:
                    total += os.path.getsize(path)
                except OSError:
                    pass
                existing.append(path)
        if not existing:
            messagebox.showinfo(APP_TITLE, "还没有生成缓存。")
            return
        if not messagebox.askyesno(
                APP_TITLE,
                f"删除缓存（视频指纹 + 内容哈希，共 {human_size(total)}）？\n\n"
                "缓存只用来避免重复抽帧和重复算哈希，删掉不影响任何判定结果，"
                "只是下次扫描要重新解码、重新校验。\n"
                "「上次扫描结果」存档不受影响，仍可点「读取缓存」查看。"):
            return
        failed = []
        for path in existing:
            try:
                os.remove(path)
            except OSError as exc:
                failed.append(f"{os.path.basename(path)}: {exc}")
        if failed:
            messagebox.showerror(APP_TITLE, "部分缓存清空失败：\n" + "\n".join(failed))
            return
        self.status_var.set(f"已清空缓存（释放 {human_size(total)}），"
                            "下次扫描会重新抽帧、重新校验内容")

    # ---------------- 读取缓存（上次扫描结果） ----------------
    def load_cached_result(self, path: str | None = None) -> None:
        """「读取缓存」按钮：把上一次正常完成的扫描结果摊回主表，不重新扫描。

        文件被删/移走不会让整份结果读不出来：存档本身不依赖文件存在，
        last_result_to_scan 逐组容错，显示前再用 prune_missing_files 剔除
        已不存在的个别成员，状态栏如实报告跳过了几个。
        没有结果存档时退回原来的「缓存清单」弹窗（至少能看缓存还在不在）。
        """
        if self.worker and self.worker.is_alive():
            messagebox.showinfo(APP_TITLE,
                                "扫描正在进行，等它结束或先停止后再读取上次结果。")
            return
        self.status_var.set("正在读取上次扫描结果…")
        self.root.config(cursor="watch")
        self.root.update_idletasks()
        try:
            data = load_last_result(path)
            res = last_result_to_scan(data) if data else None
            missing = prune_missing_files(res) if res is not None else []
        finally:
            self.root.config(cursor="")
        if res is None:
            self._no_cached_result(path)
            return
        self.result = res
        self.filter_var.set("")
        self.render()
        parts = self._summary_parts(res)
        parts.insert(0, "已载入上次扫描结果")
        bits = []
        if res.root:
            bits.append(f"文件夹 {res.root}")
        if data.get("saved_at"):
            bits.append(f"保存于 {data['saved_at']}")
        if missing:
            bits.append(f"{len(missing)} 个文件已不存在，已从结果中剔除")
        if bits:
            parts.append("（" + "；".join(bits) + "）")
        self.status_var.set("；".join(parts))

    def _no_cached_result(self, path: str | None) -> None:
        """没有可用的结果存档：说清楚原因，有缓存清单就退回去给它看。"""
        target = path or last_result_path()
        if path is not None:
            messagebox.showinfo(APP_TITLE, "没有可用的上次扫描结果存档。")
            self.status_var.set("没有可用的上次扫描结果")
            return
        if os.path.exists(target):
            reason = "上次结果存档损坏或版本过旧，已忽略。"
        else:
            reason = "还没有保存的上次扫描结果（只有正常跑完的扫描才会保存）。"
        self.status_var.set("没有可用的上次扫描结果")
        if os.path.exists(video_cache_path()) or os.path.exists(content_cache_path()):
            messagebox.showinfo(APP_TITLE, reason +
                                "\n\n先显示现有缓存清单，看看下次扫描还能复用多少。")
            self.show_cache()
        else:
            messagebox.showinfo(APP_TITLE, reason +
                                "\n\n扫描一次并正常完成后，这里就能直接看到上次结果。")

    # ---------------- 缓存清单（缓存内容弹窗） ----------------
    def show_cache(self, video_path: str | None = None,
                   content_path: str | None = None) -> None:
        """「缓存清单」按钮：读两个缓存文件，弹窗展示清单。

        与「清空缓存」配对：一个看、一个删。看的是「下次扫描到底能复用什么」——
        按管线标签分别计数（uni/ff/cv/meta 的指纹互不通用，这是「缓存好像没了」
        的标准排查入口），并逐条标出文件已变动 / 已删除 / 版本过旧的条目。
        纯读，不影响任何扫描行为；参数只为测试可注入，界面调用走默认路径。
        """
        self.status_var.set("正在读取缓存…")
        self.root.config(cursor="watch")
        self.root.update_idletasks()
        try:
            inv = cache_inventory(video_path, content_path)
        finally:
            self.root.config(cursor="")
        self._cache_paths = (video_path, content_path)
        if not (inv["video"]["exists"] or inv["content"]["exists"]):
            messagebox.showinfo(APP_TITLE, "还没有生成缓存。扫描一次后，这里会列出"
                                           "视频指纹与内容哈希缓存的内容。")
            self.status_var.set("还没有生成缓存")
            return
        self._cache_dialog(inv)
        v, c = inv["video"], inv["content"]
        self.status_var.set(f"缓存已读取：视频指纹 {v['entries']} 条"
                            f"（可用 {v['usable']}）· 内容哈希 {c['entries']} 条"
                            f"（可用 {c['usable']}）")

    def _cache_dialog(self, inv: dict) -> None:
        """缓存内容弹窗：顶部两个缓存各自的摘要，中间逐条清单，底部导出/刷新/关闭。"""
        t, fnt = self.t, self.fnt
        old = getattr(self, "_cache_win", None)
        if old is not None:
            try:
                if old.winfo_exists():
                    old.destroy()      # 刷新 = 关旧开新，免得两窗各唱各调
            except tk.TclError:
                pass
        win = tk.Toplevel(self.root)
        self._cache_win = win
        win.title("缓存内容")
        win.configure(bg=t["window"])
        win.transient(self.root)
        win.geometry("1060x640")
        win.minsize(720, 420)

        box = tk.Frame(win, bg=t["window"])
        box.pack(fill="both", expand=True, padx=12, pady=10)

        head = tk.Frame(box, bg=t["window"])
        head.pack(fill="x")
        tk.Label(head, text="缓存内容", font=fnt["ui_b"], bg=t["window"],
                 fg=t["text1"]).pack(side="left")
        tk.Label(head, text="只读展示，不影响任何扫描行为；「有效」= 下次扫描能命中",
                 font=fnt["sm"], bg=t["window"], fg=t["text3"]).pack(
                     side="left", padx=(10, 0))

        summary = tk.Frame(box, bg=t["surface"], highlightbackground=t["border"],
                           highlightthickness=1)
        summary.pack(fill="x", pady=(8, 10))
        for info, name in ((inv["video"], "视频指纹缓存"),
                           (inv["content"], "内容哈希缓存")):
            if not info["exists"]:
                text = f"{name}：尚未生成（{info['path']}）"
            else:
                text = self._cache_summary_text(info, name)
            tk.Label(summary, text=text, justify="left", anchor="w", font=fnt["sm"],
                     bg=t["surface"], fg=t["text1"], padx=10, pady=4,
                     wraplength=980).pack(fill="x")

        cols = ("kind", "file", "tag", "hashes", "size", "mtime", "status")
        tree = ttk.Treeview(box, columns=cols, show="headings", height=20)
        for cid, text, width, anchor in (
                ("kind", "类型", 132, "w"), ("file", "文件", 400, "w"),
                ("tag", "管线标签", 132, "w"), ("hashes", "指纹数", 70, "e"),
                ("size", "大小", 88, "e"), ("mtime", "修改时间", 140, "w"),
                ("status", "状态", 104, "w")):
            tree.heading(cid, text=text, anchor=anchor)
            tree.column(cid, width=width, anchor=anchor, minwidth=48,
                        stretch=(cid == "file"))
        tree.tag_configure("warn", foreground=t["warn"])
        tree.tag_configure("dead", foreground=t["disabled"])
        vsb = ttk.Scrollbar(box, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=vsb.set)
        tree.pack(in_=box, side="left", fill="both", expand=True)
        vsb.pack(side="left", fill="y", padx=(2, 0))
        self._cache_fill_tree(tree, inv)

        foot = tk.Frame(box, bg=t["window"])
        foot.pack(fill="x", pady=(8, 0))
        ttk.Button(foot, text="导出CSV",
                   command=lambda: self._export_cache_csv(inv)).pack(side="left")
        ttk.Button(foot, text="刷新", command=self._refresh_cache_dialog).pack(
            side="left", padx=(6, 0))
        ttk.Button(foot, text="关闭", command=win.destroy).pack(side="right")

    def _cache_summary_text(self, info: dict, name: str) -> str:
        """一个缓存文件的摘要文字：占用 / 条目 / 标签分布 / 状态计数。"""
        parts = [f"{name}：{os.path.basename(info['path'])}",
                 f"占用 {human_size(info['size'])} · {info['entries']} 条"]
        if info["hashes"] is not None:
            parts.append(f"指纹 {info['hashes']} 个")
        if info["tags"]:
            tags = " · ".join(f"{tag or '（无标签）'} {n} 条"
                              for tag, n in sorted(info["tags"].items()))
            parts.append(f"管线标签：{tags}")
        order = (CACHE_STATUS_OK, CACHE_STATUS_CHANGED, CACHE_STATUS_DEAD,
                 CACHE_STATUS_STALE, CACHE_STATUS_PARTIAL, CACHE_STATUS_BADKEY)
        counts = info["counts"]
        states = " · ".join(f"{s} {counts[s]}" for s in order if counts.get(s))
        if states:
            parts.append(f"状态：{states}")
        return "　".join(parts)

    def _cache_fill_tree(self, tree, inv: dict) -> None:
        """把两个缓存的条目灌进表格；视频缓存排在前。状态决定行的颜色。"""
        tree.delete(*tree.get_children())
        for info in (inv["video"], inv["content"]):
            for kind, fpath, tag, n_hash, size, mtime_ns, status in info["rows"]:
                tag_name = ("dead" if status == CACHE_STATUS_DEAD
                            else "warn" if status != CACHE_STATUS_OK else "")
                tree.insert("", "end", values=(
                    kind, fpath, tag, str(n_hash), human_size(size),
                    _fmt_cache_mtime(mtime_ns), status), tags=(tag_name,))

    def _refresh_cache_dialog(self) -> None:
        """弹窗里的「刷新」：重读**同一对**缓存文件后原样重建
        （扫描刚往缓存里写过新条目，不用关窗重开）。"""
        video_path, content_path = getattr(self, "_cache_paths", (None, None))
        self._cache_dialog(cache_inventory(video_path, content_path))

    def _export_cache_csv(self, inv: dict) -> None:
        path = filedialog.asksaveasfilename(
            title="保存缓存清单", defaultextension=".csv",
            initialfile="缓存清单.csv", filetypes=[("CSV 文件", "*.csv")])
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8-sig", newline="") as fh:
                writer = csv.writer(fh)
                writer.writerow(["缓存", "类型", "文件", "管线标签", "指纹数",
                                 "文件大小", "修改时间", "状态"])
                for cname, label in (("video", "视频指纹"), ("content", "内容哈希")):
                    for kind, fpath, tag, n_hash, size, mtime_ns, status \
                            in inv[cname]["rows"]:
                        writer.writerow([label, kind, fpath, tag, n_hash,
                                         human_size(size), _fmt_cache_mtime(mtime_ns),
                                         status])
            self.status_var.set(f"缓存清单已导出：{path}")
        except OSError as exc:
            messagebox.showerror(APP_TITLE, f"保存失败：{exc}")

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
