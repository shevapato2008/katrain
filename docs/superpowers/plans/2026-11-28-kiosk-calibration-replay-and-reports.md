# Kiosk 标定、棋谱回放与支招及双端复盘 Implementation Plan

> **For agentic workers:** REQUIRED: Use superpowers:subagent-driven-development to implement this plan. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让棋盒一次点亮五灯完成定位，让棋谱滑块准确到达两端，并交付七色支招、统一的首页棋盘和数字字形，以及 Kiosk 与 Galaxy 的复盘卡片进度。

**Architecture:** KaTrain 保留标定、识别、LED 和复盘任务各自的权威状态。前端在围棋 Kiosk 的共享组件处统一棋盘、回放和支招样式，两个复盘入口共用报告档位与进度的解释。用实际页面 fixture 验证设计后，逐个接通真实数据和设备。

**Tech Stack:** Python、FastAPI、OpenCV、PostgreSQL、React、TypeScript、Vite、pytest、Vitest、Playwright、RK3562 Chromium 与现有 LED 串口。

---

## 范围与开发顺序

基线为 `fix/kiosk-ui-debug` 的 `8ff9dbc44`。两份 1024 × 600 围棋界面提案已由用户确认。Galaxy 是后加需求，先在 1440 × 900 实际页面 fixture 上确认卡片效果，随后和 Kiosk 复盘接同一真实契约。

- 围棋支招与数字字体预览：`output/playwright/kiosk-hint-design/preview.html`。
- 围棋三个首页与复盘进度预览：`output/playwright/kiosk-library-review-design/preview.html`。
- Galaxy 复盘进度预览：`output/playwright/galaxy-report-progress-design/preview.html`。
- 功能 4 的统一棋盘仅指对弈、棋谱库、复盘**首页左侧预览**。对局界面只应用功能 3 的支招和全局数字字体。首页盘下按钮及原有文字沿用现状。
- 设计预览的百分比和局面是 fixture。各切片真实联通后移除其临时入口及模拟业务数据。相同视口对照基线、实现、并排及叠加，记录与局部改动相关的尺寸、层级、字形、色彩、文案和状态。
- 在独立工作树开发。回放、首页棋盘、标定互不修改相同文件，可以先并行。支招与全局数字的共用渲染文件串行合并，完成共同约定后再并行处理 UI 与 LED。复盘 Kiosk、Galaxy 和服务端先约定共享状态及冲突响应。Task 4.4 后端开工以两端实际尺寸 fixture 的用户视觉确认和共享契约确认为前置条件。满足后可分开实现，集成时逐个闭环。保留未改切片的既有行为。
- 本计划由独立 GPT-6.2 Sol Max 对抗性评审，最多两轮，每轮后修改。实现按 `@superpowers:subagent-driven-development` 执行，最终由新独立 Sol Max 评审功能与回归，修订后复审至通过。交付验证与发布分开，部署需要用户的发布指令。

## Chunk 1: 需求一 · 一次点亮五灯

**定位和文件**

`katrain/vision/led_geometry_calibrator.py` 的 `FivePointLedGeometryCalibrator` 逐锚点等待新帧，依次开灯、定位、收尾。修改该类，沿用 `katrain/vision/calibration_stability.py` 的印刷网格 ROI 及 `katrain/web/core/geometry_calibration_service.py` 的稳定、曝光、所有权和持久化。同步核对 `katrain/web/ui/src/kiosk/components/vision/GeometryCalibrationScreen.tsx` 的四步进度。SmartBox 的 `gomoku/api/gomoku_api/vision/hardware.py` 和 `gomoku/ui/src/play/GeometryCalibration.tsx` 已从 KaTrain 复用服务和页面。当前 SmartBox HEAD 的 vendor pin 为 `26e077f2b49c`，与计划基线不同。实机前用独立的候选 vendor pin 构建两个实际 bundle 并验证 import 路径，等发布指令再提交正式 pin。

