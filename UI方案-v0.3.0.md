# UI 方案 v0.3.0 · Tkinter 设计系统重做

> 状态：**已实现（P1–P5 全部落地），回归 63 项全绿**。见文末「八、实施结果与方案偏差」。
> 技术路线：留在 Tkinter + 零第三方依赖；亮/暗双主题 + 跟随系统；重点重做**结果表的可读性与密度**。
> 基线：v0.2.2（d0f4561）。所有结论经过本机实测，非纸面推断。

---

## 〇、先划边界：Tkinter 能做到什么、做不到什么

这套方案的视觉语言由**能力上限**倒推，不是先画效果图再想办法。以下三条在本机
（Python 3.x / Tk 8.6 / Windows 11）实测确认：

| 结论 | 实测证据 | 对方案的影响 |
|---|---|---|
| **Treeview 不支持逐单元格颜色** | `tag_configure("t", foreground=(("#0","#15803D"),…))` 与 `tk.call` 三种写法全部 `unknown color name` | 徽标不能做成单元格内的彩色胶囊。改为：**整行 tag 上色 + 符号/文字双编码**，且结论只出现在**组行**上（组行整行上色是合法的） |
| **`vista` 主题忽略自定义配色** | 只有 `clam`/`alt`/`default` 接受 `background/fieldbackground/bordercolor/lightcolor/darkcolor/troughcolor/focuscolor/rowheight` | 主题基底必须从 `vista` 换成 **`clam`**，这是整套方案的地基。换基底是全局视觉变化，需截图逐屏复核 |
| **无圆角、无阴影、无渐变** | Tk 控件树没有这些原语 | 视觉语言定为 **瑞士平面 / 工程仪表**：层级靠 1px 描边、留白、字重、左侧色条。**不硬凹 macOS/Web 风**，否则实现端必然失真 |

已确认可用的能力（都属标准库，不破「零依赖」红线）：

- `style.layout()` 可自由重写 → 去掉 clam 的 3D 凹凸，做真正的扁平控件；
- `ctypes` + `dwmapi.DwmSetWindowAttribute` 存在 → **深色标题栏**可接；
- `winreg` 读到 `AppsUseLightTheme = 1` → **跟随系统主题**可接；
- Windows 自带 **Segoe Fluent Icons / Segoe MDL2 Assets** 图标字体 → 零依赖拿到矢量图标（不是 emoji）。

---

## 一、设计语言：工程仪表（Instrument Panel）

对标对象不是 Web App，而是 **Everything、WizTree、Raycast、JetBrains 工具窗口** 这一类
高密度桌面工具。四条主张：

1. **数据优先**：界面 80% 是结果表，装饰性元素一律砍掉。
2. **网格即秩序**：所有数值列右对齐 + 等宽数字，纵向可直接比较；组行也遵守同一套列网格
   （现在组标题是一句长文本，破坏了对齐）。
3. **颜色只表达语义**：蓝=选中、绿=可放心删、琥珀=未确认、红=危险。灰色只做层级不做信息。
4. **状态永远可见**：扫描阶段、进度、可释放空间、当前过滤条件，四处都必须在 1 秒内被读到。

---

## 二、Token 层（对比度已逐条实算）

新增一个内联模块（约 120 行，放在 `duplicate_finder.py` 顶部常量区，不新建文件以守住单文件红线）：
`LIGHT` / `DARK` 两套 dict + `apply_theme(style, root, mode)`。

### 2.1 色彩 · 亮色

