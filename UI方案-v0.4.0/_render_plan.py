# -*- coding: utf-8 -*-
"""生成 v0.4.0 UI 方案效果图（亮/暗）与「现状 vs 新版」对照图。

只产出图片，不修改 duplicate_finder.py 的任何业务代码。
视觉边界：Tkinter/ttk 无圆角、无阴影、无逐单元格着色，效果图一律用
1px 描边 + 留白 + 字重 + 左侧色条表达层级，保证方案可落地。

修订原则（用户反馈「功能显示少了、参数调整不方便」）：
所有功能开关、6 个参数、5 个工具按钮一律常驻可见，不折叠、不收进「更多」；
降噪只靠重新分组、双列栅格、文案层级与间距统一。B 端优先级：操作效率 > 视觉美观。
"""
from __future__ import annotations

import base64
import html as _html
import pathlib
import subprocess

ROOT = pathlib.Path(__file__).resolve().parent
EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
PROFILE = ROOT / "_edge_profile"

CSS = r"""
*{box-sizing:border-box}
html,body{margin:0;padding:0;width:1320px;height:900px;overflow:hidden}
body{font-family:'Microsoft YaHei UI','Segoe UI',sans-serif;font-size:14px;
  line-height:1.5;color:var(--t1);background:var(--bg);-webkit-font-smoothing:antialiased}
:root{
  --bg:#F4F5F7; --sf:#FFFFFF; --alt:#FAFBFC; --head:#FAFAFA;
  --bd:#E5E8ED; --bds:#C9D0DA; --dis:#F5F5F5; --btnface:#EFF1F4;
  --t1:#1F2329; --t2:#4B5563; --t3:#6B7482; --td:#B0B7C3;
  --pri:#2563EB; --onpri:#FFFFFF;
  --ok:#15803D; --okbg:#ECFDF5; --info:#1D4ED8; --infobg:#EFF6FF;
  --warn:#B45309; --warnbg:#FFFBEB; --dan:#DC2626; --danbg:#FEF2F2;
  --sel:#DBEAFE; --hit:#FEF3C7; --zebra:#FAFBFC;
}
body.dark{
  --bg:#0F1115; --sf:#171A21; --alt:#1C2028; --head:#1C2028;
  --bd:#2A2F3A; --bds:#6B7482; --dis:#1C2028; --btnface:#242A35;
  --t1:#E6EAF2; --t2:#A7B0C0; --t3:#8A94A6; --td:#7A8393;
  --pri:#2563EB; --onpri:#FFFFFF;
  --ok:#4ADE80; --okbg:#16241C; --info:#7FA9F5; --infobg:#16202E;
  --warn:#FBBF24; --warnbg:#2A2109; --dan:#F87171; --danbg:#2A1416;
  --sel:#1E3A5F; --hit:#4A3A0F; --zebra:#1A1E26;
}
.num{font-variant-numeric:tabular-nums}
.win{display:flex;flex-direction:column;width:1320px;height:900px;background:var(--bg)}

/* ---- 窗口标题栏（系统 DWM 绘制，此处仅示意） ---- */
.titlebar{height:32px;flex:none;display:flex;align-items:center;background:var(--alt);
  border-bottom:1px solid var(--bd);padding:0 0 0 16px}
.titlebar .app{font-size:12px;color:var(--t2)}
.titlebar .ver{font-size:12px;color:var(--t3);margin-left:8px}
.winbtns{margin-left:auto;display:flex;height:32px}
.winbtns i{width:44px;display:flex;align-items:center;justify-content:center;
  font-style:normal;font-size:12px;color:var(--t2)}

/* ---- 页头：H1 + 副标题 + 全局外观（从操作区移出） ---- */
.pagehead{height:64px;flex:none;display:flex;align-items:center;padding:0 24px;
  border-bottom:1px solid var(--bd)}
.pagehead h1{margin:0;font-size:20px;font-weight:600;line-height:1.4;color:var(--t1)}
.pagehead .sub{margin:2px 0 0;font-size:12px;color:var(--t3)}
.headright{margin-left:auto;display:flex;align-items:center;gap:8px}
.field-lab{font-size:12px;color:var(--t3);white-space:nowrap}
.sel{height:32px;min-width:96px;padding:0 10px;display:inline-flex;align-items:center;
  justify-content:space-between;gap:12px;background:var(--sf);color:var(--t1);
  border:1px solid var(--bds);font-size:14px}
.sel .arw{color:var(--t3);font-size:11px}
.tag{display:inline-flex;align-items:center;height:22px;padding:0 8px;font-size:12px;
  border:1px solid var(--bd);color:var(--t3);background:var(--alt)}
.linkbtn{height:32px;padding:0 4px;border:0;background:transparent;color:var(--pri);
  font-size:14px;font-family:inherit;cursor:default}

/* ---- 通用按钮层级 ---- */
.btn{height:32px;padding:0 14px;display:inline-flex;align-items:center;justify-content:center;
  gap:6px;font-family:inherit;font-size:14px;white-space:nowrap;border:1px solid var(--bds);
  background:var(--sf);color:var(--t1);cursor:default}
.btn.pri{background:var(--pri);border-color:var(--pri);color:var(--onpri);font-weight:500}
.btn.danger{background:var(--sf);border-color:var(--dan);color:var(--dan)}
.btn.disabled{background:var(--dis);border-color:var(--bds);color:var(--td)}
.vsep{width:1px;height:20px;background:var(--bd);flex:none}

/* ---- 扫描操作条 ---- */
.scanbar{height:56px;flex:none;display:flex;align-items:center;gap:8px;padding:0 24px 0}
.scanbar .lab{font-size:14px;color:var(--t2);white-space:nowrap;margin-right:4px}
.path{flex:1;height:32px;min-width:0;display:flex;align-items:center;padding:0 10px;
  background:var(--sf);border:1px solid var(--bds);font-size:14px;color:var(--t1);
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}

/* ---- 选项卡区 ---- */
.cards{height:248px;flex:none;display:grid;grid-template-columns:1fr 1.45fr 1.35fr;
  gap:16px;padding:0 24px}
.card{background:var(--sf);border:1px solid var(--bd);padding:14px 16px;
  display:flex;flex-direction:column;min-height:0}
.card h2{margin:0 0 12px;display:flex;align-items:center;gap:8px;
  font-size:16px;font-weight:500;color:var(--t1)}
.card h2::before{content:"";width:3px;height:14px;background:var(--pri);display:block;flex:none}
.card .more{margin-left:auto;font-size:12px;color:var(--t3);font-weight:400}
.chk{display:flex;align-items:center;gap:8px;font-size:14px;color:var(--t1);
  height:26px;flex:none}
.chk .box{width:16px;height:16px;flex:none;display:flex;align-items:center;
  justify-content:center;border:1px solid var(--bds);background:var(--sf);
  font-size:11px;line-height:1;color:transparent}
.chk.on .box{background:var(--pri);border-color:var(--pri);color:#fff}
.chk.indent{margin-left:24px}
.hint{margin:0 0 0 24px;font-size:12px;color:var(--t3);line-height:1.4}
.rule{height:1px;background:var(--bd);margin:6px 0;flex:none}
.inline{display:flex;align-items:center;gap:8px;margin-top:8px;font-size:12px;color:var(--t3)}
.inline .ipt{height:30px;width:72px;display:flex;align-items:center;justify-content:center;
  border:1px solid var(--bds);background:var(--sf);color:var(--t1);font-size:14px}

/* ---- 参数区：双列栅格，6 个参数全部常驻、可直接调 ---- */
.pgroup{display:flex;align-items:center;gap:8px;font-size:12px;color:var(--t2);
  font-weight:500;margin:0 0 4px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.pgroup .gsub{font-weight:400;color:var(--t3);overflow:hidden;text-overflow:ellipsis}
.pgrid{display:grid;grid-template-columns:1fr 1fr;gap:4px 12px;margin-bottom:2px}
.pitem{display:flex;align-items:center;gap:6px;height:30px;min-width:0;flex:none}
.pitem .plab{font-size:12px;color:var(--t2);white-space:nowrap;overflow:hidden;
  text-overflow:ellipsis;flex:1;min-width:0}
/* Spinbox：数值区与箭头列分区；实心三角顶到上下边框、中间一条分隔线 */
.spin{width:76px;height:30px;flex:none;display:flex;align-items:stretch;
  border:1px solid var(--bds);background:var(--sf);font-size:13px;color:var(--t1)}
.spin .val{flex:1;min-width:0;display:flex;align-items:center;justify-content:center;
  font-variant-numeric:tabular-nums}
.spin .arrows{width:20px;flex:none;display:flex;flex-direction:column;
  border-left:1px solid var(--bds);background:var(--btnface)}
.spin .arrows i{flex:1;display:flex;align-items:center;justify-content:center;
  font-style:normal;min-height:0}
.spin .arrows i:first-child{border-bottom:1px solid var(--bd)}
.spin .arrows i::before{content:"";display:block;width:0;height:0;
  border-left:5px solid transparent;border-right:5px solid transparent}
.spin .arrows i.up::before{border-bottom:6px solid var(--t2)}
.spin .arrows i.down::before{border-top:6px solid var(--t2)}
.combo{width:112px;height:30px;flex:none;display:flex;align-items:stretch;
  border:1px solid var(--bds);background:var(--sf);font-size:12px;color:var(--t1)}
.combo .cval{flex:1;min-width:0;display:flex;align-items:center;padding:0 6px;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.combo .carw{width:20px;flex:none;display:flex;align-items:center;justify-content:center;
  border-left:1px solid var(--bds);background:var(--btnface)}
.combo .carw::before{content:"";display:block;width:0;height:0;
  border-left:5px solid transparent;border-right:5px solid transparent;
  border-top:6px solid var(--t2)}
.foot-ok{color:var(--ok);font-size:12px;margin-top:4px;white-space:nowrap;
  overflow:hidden;text-overflow:ellipsis}

/* ---- KPI 概览区 ---- */
.kpi{height:104px;flex:none;display:grid;grid-template-columns:1fr 1fr 1.15fr 1.95fr;
  gap:16px;padding:0 24px 0}
.kcard{background:var(--sf);border:1px solid var(--bd);padding:12px 16px;
  display:flex;flex-direction:column;justify-content:center;min-width:0}
.kcard .kt{font-size:12px;color:var(--t3);display:flex;align-items:center;gap:6px}
.kcard .kv{font-size:28px;font-weight:600;line-height:1.3;color:var(--t1);margin-top:2px}
.kcard .kv small{font-size:14px;font-weight:400;color:var(--t2);margin-left:4px}
.kcard .kn{font-size:12px;color:var(--t3);white-space:nowrap;overflow:hidden;
  text-overflow:ellipsis;margin-top:2px}
.dot{width:6px;height:6px;border-radius:50%;background:currentColor;display:inline-block}
.act{background:var(--sf);border:1px solid var(--bd);padding:10px 16px;
  display:flex;flex-direction:column;justify-content:center;gap:8px;min-width:0}
.act .state{font-size:12px;color:var(--t2);white-space:nowrap;overflow:hidden;
  text-overflow:ellipsis}
.act .btns{display:flex;justify-content:flex-end;gap:8px}

/* ---- 结果工具条：5 个按钮全部常驻 ---- */
.resultbar{height:44px;flex:none;display:flex;align-items:center;gap:8px;padding:0 24px}
.resultbar .search{width:240px;height:32px;display:flex;align-items:center;padding:0 10px;
  background:var(--sf);border:1px solid var(--bds);font-size:14px;color:var(--t3);
  white-space:nowrap;overflow:hidden}
.resultbar .search span{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.resultbar .count{margin-left:4px;font-size:12px;color:var(--t3)}
.resultbar .right{margin-left:auto;display:flex;align-items:center;gap:6px}
.resultbar .right .btn{padding:0 10px}

/* ---- 结果表 ---- */
.tablewrap{flex:1;min-height:0;margin:0 24px;background:var(--sf);
  border:1px solid var(--bd);display:flex;flex-direction:column}
.grid{display:grid;grid-template-columns:280px 168px 96px 112px 200px 1fr;
  align-items:center;min-width:0}
.thead{height:40px;flex:none;background:var(--head);border-bottom:1px solid var(--bd);
  font-size:14px;font-weight:500;color:var(--t2)}
.thead .c{padding:0 12px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.tbody{flex:1;overflow:hidden}
.row{height:30px;border-bottom:1px solid var(--bd);font-size:14px;color:var(--t1)}
.row .c{padding:0 12px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;
  height:30px;display:flex;align-items:center;min-width:0}
.row .c.r{justify-content:flex-end;font-variant-numeric:tabular-nums}
.row .c.name{border-left:3px solid transparent;padding-left:9px}
.row.section{background:var(--head);font-weight:500}
.row.section .c.name{border-left-color:var(--pri);color:var(--t1)}
.row.g-ok{background:var(--okbg)}
.row.g-ok .c.name{border-left-color:var(--ok);font-weight:500}
.row.g-ok .c.verdict{color:var(--ok);font-weight:500}
.row.g-info{background:var(--infobg)}
.row.g-info .c.name{border-left-color:var(--info);font-weight:500}
.row.g-info .c.verdict{color:var(--info);font-weight:500}
.row.file{background:var(--sf)}
.row.file.zebra{background:var(--zebra)}
.row.file .c.verdict{color:var(--ok)}
.row.file .c.path{color:var(--t2)}
.row.sel{background:var(--sel)}
.row.sel .c.name{border-left-color:var(--pri)}
.indent1{padding-left:20px !important}
.indent2{padding-left:36px !important}

/* ---- 状态栏 ---- */
.statusbar{height:40px;flex:none;display:flex;align-items:center;gap:8px;padding:0 24px;
  border-top:1px solid var(--bd);font-size:12px;color:var(--t2)}
.statusbar .st{display:flex;align-items:center;gap:8px;white-space:nowrap;overflow:hidden;
  text-overflow:ellipsis}
.statusbar .st b{font-weight:500;color:var(--ok)}
.statusbar .right{margin-left:auto;display:flex;align-items:center;gap:10px}
.prog{width:220px;height:6px;background:var(--dis);border:1px solid var(--bd)}
.prog i{display:block;height:100%;width:100%;background:var(--pri)}
.pct{font-size:12px;color:var(--t2);width:36px;text-align:right}
"""