- [ ] 在 `tests/test_led_geometry_calibrator.py` 增加已知棋盘五个光斑的样本。断言一组成功定位只有一个包含全部五点的严格 SHOW；五灯来自同一组新鲜暗帧与亮帧；中心仅作交叉校验。覆盖序号/时间戳过旧、模糊或多解、缺灯、遮挡中断及取消，任何失败都熄灯并沿用现有有效几何。先运行 `uv run pytest tests/test_led_geometry_calibrator.py -k five_point -q`，新用例应暴露逐灯 SHOW。
- [ ] 稳定并锁定曝光后采一张暗帧，以一批 `set_rgb_points(..., strict=True)` 同时点亮当前四角与中心，按 ACK 时间和稳定门采亮帧。沿用现有多帧光斑估计所需的最短亮窗，后续灭灯采基线。以同一绿色通道做差，使用可信且互斥的 ROI 将五个光斑一一对应到物理坐标，禁止用峰值顺序、亮度或简单屏幕横纵排序猜测。每个 ROI 要有独立的合格斑点；继续调用 `fit_five_point_geometry` 保留四角几何与中心误差门槛。五点拟合通过后先清灯，确认干净、同一位置的暗参考，再按现有四角顺序调用 `anchor_observer`，让 `CalibrationStabilityGate.confirm_anchor` 建立正确的防漂移参考。实时稳定判定需区分灯亮变化与棋盘移动，并实测定位后、采基线前挪盘能拒绝本次几何。取消、相机变化、过曝、USB 错误、手遮挡复用已有异常处理与最终清灯。
- [ ] 可信 ROI 不齐或质量不达标时，用原串行定位作为有诊断的回退。批量的部分定位作废，重置未提交的 gate 参考/角点并重取稳定暗参考，避免混用两次采集。保持四步文案和旧 JSON phase/进度兼容，只有验证成功才呈现五点完成。保留之前的几何锁、空盘检查、基线质量、迁移和失败反馈。
- [ ] 运行 `uv run pytest tests/test_led_geometry_calibrator.py tests/test_geometry_calibration_service.py tests/test_vision/test_calibration_stability.py -q`。前端在 `katrain/web/ui` 运行 `npm test -- src/kiosk/__tests__/GeometryCalibrationScreen.test.tsx src/kiosk/components/game/RecalibrationModal.test.tsx`。
- [ ] 同一设备固件核实固件和主机的 MAX_ON/电流预算允许同时点亮五个标定灯及七个支招灯，确认现网设备版本。分别在围棋和五子棋确认空盘正常标定一次亮五灯，记录批量定位段与整轮耗时、中心误差和手遮挡恢复。用 SmartBox 的 `gomoku/api/tests/test_vision_hardware.py` 与 `gomoku/ui/src/play/GeometryCalibration.test.tsx` 核对固定同一 vendor 版本。正常光线的主路径须明显快于旧五段。手机录像或日志凭证无法替代设备上的识别结果。提交本切片，保留实际跑过的设备证据。

## Chunk 2: 需求二 · 棋谱手数进度条端点

**定位和文件**

原始棋谱 `katrain/web/ui/src/kiosk/pages/KifuDetailPage.tsx` 与 `katrain/web/ui/src/kiosk/pages/kifuLibrary.css` 使用浏览器默认 range 轨道。职业和个人报告共享 `katrain/web/ui/src/kiosk/components/report/KioskReportPlayback.tsx`、`katrain/web/ui/src/kiosk/components/report/reportRail.css`，已将轨道缩到滑块中心行程内。两处逻辑下限是 0；首手是第 1 手。本地 1024 × 600 Chromium 已实测原始棋谱 range 的 value 确实为 0 与 23。轨道约 x=649–906，拇指中心约 x=673 / 883，两端各偏约 24 px。该输入套用了 `katrain/web/ui/src/styles/global.css` 的 8 px 16 px 表单 padding，叠加原生拇指行程内缩。现有回放 fixture 通过。临时套用报告的 16 px 拇指和无 padding 样式后，实测拇指中心约 x=656 / 900，和可见轨道 x=656–900 对齐。将这个结果固化为图形断言。