| Token | 值 | 用途 | 实测对比度 |
|---|---|---|---|
| `window` | `#F4F5F7` | 应用底色 | — |
| `surface` | `#FFFFFF` | 卡片 / 表格 | text1 = **17.74:1** |
| `surfaceAlt` | `#FAFBFC` | 表头 / 工具条 | text2 = 7.4:1 |
| `field` | `#FFFFFF` | 输入框底 | — |
| `border` | `#E2E5EA` | 卡片描边、分隔线（装饰性） | — |
| `borderStrong` | `#8A94A3` | **控件描边**（需满足 WCAG 1.4.11 ≥3:1） | **3.07:1** ✓ |
| `text1` | `#111827` | 主文本、数值 | 17.74:1 AAA |
| `text2` | `#4B5563` | 次要文本 | 7.56:1 AAA |
| `text3` | `#5F6B7C` | 弱化说明（原 `#6B7280` 在 `#F4F5F7` 上只有 **4.43:1，不达标**，已改） | 5.41:1 / 底色上 4.96:1 ✓ |
| `accent` | `#2563EB` | 主按钮底 | 白字 **5.17:1** ✓ |
| `accentHover` | `#1D4ED8` | 主按钮按下 | 白字 6.3:1 |
| `link` | `#1D4ED8` | 强调文字 | 6.3:1 |
| `selBg` | `#DBEAFE` | 选中行 | text1 = 14.54:1 |
| `hitBg` | `#FEF3C7` | 查找命中行 | text1 = 15.93:1 |
| `ok` / `okBg` | `#15803D` / `#ECFDF5` | 逐字节相同·放心删 | 5.02:1 ✓ |
| `info` / `infoBg` | `#1D4ED8` / `#EFF6FF` | 内容不同·不同版本 | 6.3:1 |
| `warn` / `warnBg` | `#B45309` / `#FFFBEB` | 超 50MB 未校验 | 5.02:1 ✓ |
| `danger` / `dangerBg` | `#DC2626` / `#FEF2F2` | 删除类操作 | 4.83:1 ✓ |

### 2.2 色彩 · 暗色（slate 系，不用纯黑）

| Token | 值 | 实测对比度（vs `surface`） |
|---|---|---|
| `window` | `#0F1115` | — |
| `surface` | `#171A21` | text1 `#E6EAF2` = **14.44:1** |
| `surfaceAlt` | `#1C2028` | 表头 / 工具条 |
| `field` | `#12151B` | 输入框下陷 |
| `border` | `#2A2F3A` | 装饰性描边（1.3:1，仅做分界，不承载信息） |
| `borderStrong` | `#6B7482` | 控件描边 **3.69:1** ✓（见下方取舍） |
| `text2` | `#A7B0C0` | 7.97:1 |
| `text3` | `#8A94A6` | 5.69:1 ✓ |
| `accent` | `#2563EB` | 主按钮底，白字 5.17:1（与亮色同值，保持品牌一致） |
| `link` | `#7FA9F5` | 暗底强调文字 |
| `selBg` | `#1E3A5F` | text1 = 9.54:1 |
| `hitBg` | `#4A3A0F` | text1 = 9.15:1 |
| `ok` / `okBg` | `#4ADE80` / `#10231A` | 9.99:1 |
| `warn` / `warnBg` | `#FBBF24` / `#2A2109` | 10.43:1 |
| `danger` / `dangerBg` | `#F87171` / `#2A1416` | 6.29:1 |

> **暗色描边的取舍**（要用户拍板的一处）：控件描边要真正满足 WCAG 1.4.11 需 `#6B7482`，
> 在暗色界面上偏亮、偏"重"。多数桌面工具实际用 `#3D4451`（1.78:1，不达标）换观感。
> 建议：**采用合规的 `#6B7482`**，同时把输入框改成 `field` 下陷色，用明度台阶分担描边的表达任务。

### 2.3 字族与字阶（全部系统自带，离线可用）

| 角色 | 字体 | Tk 字号 | 说明 |
|---|---|---|---|
| UI 正文 | `Microsoft YaHei UI`（现状保留） | 10pt | 中文渲染最稳；西文由系统回退 |
| 次要/说明 | 同上 | 9pt | 卡片下的解释文字 |
| 表头 | 同上 + `bold` | 9pt | 全大写感靠字重而非字距（Tk 无 letter-spacing） |
| 组标题 | 同上 + `bold` | 10.5pt | 层级三通道之一 |
| 摘要大数字 | 同上 + `bold` | 14pt | 顶部「可释放 12.4 GB」 |
| **数值列** | **`Cascadia Mono` → 回退 `Consolas`** | 9.5pt | **等宽数字，防纵向错位**（本方案最大的一笔可读性收益） |
| 图标 | `Segoe Fluent Icons` → 回退 `Segoe MDL2 Assets` | 11pt | 零依赖矢量图标 |

> Tk 没有 `font-feature-settings`，所以"tabular figures"必须靠**换等宽字体族**实现，
> 不能靠 OpenType 特性。路径列继续用 YaHei，数值列单独换 Cascadia Mono（Treeview 支持按 tag 设 `font`，整行统一即可）。