def chk(on: bool, text: str, indent: bool = False) -> str:
    cls = "chk on" if on else "chk"
    if indent:
        cls += " indent"
    return (f'<div class="{cls}"><span class="box">✓</span>'
            f'<span>{_html.escape(text)}</span></div>')


def spin(label: str, value: str) -> str:
    """数值参数：标签 + 带上下箭头的 Spinbox（可直接点、可直接改）。"""
    return (f'<div class="pitem"><span class="plab" title="{_html.escape(label)}">'
            f'{_html.escape(label)}</span>'
            f'<span class="spin"><span class="val">{_html.escape(value)}</span>'
            f'<span class="arrows"><i class="up"></i><i class="down"></i></span>'
            f'</span></div>')


def combo(label: str, value: str) -> str:
    return (f'<div class="pitem"><span class="plab">{_html.escape(label)}</span>'
            f'<span class="combo"><span class="cval">{_html.escape(value)}</span>'
            f'<span class="carw"></span></span></div>')


# 列：名称 / 结论 / 大小 / 字节数 / 分辨率·时长·相似度 / 完整路径
ROWS = [
    ("section", "▾ 功能一 · 名字+大小+时长「三同」", "1 组", "2.24 MB", "2,348,298",
     "2 个文件", "名字近似 1 组；≤50MB 自动校验内容"),
    ("g-ok", "▾ 第 1 组 · 2 个文件 · 各 1.12 MB", "✓ 逐字节相同", "1.12 MB", "1,174,149",
     "时长 00:20", "BLAKE2b 校验通过，每组留一份即可"),
    ("file", "旅行日记_1080p.mp4", "", "1.12 MB", "1,174,149", "1280×720  00:20",
     "D:\\…\\示例-相似视频\\旅行日记_1080p.mp4"),
    ("file sel", "旅行日记_1080p_副本.mp4", "✓ 可安全删除", "1.12 MB", "1,174,149",
     "1280×720  00:20", "D:\\…\\示例-相似视频\\旅行日记_1080p_副本.mp4"),
    ("section", "▾ 内容完全相同的重复文件", "1 组", "2.24 MB", "2,348,298",
     "2 个文件", "BLAKE2b 逐字节校验，每组留一份即可"),
    ("g-ok", "▾ 第 1 组 · 2 个文件 · 合计", "✓ 逐字节相同", "2.24 MB", "2,348,298",
     "大的在前", "逐字节校验通过，可放心只留一个"),
    ("section", "▾ 功能二 · 相同视频 / 不同版本", "1 组", "3.19 MB", "3,346,301",
     "4 个文件", "感知哈希比对，非逐字节相同"),
    ("g-info", "▾ 第 1 组 · 4 个视频 · 同内容", "≈ 同内容·不同版本", "3.19 MB", "3,346,301",
     "00:20 · 平均相似度 99.3%", "感知哈希判定同一内容，只是分辨率 / 码率不同"),
    ("file", "旅行日记_1080p.mp4", "", "1.12 MB", "1,174,149",
     "1280×720  00:20  99.3%", "D:\\…\\示例-相似视频\\旅行日记_1080p.mp4"),
]