- [ ] 在实际 1024 × 600 Chromium 上用 `katrain/web/ui/tests/kiosk-screen-16-kifu-detail.fourup.spec.ts` 和 `katrain/web/ui/tests/report-v2.spec.ts` 的数据，记录三个入口初次进入位置、按「回到开局」后的 0/总数、最后一手的状态，测绘拇指中心和可见轨道端点。加一条代表性截图或像素断言，以基线可复现的入口为准。第 1 手按比例在第 0 手之后，保持既有开局语义。
- [ ] 复用报告轨道已有方案，把共享 range 规则置于 `katrain/web/ui/src/kiosk/components/report/reportRail.css` 或就近提为单个共享样式。固定拇指直径与轨道起止内缩为同一常量，不同浏览器用各自伪元素且规则独立。明确清零该 range 的继承 padding 和 margin。保持原生 input、至少 44 px 高的点击区、键盘、首末按钮、自动播放和已存在的期望布局。假设拇指 16 px，轨道视觉长度为 `calc(100% - 16px)`，轨道左右各留 8 px 给拇指中心。若 RK Chromium 的实际映射不符，修实际映射再定视觉规则。零手时停在 0，避免除零与虚构可拖进度。
  Chromium 已验证的轨道几何如下。将颜色、边框和可见焦点接回现有 Kiosk 样式。

  ```css
  .kiosk-move-range {
    --thumb: 16px;
    appearance: none;
    height: 44px;
    padding: 0;
    margin: 0;
    border: 0;
    background: transparent;
  }
  .kiosk-move-range::-webkit-slider-runnable-track {
    height: 4px;
    background: linear-gradient(var(--accent), var(--accent))
      center / calc(100% - var(--thumb)) 4px no-repeat;
  }
  .kiosk-move-range::-webkit-slider-thumb {
    appearance: none;
    width: var(--thumb);
    height: var(--thumb);
    margin-top: -6px;
    border: 0;
    border-radius: 50%;
    background: var(--accent);
  }
  ```

- [ ] 对 0、1、中间、最后和只有 0 手的最小样例运行聚焦用例。按端点时 `value=0/total`，拇指中心距对应可见轨道端点不超过 1 CSS px，页面按钮不移动或裁切。运行 `npm test -- src/kiosk/__tests__/KifuDetailPage.test.tsx src/kiosk/pages/KifuReportDetailPage.test.tsx src/kiosk/pages/ReportDetailPage.test.tsx`，并在 `katrain/web/ui` 执行 `KATRAIN_PW_VISUAL_PORT=5377 npx playwright test --config=playwright.visual.config.ts tests/kiosk-screen-16-kifu-detail.fourup.spec.ts --workers=1`。保留现有正常入口的实现和测试，提交切片。

## Chunk 3: 需求三 · 围棋 Kiosk 七色支招

**验收契约**

对弈只在已允许的支招模式显示，从现有「支招」按钮展开。KataGo 实时结果和两类报告保存的候选最多各显示七个**可落在棋盘上的不同点**。按分析排序，五个结果用前五种色。编号和坐标左对齐，列为着点、推荐度、目差、胜率，单列每手一行、纵向滚动。电子盘是带序号的纯色实心圆。报告仍能点选变化、看实际着法及切换手数。

### Task 3.1: 候选数据与屏幕

**修改文件**

`katrain/web/api/v1/endpoints/{hint,paid_analysis}.py`、`katrain/web/ui/src/{api.ts,features/membership/types.ts}`、`katrain/web/ui/src/features/analysis/{usePaidPlayPosition,usePaidPosition}.ts`、`katrain/web/ui/src/kiosk/pages/GamePage.tsx`、`katrain/web/ui/src/kiosk/components/physical/HintPanel.tsx`、`katrain/web/ui/src/components/{Board.tsx,live/LiveBoard.tsx}`、`katrain/web/ui/src/kiosk/components/report/ReportAnalysisRail.tsx`、`katrain/web/ui/src/kiosk/pages/{KifuReportDetailPage,ReportDetailPage}.tsx`。复用 `katrain/web/ui/src/features/analysis/reportCandidates.ts` 的已有排名占比和实战行规则，保持其他入口的默认参数。