### 2.4 间距（4px 基准）

```
space-1  4px   图标与文字间隙
space-2  8px   控件内边距 / 卡片内行距
space-3  12px  卡片内边距、工具条左右
space-4  16px  卡片之间、窗口内边距
space-6  24px  分区之间
row-compact  22px   Treeview rowheight（密度档：紧凑）
row-default  26px   Treeview rowheight（现状 25 → 规整为 26）
row-relaxed  30px   密度档：宽松
control-h    30px   按钮最小高度（现状 padding(10,4) 约 26px，偏小）
```

---

## 三、结果表重做（本轮重点）

### 3.1 现状的四个具体病灶

对着 v0.2.2 的截图和 `render()` 代码，问题可定位到行：

1. **组标题是一句长文本**（`_insert_group` L2807、`_insert_meta_group` L2840）：
   `第 1 组 · 2 个文件 · 各 1.12 MB · 时长 00:20　·　名字近似（前缀「…」）　·　逐字节相同，可放心只留一个`
   —— 60+ 字符塞进 480px 的 `#0` 列，**尾部（也就是最关键的结论）被裁掉**。截图里能看到
   「功能一 · 名字+大小+时长 三同（1 组，2 个文件，其中名字…」就已经断了。
2. **路径从右侧截断**：`path` 列 480px，尾部是文件名和子目录——恰恰是最需要看清的部分。
3. **数值列不等宽**：`size`/`bytes` 右对齐但用比例字体，纵向扫读时数字对不齐。
4. **斑马纹跨组错乱**：`file if n % 2`（L2823/L2860）按**组内序号**取模，每组重新计数，
   多组连排时条纹节奏被打断，变成视觉噪声而非导引线。

### 3.2 新列模型

把「一句长文本」拆成**结构化列**，让组行也落进同一套网格：

```
#0  名称 / 分组      320→stretch  w    层级靠左缩进 + 图标字形
v   结论             136 fixed    w    ✓ 逐字节相同 / ⚠ 未校验 / ◇ 不同版本 / ≡ 硬链接 / ★ 建议保留
s   大小              92 fixed    e    Cascadia Mono
b   字节数           108 fixed    e    Cascadia Mono
m   分辨率·时长      156 fixed    w    等宽数字 1280×720  00:20
p   路径            剩余 stretch  w    中段省略
```

- **结论列只放短标签**，长解释移到行悬停 tooltip。这一列是"能不能删"的唯一决策入口，
  必须永远可见、不被裁切。
- 符号 + 文字**双编码**，颜色只作第三重冗余 → 满足 `color-not-only`，也绕开了 Treeview 不能逐单元格上色的限制。
- 组行整行按语义上色（合法）：`v_identical` → `okBg` 底 + `ok` 字色；`v_unchecked` → `warnBg` + `warn`。

### 3.3 路径中段省略（本项最大收益）

Tkinter 无原生 middle-ellipsis，实现：

```
用 font.measure() 量像素 → 超宽时保头保尾、中间打 …
  D:\AI Data\dsh工作区\重复文件查找工具\示例-相似视频（可删除）\旅行日记_1080p.mp4
→ D:\AI Data\dsh工作区\重复文件查找工具\…\示例-相似视频（可删除）\旅行日记_1080p.mp4
```

- 完整路径给 **hover tooltip**（Tkinter 需自建 `Toplevel` 提示条，约 25 行，
  用 `<Motion>` + `after(120ms)` 去抖，避免大表卡死）。
- 列宽变化时（`<Configure>`）重算省略，去抖 150ms。
- 复制/导出始终用原始完整路径，**省略只发生在显示层**。

### 3.4 层级与斑马纹

- **分区行**（section）：`surfaceAlt` 底 + 左侧 `▌` 色条字符模拟 2px 强调条
  （Treeview 画不了单元格边框，用字形代替），字号 10.5pt bold。
- **组行**：按结论语义上色，前置 `▸/▾`（替代默认 +/- 展开符，clam 下 `indicatorelement` 可自定义）。
- **文件行**：斑马纹改为**全表可见序号**取模，色阶压到 `#FAFBFC`（几乎不可见，只做横向导引）；
  或提供「关斑马纹」选项。
- 缩进：`indent` 从默认 20 提到 24，与 `space-6` 对齐。