def table_rows() -> str:
    out = []
    for i, (kind, *cells) in enumerate(ROWS):
        if kind == "file sel":
            cls, depth = "row file sel", 2
        elif kind == "file":
            cls, depth = "row file" + (" zebra" if i % 2 else ""), 2
        elif kind == "g-ok":
            cls, depth = "row g-ok", 1
        elif kind == "g-info":
            cls, depth = "row g-info", 1
        else:
            cls, depth = "row section", 0
        c = [_html.escape(str(x)) for x in cells]
        ncls = "c name" + (f" indent{depth}" if depth else "")
        out.append(
            f'<div class="{cls} grid">'
            f'<div class="{ncls}">{c[0]}</div>'
            f'<div class="c verdict">{c[1]}</div>'
            f'<div class="c r">{c[2]}</div>'
            f'<div class="c r">{c[3]}</div>'
            f'<div class="c">{c[4]}</div>'
            f'<div class="c path">{c[5]}</div>'
            f'</div>')
    return "\n".join(out)


def page(dark: bool) -> str:
    body = f"""
<div class="win">
  <div class="titlebar">
    <span class="app">视频重复对比工具</span><span class="ver">v0.4.0</span>
    <div class="winbtns"><i>—</i><i>□</i><i>×</i></div>
  </div>

  <div class="pagehead">
    <div>
      <h1>重复文件查找</h1>
      <div class="sub">比对视频与文件，标出可安全清理的副本 · 未校验的结论会如实标注</div>
    </div>
    <div class="headright">
      <span class="tag">修订版 · 待审核</span>
      <span class="field-lab">密度</span><span class="sel">标准<span class="arw">▾</span></span>
      <span class="field-lab">主题</span><span class="sel">跟随系统<span class="arw">▾</span></span>
      <button class="linkbtn">? 使用帮助</button>
    </div>
  </div>

  <div class="scanbar">
    <span class="lab">扫描目录</span>
    <span class="path">D:\\AI-Data\\dsh工作区\\重复文件查找工具\\示例-相似视频（可删除）</span>
    <button class="btn">选择文件夹…</button>
    <span class="vsep"></span>
    <button class="btn pri">开始扫描</button>
    <button class="btn disabled">暂停</button>
    <button class="btn disabled">停止</button>
  </div>

  <div class="cards">
    <div class="card">
      <h2>扫描范围</h2>
      {chk(True, '内容相同（重复文件，所有类型）')}
      {chk(True, '文件名相同（所有类型）')}
      {chk(True, '包含子文件夹')}
      {chk(True, '忽略空文件')}
      {chk(False, '同名比较忽略扩展名')}
      <div class="inline">最小文件(KB)<span class="ipt num">0</span></div>
    </div>

    <div class="card">
      <h2>视频比对<span class="more">功能一 / 功能二</span></h2>
      {chk(True, '功能一：名字+大小+时长 三同（只读容器，秒级先显示）')}
      {chk(False, '允许名字差一点（前缀相同，如 cumkey / cumkeysfm）', indent=True)}
      <div class="hint">仍要求同大小 + 同时长；组内 ≤50MB 自动校验内容，超限标注「未校验」</div>
      <div class="rule"></div>
      {chk(True, '功能二：视频内容对比（揪出相同视频 / 不同版本）')}
      {chk(False, '含合集收录（从长合集里揪小视频，较慢）', indent=True)}
      <div class="hint">抽帧感知比对，非逐字节相同；相似度与包含位置都写进结果</div>
    </div>

    <div class="card">
      <h2>比对参数<span class="more">6 项常驻 · ▲▼ 可直接微调</span></h2>
      <div class="pgroup">整片比对 <span class="gsub">范围：抽帧 4~48 · 距离 0~32 · 容差 1~50%</span></div>
      <div class="pgrid">
        {spin('抽帧数', '12')}
        {spin('汉明距离 ≤', '10')}
        {spin('时长容差 %', '10')}
        {spin('跳过短于(秒)', '3')}
      </div>
      <div class="rule"></div>
      <div class="pgroup">合集收录 <span class="gsub">勾选「含合集收录」后生效</span></div>
      <div class="pgrid">
        {spin('抽帧间隔(秒)', '2')}
        {combo('逐帧解码', '自动（推荐）')}
      </div>
      <div class="foot-ok">✓ 已找到 ffmpeg.exe · 自动：中位数 ≥25MB 走顺序解码，重码流交给显卡</div>
    </div>
  </div>

  <div class="kpi">
    <div class="kcard">
      <div class="kt"><span class="dot"></span>可释放</div>
      <div class="kv num">1.12<small>MB</small></div>
      <div class="kn">仅「内容完全相同」组留一份后多出的体积</div>
    </div>
    <div class="kcard">
      <div class="kt"><span class="dot"></span>结果组</div>
      <div class="kv num">3</div>
      <div class="kn">四个功能合计的分组总数</div>
    </div>
    <div class="kcard">
      <div class="kt"><span class="dot"></span>待确认组（功能一）</div>
      <div class="kv num">0</div>
      <div class="kn">未校验 / 内容不同，需人工判断，不可只留一个</div>
    </div>
    <div class="act">
      <div class="state">已选 1 个文件 · 1.12 MB · Delete 或右侧按钮即作用于这些</div>
      <div class="btns">
        <button class="btn">选中可安全删除的副本</button>
        <button class="btn danger">移入回收站 (1)</button>
      </div>
    </div>
  </div>

  <div class="resultbar">
    <span class="search"><span>结果内查找（文件名 / 路径）</span></span>
    <span class="sel" style="min-width:150px">大小降序（大 → 小）<span class="arw">▾</span></span>
    <span class="count">共 3 组 · 12 个文件</span>
    <div class="right">
      <button class="btn">导出报告(CSV)</button>
      <button class="btn">复制结果</button>
      <span class="vsep"></span>
      <button class="btn">读取缓存</button>
      <button class="btn">缓存清单</button>
      <button class="btn">清空缓存</button>
    </div>
  </div>

  <div class="tablewrap">
    <div class="thead grid">
      <div class="c">文件 / 分组</div><div class="c">结论</div>
      <div class="c r">大小</div><div class="c r">字节数</div>
      <div class="c">分辨率 · 时长 · 相似度</div><div class="c">完整路径</div>
    </div>
    <div class="tbody">{table_rows()}</div>
  </div>

  <div class="statusbar">
    <div class="st"><span class="dot" style="color:var(--ok)"></span>
      <b>扫描完成</b> · 共扫描 5 个文件，用时 0.3 秒 · 功能一 1 组 · 内容重复 1 组 · 相似视频 1 组
    </div>
    <div class="right">
      <span class="prog"><i></i></span><span class="pct num">100%</span>
    </div>
  </div>
</div>
"""
    return (f'<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            f'<style>{CSS}</style></head>'
            f'<body class="{"dark" if dark else ""}">{body}</body></html>')