- [ ] 检查实时路径的 legacy、付费 `GamePage` 及平台 `options` 分支。Kiosk 对支持 KataGo 七候选的入口请求七个，保持其他调用者默认、计费次数和权限守卫。个人和职业的共享写入 `katrain/cron/report_position.py:position_snapshot` 与旧版 `katrain/web/live/analyzer.py` 已保存最多十手。保留存储上限，调整 Kiosk 读侧的显示限制。旧报告按已有候选显示，打开页面无需重新计算或回填。
- [ ] 推荐度使用完整已取得候选集的非负有限 `playSelectionValue` 占比，缺权重时用 visits 占比，两个分母都无效时显示「—」。对实时接口在截断显示前计算并用可空字段回传；付费 `paid_analysis.py:create_position` 在现有最多 30 手的有界私有回执截断前用完整已验证 `moveInfos` 算占比，保留校验、计费与所有权语义，兼容旧回执缺字段时显示「—」。`usePaidPlayPosition` 路径消除 GamePage 目前两个独立的三手切片，在同一筛选结果上生成 UI 与 LED。目差和胜率沿报告待落子方视角。不得把截断的五或七手重新归一、用胜率代替推荐度或补造候选。实战着法追加行和虚手保持原报告语义，只有合法实盘候选占颜色位。
- [ ] 同一份候选模型负责编号、排序、过滤、坐标转换，列表、电子盘和 LED 请求都消费该顺序。Kiosk 各对弈分支（包括 `Board.tsx:engineOverlay.options`）与两种报告使用的 `LiveBoard.tsx` 共享七色实心圆渲染。按入口启用这套样式，保留其他页面的画法。候选数据与实际着法追加行分开，避免七个实盘候选后出现第八个编号。依批准稿采用 `#FF0000`、`#F79B3A`、`#F4D34D`、`#00FF00`、`#65E6E1`、`#285CB0`、`#BD93F7`。红与绿复用设备 `COLOR_RGB["red"]` 与 `COLOR_RGB["green"]`。核对两端 RGB 序列一致和对比度，真实设备的调光乘数只作用于灯光强度。保留报告截图中的本来四列和对弈列顺序，22 px 数据字号与独立滚动，不挤压盘面、时钟或操作按钮。
- [ ] 用 0、5、7、超过 7、缺评估、重复点和虚手的数据先测失败再实现。测试 `tests/test_hint_api.py`、`tests/web_ui/{test_paid_analysis,test_paid_analysis_guards}.py`、`katrain/web/ui/src/kiosk/__tests__/{HintPanel,GamePage,GamePageEngine}.test.tsx`、`katrain/web/ui/src/kiosk/__tests__/ledColors.test.ts`、`katrain/web/ui/src/kiosk/pages/{GamePage.playAi,ReportDetailPage,KifuReportDetailPage}.test.tsx`。在 1024 × 600 实际 fixture 对照，对弈滚到第 7 手、两个报告切换到 5 手、关闭/确认中。数值如出现变化时对应同一个手数。

### Task 3.2: 实体灯、识别和并发状态

**修改文件**

`katrain/web/core/physical_play_orchestrator.py`、`katrain/web/core/led_service.py`、`katrain/web/api/v1/endpoints/{hint,led,platforms}.py`；必要时只在 `katrain/vision/service.py`、`katrain/vision/worker_inprocess.py` 和独立 worker `katrain/vision/worker.py` 增加灯光状态的清理/同步。现状 `show_hint` 挂起识别并通过 `_blink` 重复发送原始 RGB。