### 3.5 顶部摘要条（决策台，不只是列表）

表格上方加一条常驻摘要（`Frame` + 三个大数字 + 一个动作按钮），Tkinter 完全可行：

```
可释放 12.4 GB   ·   重复 87 组   ·   待确认 12 组        [ 每组保留最大者，选中其余 ]
```

- 「待确认」= 未校验 + 内容不同 的组数，把"诚实标注"这条产品红线直接抬到界面上。
- 一键选中按钮解决当前最大的操作痛点：现在只能手动多选再 Delete。

### 3.6 密度档

`紧凑 22px / 标准 26px / 宽松 30px` 三档，存进 `ui_theme.json`，`Ctrl+`/`Ctrl-` 或菜单切换，
运行时改 `style.configure("Treeview", rowheight=…)` 一行生效。

---

## 四、组件规范（clam + 自定义 layout）

| 组件 | 规范 | Tkinter 实现要点 |
|---|---|---|
| **Primary 按钮** | `accent` 底 / 白字 / 1px 同色描边 / padding (14,6) / 高 ≥30 | `style.layout("TButton")` 去掉 `Button.border` 的 3D，`bordercolor=lightcolor=darkcolor=accent` |
| **Secondary** | `surface` 底 / `text1` 字 / `borderStrong` 描边 | 同上换色 |
| **Ghost** | 无描边 / `text2` 字 / hover 上 `surfaceAlt` | `borderwidth=0` |
| **Danger** | `danger` 底白字，**与主操作在空间上分离** | 删除类一律走这个样式 |
| **禁用态** | 前景降到 `disabled`，底色不变，**且必须给出原因和出路** | 现状"没装 OpenCV 就灰掉"→ 补一句「装 opencv-python 后重启可启用」 |
| **输入框** | `field` 底 / `borderStrong` 描边 / 焦点 `accent` 2px 环 | clam 的 `focuscolor` 实测可设 |
| **勾选框** | 指示器 16px，命中区 ≥24px；功能开关带副标题 | `arrowsize`/`indicatormargins` 可调 |
| **进度条** | `troughcolor=surfaceAlt`，`background=accent`，右侧等宽 `NN%` | 保留 v0.2.2 的阶段权重逻辑，只换皮 |
| **滚动条** | clam 扁平化，`arrowsize=12`，thumb 用 `#C3CAD4` / 暗 `#3D4451` | 现状是系统立体滚条，是"廉价感"主要来源之一 |
| **Tooltip** | `overrideredirect` Toplevel，`surfaceAlt` 底 + `borderStrong` 1px 边框 | 自建，约 25 行 |
| **图标** | Segoe Fluent Icons 字形，统一 1.5px 视觉线宽，`text2` 色 | 禁 emoji |

---

## 五、主题切换机制

```
读注册表 AppsUseLightTheme（实测 =1）→ 初始主题
  + ui_theme.json 里的手动覆盖（light / dark / system）
  + 深色标题栏：ctypes → DwmSetWindowAttribute(hwnd, 20, &1, 4)   [实测 API 存在]
  + 标题栏配色 DWMWA_CAPTION_COLOR 可选
```

- 切换策略：**先做「改配置 + 重启生效」**，全量热切换（重刷所有 tag 与 widget 颜色）留作第二步。
  热切换要遍历所有已建控件，风险和工作量都高，不值得在第一版背。
- `ui_theme.json` 需加进 `.gitignore`（与 `similar_video_cache.json` 同列）。

---

## 六、落地顺序与工作量

| 阶段 | 内容 | 触碰点 | 规模 |
|---|---|---|---|
| P1 | Token 层 + `apply_theme()`，基底 `vista`→`clam`，亮/暗双套，跟随系统 + 深色标题栏 | 新增常量区；改 `_build_ui` L2140-2159 | ~180 行 |
| P2 | 组件规范：按钮/输入框/滚动条/进度条/勾选框 扁平化 + layout 重写 | `style.configure/layout` 约 25 条 | ~120 行 |
| P3 | **结果表重做**：新列模型、结论列、等宽数字、斑马纹修序、密度档 | `render`/`_insert_group`/`_insert_meta_group`/`_insert_video_group` L2292-2325、L2793-2890 | ~200 行 |
| P4 | 路径中段省略 + tooltip | 新增 helper；插入点 3 处 | ~70 行 |
| P5 | 顶部摘要条 + 一键选中 | 工具条区 L2260-2290 | ~80 行 |