def shot(html_name: str, png_name: str, w: int = 1320, h: int = 900) -> None:
    out = ROOT / png_name
    if out.exists():
        out.unlink()
    cmd = [EDGE, "--headless=new", "--disable-gpu", "--no-first-run",
           "--no-default-browser-check", "--hide-scrollbars",
           "--force-device-scale-factor=1", f"--window-size={w},{h}",
           f"--user-data-dir={PROFILE}", f"--screenshot={out}",
           (ROOT / html_name).as_uri()]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    size = out.stat().st_size if out.exists() else 0
    print(f"  {png_name}: {'OK' if size > 10000 else 'FAIL'} ({size} bytes)")
    if not size:
        print((r.stderr or r.stdout)[-600:])


def compare_html() -> str:
    old = ROOT.parent / ".workbuddy" / "ui_main.png"
    new = ROOT / "方案A-主界面-亮色.png"
    b64_old = base64.b64encode(old.read_bytes()).decode()
    b64_new = base64.b64encode(new.read_bytes()).decode()
    items = [
        ("01", "页头", "无页面标题，功能靠猜", "补 H1 + 一句副标题；主题/密度移到页头，与扫描动作分离"),
        ("02", "扫描操作条", "10 个控件挤一行，路径框被压窄，暂停按钮易被挤出",
         "路径 flex 占满剩余宽度，主按钮唯一；暂停/停止固定位，不再被挤"),
        ("03", "比对参数", "5 个 Spinbox + 1 个下拉纵向平铺；箭头细小内缩，不易看清也难点",
         "6 个参数一个不删，改双列分组；箭头列加宽至 20px、实心三角顶到上下边框、中间加分隔线"),
        ("04", "功能说明", "功能一/二的判定口径挤在长标题里，容易被裁",
         "长标题保留，口径说明独立成行；「未校验」等诚实标注一条不丢"),
        ("05", "KPI 概览", "三组数字挤在 40px 条里，最重要的「可释放」只有 14pt",
         "独立概览卡，28px 大数字作全页唯一视觉焦点，口径写明在卡内"),
        ("06", "状态色", "组行整行高饱和绿/蓝，整行文字被染色，视觉噪声大",
         "改极浅语义底 + 左侧 3px 色条 + 符号双编码，主色覆盖率 <5%"),
        ("07", "按钮层级", "5 个平铺按钮同一权重；「移入回收站」红填充过于抢眼",
         "5 个按钮全部保留，按语义分组 + 竖线；危险动作改红描边"),
        ("08", "底部", "两行超长 9pt 灰字，把帮助文档塞进状态栏；进度条孤立",
         "状态栏一行 12px + 语义点；帮助内容不删，收进页头「? 使用帮助」"),
    ]
    cards = "\n".join(
        f'<div class="item"><div class="no">{n}</div><div class="body">'
        f'<div class="area">{a}</div>'
        f'<div class="old">现状：{o}</div>'
        f'<div class="new">新版：{v}</div></div></div>'
        for n, a, o, v in items)
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<style>
*{{box-sizing:border-box}}
html,body{{margin:0;padding:0;width:1440px;height:1035px;overflow:hidden;
  font-family:'Microsoft YaHei UI','Segoe UI',sans-serif;background:#F4F5F7;color:#1F2329}}
.wrap{{padding:24px 32px}}
h1{{margin:0;font-size:24px;font-weight:600}}
.sub{{font-size:12px;color:#6B7482;margin-top:4px}}
.assure{{margin-top:12px;padding:8px 12px;background:#ECFDF5;border:1px solid #15803D;
  color:#15803D;font-size:13px}}
.panes{{display:grid;grid-template-columns:1fr 1fr;gap:24px;margin-top:14px}}
.pane{{background:#fff;border:1px solid #E5E8ED;padding:12px}}
.pane .tt{{font-size:14px;font-weight:500;margin-bottom:8px;display:flex;align-items:center;gap:8px}}
.pane .tt .badge{{font-size:12px;font-weight:400;color:#6B7482;border:1px solid #D9D9D9;padding:1px 6px}}
.pane img{{width:100%;height:auto;display:block;border:1px solid #E5E8ED}}
.list{{display:grid;grid-template-columns:1fr 1fr;gap:8px 24px;margin-top:14px}}
.item{{display:flex;gap:10px;background:#fff;border:1px solid #E5E8ED;padding:9px 12px;
  min-height:72px}}
.no{{font-size:14px;font-weight:600;color:#2563EB;width:22px;flex:none}}
.body{{min-width:0;font-size:12px;line-height:1.5}}
.area{{font-size:14px;font-weight:500;margin-bottom:2px}}
.old{{color:#B45309}}
.new{{color:#15803D}}
</style></head><body><div class="wrap">
<h1>v0.3.1 现状 → v0.4.0 修订版 · 变更对照</h1>
<div class="sub">左为当前真实界面截图（2026-10-17，当时还没有「暂停」按钮），右为修订版效果图 · 按 Tkinter 能力上限绘制：无圆角、无阴影、无逐单元格着色</div>
<div class="assure">修订说明：功能与参数<b>一个未删</b> —— 5 个扫描勾选项、6 个比对参数、5 个工具按钮全部常驻可见；上一版「高级参数折叠 / 更多」已撤销，降噪只靠分组与双列栅格；数值控件的 ▲▼ 已放大、贴合上下边框并加中间分隔线。</div>
<div class="panes">
  <div class="pane"><div class="tt">现状 <span class="badge">v0.3.1 · 真实截图</span></div>
    <img src="data:image/png;base64,{b64_old}"></div>
  <div class="pane"><div class="tt">修订版 <span class="badge">v0.4.0 · 修订版，待审核</span></div>
    <img src="data:image/png;base64,{b64_new}"></div>
</div>
<div class="list">{cards}</div>
</div></body></html>"""


def main() -> None:
    (ROOT / "方案A-亮色.html").write_text(page(False), encoding="utf-8")
    (ROOT / "方案A-暗色.html").write_text(page(True), encoding="utf-8")
    print("生成效果图：")
    shot("方案A-亮色.html", "方案A-主界面-亮色.png")
    shot("方案A-暗色.html", "方案A-主界面-暗色.png")
    (ROOT / "方案对比.html").write_text(compare_html(), encoding="utf-8")
    print("生成对照图：")
    shot("方案对比.html", "方案对比-现状vs新版.png", 1440, 1035)


if __name__ == "__main__":
    main()