- [ ] 以授权、当前会话和盘面版本作为展示所有权。旧计算返回、过期 dismiss、切局/切手、断连和报告/对弈切换时，只有对应 owner 可以写灯或清灯。沿用现有平台 `_hint_position_token` 的位置防护思路，规范 legacy、付费 `/hint/show` 和两个已保存报告的显式支招入口。物理请求使用已授权的对局/报告位置和当前灯位租约，禁止跨会话覆盖。用明确的来源标识（会话/当前局面，或报告类型、ID 与手数）取得可见候选并校验所有权、可读性与限制，公共请求体不以任意裸坐标当作授权。将 Golaxy `platforms.py:_maybe_show_hint` 也接入同一授权、排序、位置令牌与坐标契约，沿用原有报价、额度和非过期判定。枚举并迁移现有裸调用者，或限定其与新租约隔离，确保旧 `/hint/show` 或 `/hint/dismiss` 无法绕过租约。复盘用本地设备灯位租约，不能冒用对局识别绑定。设备忙时仅展示屏幕结果。只在当前有权限操作且实际拥有盘的设备上发送，复盘页面关闭/卸载或实体摆谱接管时交还灯位。浏览报告无需再次计费，禁止读取或展示进行中的受限对局分析。
- [ ] 将所有权落实在共享 `LedService` 的写入边界，用现有 `_intent_lock` 和 revision 在提交与执行时校验。分开对弈的灯光输出覆盖与识别暂停。支招期间，普通对局 tick 及定时重显不覆写候选灯，识别不断。提子、恢复、标定、摆谱和安全清灯保留现有优先级，换持有人时旧队列/亮度重显失效；校验 `/led/point`、`/led/points`、`/led/clear`、标定严格命令和识别端灯光掩码按同一所有权切换。每类竞争写入至少用一个代表性接管测试验证。
- [ ] 支招灯一次写入并常亮，复用 `LedService` 的 guidance 缓存、scale 和重显机制。可以把七种指导灯色加为有名字的 RGB，仍走 `set_points`，保留其他灯光和诊断使用 `set_rgb_points`。超时、更新、失效均不允许旧回调清掉新批次或因亮度变化复活旧灯。灯亮时保持相机和识别工作，沿用真实手遮挡/稳定门和亮点掩码。两种 worker 当前会在检测前掩掉被照亮的空交叉点，且确认可能不发出 `move_pending`。保留原手遮挡/稳定门。移动窗口用 `last_motion_at` 请求清灯后再等稳定无灯帧，另外必须用可观察提示点的石子证据路径处理无运动事件或低于阈值的实落，避免只依赖已被掩掉的 `move_pending`。固件 CLEAR 只在缓冲区清空，最后的 SHOW ACK 才表示灯已灭。以当前租约、连接和 `LedService.clear(strict=True)` 成功返回的 `shown_at` 为界，在两种 worker 清掉 ACK 前的待定检测、累积帧与掩码，只接受其后序号递进且已稳定的无灯样本。点亮时也检查同一批七灯最后 SHOW 的实际结果，保持指导灯调光缓存和队列回报，不能把 `strict=False` 的入队成功当硬件成功。设备离线按现有错误状态释放灯位并维持真实识别状态。保证「确认中」出现时灯、右表和棋盘候选已经收起。无须等待用户落在某个推荐位置。其他暂停原因和既有异常事件不受支招关闭影响。
- [ ] 测同批光色与坐标、调光更新一次不闪、旧定时器/请求晚到、Golaxy options 过期和 rebind、换局、手悬停、无明显运动的提示点实落、非候选实落、LED 关闭 ACK 滞后时的旧帧、取消、无相机、无 LED，以及已完成报告切手和卸载。运行 `uv run pytest tests/test_hint_api.py tests/test_physical_play_orchestrator.py tests/test_led_service.py tests/test_vision/test_hint_motion.py tests/web_ui/test_led_brightness_loop.py -q`。设备选择明暗两档，在 D10 等至少一个提示点上真实落子并复验两种颜色、遮挡后立即熄灯和一次确认。通过融合检查后提交此切片。

## Chunk 4: 需求四 · 首页棋盘、列表、全局数字与双端复盘进度

### Task 4.1: 三个首页预览尺寸与可读性

**修改文件**

`katrain/web/ui/src/kiosk/components/layout/{KioskLayout,GoConsoleRail}.tsx`、`katrain/web/ui/src/kiosk/pages/{KifuPage,ReportsPage,SettingsPage}.tsx` 的对应首页和设置入口、`katrain/web/ui/src/kiosk/pages/{kifuLibrary,personalGamesReviewed}.css`，沿用 `katrain/web/ui/src/kiosk/shell/{GoBoardSvg,KioskConsoleRail}.tsx` 和 `useBoardAppearance`。