**红线（不得回归）**：v0.2.2 清单里那批测试钩子名全部保留
（`tree / status_var / group_meta / _lazy_nodes / _on_tree_open / *_chk / *_var / btn_start /
btn_stop / progress / decode_box / decode_var / ffmpeg_hint / frames_var / sort_var / min_kb_var /
_summary_parts / report_rows / report_lines / render / on_result`）；
`_slide_best`、双闸门、`CACHE_VERSION=5`、`META_VERSION=1` 不动；**不新增第三方依赖**。
每阶段跑 `python -m unittest discover -s tests`（现 52 项）+ `.workbuddy/smoke_ui.py`，
并用 `.workbuddy/shot_ui.py` 出亮/暗双份截图比对。

---

## 七、明确不做

- 圆角、阴影、毛玻璃、渐变、动效 → Tkinter 做不到或代价畸高，且与「工程仪表」定位冲突。
- 换 Web 栈（pywebview / Flask）→ 破「单文件 + 零依赖 + pythonw 静默启动」的产品定位。
- 暗色下纯黑 `#000000` 背景 → 与 LCD 屏对比度表现冲突，统一用 slate `#0F1115`。

---

## 八、实施结果与方案偏差（实现阶段实测）

P1–P5 已全部落地：`python -m unittest discover -s tests` **Ran 63 tests … OK**（原 52 项 +
新增 11 项 UI 能力测试），`.workbuddy/smoke_ui.py` 冒烟全过，亮/暗/紧凑四份真实截图核验
（`.workbuddy/ui_main.png`、`ui_filter_sort.png`、`ui_dark_selected.png`、`ui_dark_compact.png`）。

实现时撞出 **8 处与方案不符的事实**，都已按实测结果改掉，记录在此免得下一轮又按纸面推断走：

| # | 方案里怎么写的 | 实测事实 | 落地做法 |
|---|---|---|---|
| 1 | 数值列要换 Cascadia Mono 才能等宽 | `Microsoft YaHei UI` 的数字**本来就是等宽的**（9pt 下 `0` 与 `9` 都量到 7px，`10×'0'` == `10×'9'` == 70） | 表格继续用 YaHei，不混排字体（混排会让中文行走系统回退、字形发虚）。`Cascadia Mono` 只用在摘要条大数字与进度百分比上——那两处纯数字，要的是「仪表」质感而非对齐 |
| 2 | 用 Segoe Fluent Icons 当图标字体 | **用不了**：Tk 一个单元格/标签只能一种字体，Treeview 的 tag 字体还是整行生效，私用区字形要么缺字要么和中文抢同一字体 | 全部改用 UI 字体里就有的 Unicode 符号：`✓ ★ ◇ ? ≡ ⊂ ⊃ ▾`。图标字体这条从方案里撤掉 |
| 3 | 徽标做成带底色的胶囊 | Treeview **没有单元格内边距**（`-padwidth`/`-padx` 都被拒），且不能逐单元格着色 | 结论列只放「符号 + 短词」，整行底色按结论分 `v_ok/v_warn/v_info`；列之间用 2 个空格的左内缩做 gutter（`CELL_INSET`，只影响显示值） |
| 4 | 控件描边 `#8A94A3` / 暗色 `#6B7482` | 亮色 3.07:1、暗色 3.69:1 —— 满足 WCAG 1.4.11，但暗色下确实偏亮 | 按合规值落地，同时把暗色输入框改成 `#12151B` 下陷色，用明度台阶分担描边的表达任务（即 §2.2 建议的取舍，用户未反对即按推荐走） |
| 5 | 主题切换「先做重启生效」 | **热切换完全可行**：`_repaint()` 重下发 tag 配色 + 经典 tk 控件颜色 + 原地重画勾选图标即可 | 做成即时生效，右上角下拉选完就换，不必重启 |
| 6 | 勾选框用主题色即可 | clam 自带的对勾在 16px 下**看着像个 ✗**（「否」的形状），语义正好反了；且 `style.map` 改不动它的颜色 | 用 `tk.PhotoImage` 现画三帧（未选 / 选中 / 禁用）挂成自定义 `Uix.Check.indicator` element |
| 7 | — | `layout()` 的元素规格**不认 `-padding`**（报 `Invalid -children value`）；image element 当**容器**时会把图平铺满整个分配区域（实测一条蓝底糊掉整行文字） | 间隙加在 `element_create(..., padding=(0,0,6,0))` 上；indicator 必须是 focus/label 的**兄弟**而不是父节点 |
| 8 | — | `ttk.Style()` 无参构造会沿用**上一个解释器**的样式表；`PhotoImage(master=root)` 与无 master 的 Style 不同解释器时，`element_create` 报 `image "pyimageN" doesn't exist` | `App` 里改成 `ttk.Style(self.root)`，图片显式 `master=root`，两者绑同一个解释器；图标缓存挂在 root 上（Style 是单例，挂它会跨 root 拿到死图） |