- [ ] 在 1024 × 600 核对外框 272 × 272、盘面 248 × 248 CSS px。沿用三处设置页的同一实时材质源、亮度、边框与网格样式。对弈首页只有未接到镜像的诚实空盘及原状态，取消该首页 `.gob.is-muted` 的压暗显示。保持盘下现有文字、按钮、操作，其他使用此组件的课程、对局和棋谱详情保留自身样式。
- [ ] 名局和最近摆过列表沿用批准稿的字号层级，主要文字与搜索提示 22 px，次要内容 18 px。按批准稿统一名局/最近摆过的卡片结构、78 px 基础卡高与 8 px 间距，继续摆谱等引导清楚。复盘左栏 296 px，查询已经工作，保留并统一搜索字号。胜负与双方同排居中，结果下沿距卡片底边约 7 px。使用现有分页、选中、操作与状态映射。
- [ ] 在实际页面用两款木纹来回切换，检查三个首页尺寸与共同取色点；比对盘下动作、列表和复盘搜索。运行 `npm test -- src/kiosk/components/layout/GoConsoleRail.test.tsx src/kiosk/pages/ReportsPage.test.tsx src/kiosk/__tests__/SettingsPage.test.tsx`，与两个 1024 × 600 提案/现状对比。仅提交该切片文件。

### Task 4.2: 全局 Kiosk 数字字体

**修改文件**

`katrain/web/ui/src/kiosk-shell/{fonts,tokens}.css`、`katrain/web/ui/src/kiosk/typography/KioskTypographyContext.tsx`（只在需要 portal 作用域接线时）、`katrain/web/ui/src/kiosk/shell/GoBoardSvg.tsx`、`katrain/web/ui/src/components/{Board.tsx,live/LiveBoard.tsx}`（与 Task 3 串行合并）、使用显式字体的 Kiosk 图表及通用控件入口。