另外两处实现层的连带修正：

- **省略不能伤功能**：路径只显示层省略，所以「结果内查找」和「按路径排序」都改成读
  `_full_path` 里的原始串。回归测试 `test_filter_and_sort_still_see_the_full_path` 专门用
  「差异只在中段、头尾完全一样」的三条路径钉住这一点——把排序改回读显示串，该测试立刻失败
  （已做过这次变异验证）。
- **测试不再按下标取列**：v0.2.2 的界面测试写死了 `values[1]`/`values[2]`，加一列就碎三处。
  改成 `m.COL_IDX["bytes"]`，并让 `all_node_texts` 连数据列一起扫（结论搬出标题列后，
  只扫 `#0` 会漏掉「未校验内容」这类诚实标注）。

### 新增的界面能力（11 项回归测试）

`UiDesignSystemTest`：组行结论列非空且标题短到不被裁 / `middle_ellipsis` 两头都保住且短串原样 /
省略后过滤与排序仍按完整路径 / 一键选中只碰逐字节相同的组且留最大者 / 摘要条三项计数 /
斑马纹跨组连排不错乱 / 主题与密度即时重下发 / 基底必须是 clam / 悬停提示给回完整路径 /
列宽变化后重算省略 / 勾选图标原地重画不重建 element。

### 交付后自查修掉的两个

| # | 症状 | 根因 | 修法 |
|---|---|---|---|
| 9 | **勾选框裂成两瓣**（一个框上下叠两份，未选中的看着像两个空框） | image element 被拉高后会把图**纵向平铺**填满分配区。四处 sticky 写法实测：`element(sticky=ns)+item(sticky=ns)` 平铺成两瓣；只有 item 或 element 任一侧收成 `w` 才画一份并垂直居中 | 两处 sticky 全改 `"w"`；顺带把 indicator 与文字的间隙从 6px 加到 8px |
| 10 | **一键选中把同一个文件算两次**：真实示例里状态栏报「已选中 2 个副本，共 2.24 MB」，而实际只有一个 1.12 MB 的文件 | 同一个副本常常同时出现在功能一组和内容重复组（同一份数据的两种说法）。`select_deletable_copies` 原先按「组内子节点」收集，跨组不去重；而按钮上的计数走 `_selected_paths()`（按路径去重）→ 两处口径还互相矛盾 | 按**路径**去重后再 `selection_set`，行数、按钮计数、体积三者统一。回归测试 `test_select_deletable_copies_counts_each_file_once` 钉住 |

### 第二轮自查：错位与观感（用户反馈「UI有错误，错位和不美观」）

| # | 症状 | 根因 | 修法 |
|---|---|---|---|
| 11 | **表头比单元格靠左 8px**，整列看着不齐 | 左对齐列的**内容**补了 `CELL_INSET`，**表头**没补 | 新增 `heading_label(cid, arrow)`：左对齐表头补同样的左内缩，右对齐表头尾部留 gutter（否则「字节数」和下一列表头贴死）。表头文案的三处生成点（建表、排序加箭头、复位）统一走它 |
| 12 | 勾选框和文字贴死 | element 的 `-padding` 撑不出这段距离（实测无效） | 把 8px 间隙**画进图里**：图宽 = `size + gap`，右侧铺窗口底色 |
| 13 | 顶部「密度/主题」挤在窗口右边缘，和扫描动作混在一排 | 两类控件（扫描动作 / 全局外观）同排且无分隔 | 中间加一条竖向 `ttk.Separator`，外观控件留出右边距、下拉加宽 |
| 14 | 摘要条三组数字间距不一，右半截空得突兀 | 数值在前、标签在后，标签长短不同导致节奏乱 | 改成「标签在前 + 数值在后 + 等距」，中间空档显示当前选中情况（`已选 N 个文件 · X · Delete 即作用于这些`），与红色按钮上的 N 同一口径 |

回归 64 项全绿；`.workbuddy/smoke_ui.py` 的一键选中断言同步改成按**不同路径**校验（去重后一个文件只选一行），
并补了一条：不安全组自己的行一行都不许被选中。

### 第三轮自查（用户贴出 Spinbox 局部图：箭头被钉到对角）

| # | 症状 | 根因 | 修法 |
|---|---|---|---|
| 15 | Spinbox 的上下箭头一个在右上角、一个在右下角，中间空一大截 | 我把两个箭头直接挂成 `Spinbox.field` 的子元素并用 `side="right"` + `sticky="n"/"s"`，于是各自被拉去顶住对角。clam 默认其实用一个 `null` 容器把两者包成右侧一列 | **删掉 TSpinbox 的 layout 覆盖**，只保留配色。教训：layout 只在确实要改结构时才覆盖，控件的箭头/指示器有它自己的成组方式 |
| 16 | Combobox 的下拉箭头画到了边框外面 | 同一个毛病：我把 `Combobox.downarrow` 从默认的外层兄弟挪进了 field 内部 | 删掉 TCombobox 的 layout 覆盖 |
| 17 | 「逐帧解码」选项文案太长：v0.2.2 用 `width=36` 结果一直被裁；我改成按像素量宽（`_fit_combo_width`）后又把第三张卡顶出窗口 | 治标没治本——**文案本身太长**，不该塞进下拉框 | `DECODE_MODES` 只留短标签（`自动（推荐）` / `全部走显卡解码` / `只用 CPU 顺序解码`），长解释改成框下方一行 `DECODE_HINTS` 提示，选完即时更新；使用说明的选项表同步为「下拉框原文 + 提示行 + 行为 + 何时选」四列 |

### 第四轮自查（用户：「箭头太小了，要贴合框」）

上一轮我删掉 Spinbox 的 layout 覆盖，箭头是连排了，但**又小又缩在中间、不贴边框**。
四组变体实测对比：默认 layout（arrowsize=11 现状）→ 箭头细小内缩；只加大 arrowsize → 仍然内缩；
**保留 clam 的 `null` 包裹结构、只把 sticky 改成填满**（null `sticky="ns"`，两个箭头各 `sticky="nswe"`）
+ `arrowsize=16` → 实心三角顶到上下边框、中间一条分隔线，亮暗两套都对。
自绘三角箭头图那一组又被 image element 平铺搞坏，放弃。

所以正确的教训不是「别改 layout」，而是：**改 sticky / 尺寸这类表现参数可以，
别动元素成组结构**——把箭头从 `null` 容器里拆出来挂到 field 上，它们就会被各自钉到对角。

### 第五轮自查（用户贴出功能二组：「右边蓝色显示内容不同，左边反而是同内容」）

**这是我标错的一个语义错误，不只是排版。** `_insert_video_group` 把结论列硬编码成
`V_DIFFERENT = "◇ 内容不同"`，而功能二的**全部意义**就是「同一内容，改了名字/分辨率/码率也能匹配上」
——组标题写着「同内容」，结论列却写「内容不同」，两栏自相矛盾，而且把功能一「逐字节层面不相等」
的口径错误地套到了功能二上。

改成按 `kind` 给两种新结论：`≈ 同内容·不同版本`（感知哈希判定为同一内容，非逐字节相同）
与 `⊂ 合集收录`；路径列的解释同步重写。回归测试
`test_video_group_verdict_says_same_content` 钉住「标题说同内容时结论列不许出现『内容不同』」。
另把「结论」列从 150px 加宽到 172px（`≈ 同内容·不同版本` 差一个字被裁）。

教训：**结论列的取值必须逐条对回各功能自己的判定口径**，不能因为「都是重复类结果」就共用一套词。
功能一说的是字节，功能二说的是感知内容，两者可以同时对一句「不是逐字节相同」，
但绝不能对功能二说「内容不同」。