- [ ] 在 RK 上核实实际可用字形。批准预览用 Mac 自带的 **American Typewriter Condensed**。Apple 将它列为 macOS 字体，Monotype/ITC 提供单独的 Webfont 许可。发布前需取得覆盖目标设备/嵌入方式的来源或许可，并确认版本字形与批准稿匹配。如果暂时没有授权，继续其他任务，此项只做本机预览和兼容性验证，不从 Mac 拷系统字库到仓库或 RK，不默默用另一字体代替批准字形。[Apple 字体清单](https://support.apple.com/en-am/120414) · [ITC 字体来源](https://www.myfonts.com/collections/american-typewriter-font-itc)
- [ ] 使用字形作用域 `unicode-range: U+0030-0039` 的数字面，接在 Kiosk 正文字体、标题字体和等宽字体栈前，门户、SVG 刻度、Canvas 数字、报告进度和输入框也使用相同来源。Canvas 等数字面加载后重绘一次，并保留各自原有非数字字体。沿用现有字号和字体设置，中文与拉丁字母回到各自原字形。保留数值列的稳定宽度，检验该字体对 `tabular-nums` 的实际支持，必要时调整数值容器而保留字形。生产默认一个字体，预览的比较按钮仅用于设计审核。
- [ ] 在实际 Chromium 验证时钟、日期、页码、成绩、手数、棋盘刻度/编号与报告进度，切换文楷和黑体保持数字字形一致。跑 `npm test -- src/kiosk/__tests__/SettingsPage.test.tsx` 与 `npx playwright test --config=playwright.visual.config.ts tests/kiosk-font-routing.spec.ts --workers=1`。设备离线启动、字体加载和终端 1024 × 600 无裁切通过后提交此切片。

### Task 4.3: Kiosk 和 Galaxy 复盘卡片

**修改文件**

`katrain/web/ui/src/features/report/reportModel.ts`、`katrain/web/ui/src/features/report/{ReportProgressColumn.tsx,reportProgress.css}` 的相关消费者、`katrain/web/ui/src/kiosk/pages/ReportsPage.tsx`、`katrain/web/ui/src/kiosk/pages/personalGamesReviewed.css`、`katrain/web/ui/src/galaxy/components/report/ReportGameCard.tsx`、`katrain/web/ui/src/galaxy/pages/report/ReportsPage.tsx` 和现有 i18n 词条。

- [ ] 由 `presentReportTier` 派生唯一的卡片活动状态。一起调整 `katrain/web/ui/src/api/reportApi.ts`、`katrain/web/ui/src/features/report/useReportTasks.ts` 对 `authorizing` 的识别与轮询。历史重复活动按 running 优先、同状态按开始时间/ID 稳定选出唯一展示项，仍保留成品可访问。批准效果是通栏，运行中的卡片背景以真实 `clamp(analyzed/total, 0, 1)` 比例从左填色。保留卡片自己的主题、胜负、点击区、选中边框和删除动作。去掉独立右栏，充电动效用柔和扫光（Kiosk 预览 2.8 秒，Galaxy 预览 3.4 秒）、只在已完成区域，放在文字下层并裁剪卡片圆角。支持减少动态效果，仅保留静态填色。实现时复用两端共享的活动档位、可达文案和填色实现，避免删除其他仍在用的通用能力。
- [ ] 运行提示按「深度报告 正在分析72/241」或相同格式的「普通报告」，不附加「手」及独立百分比角标。排队、失败、完成显示原来对应状态，分析 0 手可显示状态及 0% 填色而不假装成功。两个页面相关入口统一「深度报告」的译名，保留后台 `deep` 标识和计费档位。某一档待执行或运行期间，禁用另一档的新建/重试，已完成另一档可继续查看。服务端冲突响应触发当前列表刷新和可理解提示。列表 hook、会员预估/付费入口以及个人报告详情的直接强制重算/重试统一识别 `report_game_busy`，保持报价与已授权回执。
- [ ] 先核对实际 Galaxy fixture 的 1440 × 900 分析中/报告菜单，保留 Galaxy 宽屏和移动端原列表布局；等 Galaxy 视觉确认，再接入真实进度。Kiosk 用已确认的 1024 × 600 比较，核对减少动效及各种报告状态。运行 `npm test -- src/features/report/reportModel.test.ts src/features/report/ReportProgressColumn.test.tsx src/kiosk/pages/ReportsPage.test.tsx src/galaxy/components/report/ReportGameCard.test.tsx src/galaxy/pages/report/ReportsPage.test.tsx`。无旧右栏占位、只有 running 有效果、点击和键盘操作均可用后提交。

### Task 4.4: 同局报告服务端互斥

**开工条件**

用户确认 Galaxy 实际页面 fixture，且两端确认共享报告状态、HTTP 409、刷新与恢复契约。

**修改文件**

`katrain/web/api/v1/endpoints/reports.py`、`katrain/web/core/billing_operations.py`、`katrain/cron/jobs/report_analyze.py`，以 `katrain/web/core/repository.py` 和 `tests/web_ui/test_remote_report_methods.py` 核对远端 dispatcher。前端当前只按各档位禁用，legacy 创建查询也按 `report_type`，因此需要服务端约束。

- [ ] 在现有权威数据库事务中按同一 `user_game_id` 串行化普通/深度的新建与重试，报告写入事务统一先取现有 PostgreSQL admission advisory xact lock，再沿用用户、账务操作、游戏或任务行的既有顺序；worker 认领在取任何会阻塞的新行锁之前取得同一 admission lock。legacy 走现有 `billing.reserve_in_transaction` 合并占位、预扣及 pending 发布，避免内部 commit 释放锁；保留旧 authorizing 的恢复与失败数据。保持旧的同幂等键返回和已完成报告查看行为。新任务遇到同局另一活跃任务，在持锁范围内返回 HTTP 409 与稳定的 `report_game_busy` 错误码。活动范围含 authorizing、pending、running。会员的守卫在合法幂等重放、已拥有结果和报价校验之后，在通用 `_check_slots`、legacy 全局忙碌判断及资金/资格分配之前。legacy 剩余手数重新预扣与任务状态转换在同一事务中完成，避免中间 commit 逃逸；已有 failed 任务保留历史和重试语义。创建竞争的失败方无新增扣费、名额占用或无法完成的预授权。Force 和 retry 都必须过同一守卫。不要在盒端复制云端的权威状态决策。
- [ ] 处理发布前遗留的同局待处理任务。worker 在 admission 锁内通过同局 running 排除条件挑选 pending，取得当前 task 并在设 running 前复查，跳过被挡的旧任务继续其他可认领任务。进程滚动发布时，先保证所有 report worker 都遵守同一认领规则，再开放新版入口。核对 `_reset_stale_tasks`、`_reset_runtime_stale_tasks`、`_process_task`，恢复不得撤销其他 worker 正在执行的有效 claim。`katrain/cron/jobs/requeue_reports.py --commit` 同样在 admission 锁内核对活动任务，冲突时跳过，禁止先删已有逐手数据再检查。优先保留单实例恢复模型并避免新旧 worker 重叠，现有多实例若并行则用现有 generation 机制扩及 legacy 的 claim 与写入，拒绝旧尝试重新置 running 或写入结果。先前已完成的报告继续可读。启动前对现网 running 冲突作只读核查，若已有跨档同时运行，等待自然收尾或与用户确认逐项处理；不批量删除历史报告或覆盖已结算记录。
- [ ] 在 `tests/web_ui/test_membership_reports_pg.py` 做独立 PostgreSQL 双连接并发测试，覆盖 normal/deep 同局、同幂等重放、create/retry 交叉、worker 对历史双 pending 的认领、维护重排先查再改，以及不同用户/不同局的合法并行。同一用户不同局仍遵循现有会员并发和队列规则。补 `tests/web_ui/test_reports_api.py`、`tests/web_ui/test_report_retry_authorization.py`、`tests/web_ui/test_remote_report_methods.py` 的兼容和代理断言。用已有 PG 测试 fixture 运行 `uv run pytest tests/web_ui/test_membership_reports_pg.py tests/web_ui/test_reports_api.py tests/web_ui/test_report_retry_authorization.py tests/web_ui/test_remote_report_methods.py -q`，以未跳过并发用例作为验收。确认付款/结算原行为和报告可见性后提交切片。

## 计划复核记录

- 第一轮独立 Sol Max 评审后，补齐批量标定防漂移、付费候选存储与两个画布入口、亮点漏检、报告幂等和预扣、前端 authorizing 与重试。
- 第二轮独立 Sol Max 评审后，补齐共享串口写入边界、最终 SHOW ACK、新鲜无灯帧、Golaxy options 所有权、Galaxy 确认门槛和维护命令的互斥。

## 集成验收

- [ ] 分支合并后跑上述聚焦测试、`npm run build:smartbox-kiosk-2d` 与常规 `npm run build`。记录基线失败、已跑环境、跳过的前置条件及剩余设备验收。
- [ ] 分别在真实围棋和五子棋设备确认一次点灯；围棋用真实候选、棋谱和相机验收手数端点、常亮与真实落子。核对 Kiosk 和 Galaxy 在同一已登录测试局看到同一真实报告进度与状态，并验证同时发起两档时只有获准的一档执行。视觉通过以对应设备视口为准。
- [ ] 移除临时 fixture 与调试入口，核对实际前后端联通；由独立 Sol Max 代码评审，逐项修复并重验至通过。只有收到集成与发布指令时才执行仓库 `AGENTS.md` 中从 feature branch 到 `develop`、SmartBox vendor pin、两台生产服务及实机验证的顺序。

## 本地实现与验证

Galaxy 1440 × 900 复盘提案已获用户确认。代码在 `fix/kiosk-ui-debug` 合入至 `1fd54cf3b`，独立 Sol Max 最终复审通过。复审修正了换手时旧灯光写入、熄灯未确认前的识别门、发布盘面时的锁序、报告灯与标定争用，以及数据库分析器重叠启动。

- 最终集成验证通过 697 项 Python 测试，包含实际本地 PostgreSQL 的报告并发与授权测试。通过 440 项定向 Vitest 和 12 项 Chromium 测试，围棋常规和 SmartBox 严格 Kiosk 构建通过。
- 五子棋使用隔离的 SmartBox 工作树指向同一 KaTrain 候选源码。五子棋 UI 的 19 项测试和构建通过。相机适配测试 56 项通过，另有一项无相机开局测试返回 422，在原 vendor pin 亦复现。固件源的 MAX_ON 为 200，现网固件、电流和设备上的标定耗时仍待确认。
- Mac Chrome 已确认 American Typewriter Condensed 两个字面实际命中，切换中文字体后数字字形仍独立。RK 需取得可供设备使用的字形并进行离线验收。
- 既有个人报告视觉步骤与六项付费权限 fixture 初始化问题在基线上已复现。实机仍待验收围棋、五子棋五灯标定和真实支招落子。
