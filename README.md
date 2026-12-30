# CatTrace · 猫迹

> 看见每一只猫，守护每一个家。

**面向流浪动物科学救助的开源 AIoT 项目**

CatTrace 探索将计算机视觉、智能终端、边缘计算和数字化平台相结合，为猫咪个体识别、科学 TNR（Trap-Neuter-Return）和社区协同救助提供技术支持。项目当前处于 MVP 阶段，核心 Web 平台与树莓派端真实 AI 识别链路均已可用：YOLOv8n 检测 + 档案特征匹配 + 剪耳/花色辅助 + 直播识别框与识别历史已跑通并接入网页，现场可为陌生猫多帧建档。

---

## 项目愿景与目标

- **猫咪视觉识别与档案管理**：探索通过摄像头采集图像，辅助识别猫咪个体并建立数字化档案。
- **TNR 科学救助辅助**：辅助判断猫咪绝育状态（剪耳标记），为 TNR 决策提供参考信息。
- **智能摄像头与边缘计算**：在树莓派等边缘设备上运行图像采集和推理流程。
- **数据积累与自主学习**：通过人工反馈和数据积累，逐步探索识别模型的持续优化路径。
- **社区协同救助**：提供投喂记录、健康跟踪、领养管理等数字化支持，促进救助信息透明可追溯。

> ⚠️ 本项目中 AI 模型的输出均为辅助参考，不能直接替代人工核验和专业判断。涉及真实救助决策时，不应仅凭未经验证的 AI 结果采取不可逆操作。

## 四大核心能力

### 一、智能视觉识别

CatTrace 有两条视觉识别入口：**树莓派实时识别**（`scripts/pi_phone_demo.py`，真实模型，已上线）和 **CatVision 通用流水线**（`pipeline/runner.py`，契约层，仍以 Mock 跑通全链路）。

| 环节 | 当前状态 | 说明 |
|------|---------|------|
| 摄像头图像采集 | ✅ 已实现 | 支持 CSI、USB、RTSP、文件回放、合成数据源五种接入方式；树莓派实时服务使用 USB 彩色画面 |
| 猫检测与个体档案匹配（Pi 实时） | ✅ 已实现 | YOLOv8n（320 输入 `models/yolov8n_320.onnx`）检测猫并输出 bbox；`modules/catface/gallery.py` 用 `color_features.onnx` 的 1295 维 GAP 特征 + 花色/颜色统计比对 `models/cat_gallery.json`（当前 7 只猫）；支持 3 帧均值现场建档与陌生猫一键建档。**不是通用猫脸 ReID**，只识别已建档猫，见 [docs/cloud-deepseek.md](./docs/cloud-deepseek.md) |
| 猫脸关键点与个体识别（`pipeline` 契约层） | ⏳ 占位实现 | `contracts/` 接口协议已定义，`PIPELINE OK` 全链路验证默认用 Mock 跑通 |
| 剪耳（绝育）识别 | 🔶 可运行基线 | `modules/earnotch:EarNotchModel` 已接入 ONNX 模型（整图级二分类 + 左右耳启发式），convnext_tiny288 权重 test acc 0.896；树莓派实时服务默认加载 cater 裁剪版 `models/tnr_best.onnx`。**不是** ROI 分类，见 [docs/earnotch.md](./docs/earnotch.md) |
| 花色识别 | ✅ 已实现 | `modules/catface/color_classifier.py` + `models/color_best.onnx`（7 分类），Pi 实时链路按检测框裁剪后推理 |
| 识别历史与去重 | ✅ 已实现 | `modules/history.py` 原子写盘 `data/cat_history.json`，同一只猫 60 秒冷却去重，按天汇总并区分档案猫与陌生猫来访次数；`/history` 与网页 `/api/live/history` 可查 |

**重要说明**：`pipeline` 契约层的猫脸检测仍是占位实现，`PIPELINE OK` 默认用 Mock；但树莓派实时识别已经用真实 YOLO + 档案特征模型跑通，两者入口不同。剪耳模块需要猫脸关键点才能裁耳，因此 `pipeline` 单独跑时用 `--catface mocks:MockCatFaceModule` 提供合法关键点；Pi 实时链路则直接用 YOLO 检测框裁剪 ROI。云端视觉复核（`deepseek-flash`）默认为关闭状态，避免持续消耗 API，可按 [docs/cloud-deepseek.md](./docs/cloud-deepseek.md) 显式开启。

### 二、科学 TNR 辅助

TNR（Trap-Neuter-Return）是国际通行的流浪猫科学管理方法。CatTrace 尝试通过技术手段辅助 TNR 流程：

- **剪耳状态判断**（可运行基线）：通过 `modules/earnotch:EarNotchModel` 判断猫咪是否已绝育。当前是用整图训练的过渡模型（convnext_tiny288：test acc 0.896，未绝育被判已绝育 7.4%；树莓派默认的 resnet18：0.750 / 33.3%，Pi 实时服务加载 cater 裁剪版 `tnr_best.onnx`），左右耳为启发式判断；接真 ROI 后必须重训并重校阈值，详见 [docs/earnotch.md](./docs/earnotch.md)。
- **猫咪档案管理**：`models/cat_gallery.json` 保存每只猫的多帧特征均值与花色（当前 7 只：咪咪、小黑、雪球、大橘、小白、大黄、哈哈），`data/cat_history.json` 保存到访识别历史；Web 平台另记录基本信息、健康数据、绝育状态和互动历史。
- **TNR 决策逻辑**：当系统收到疑似未绝育的识别结果（置信度 ≥ 0.80）时，基于预设规则生成 TNR 任务建议。当前该流程使用 Mock 模拟输入驱动，识别结果不代表真实 AI 判断；系统不能独立作出最终救助决策，所有建议须经人工确认后执行。
- **救助记录追溯**：投喂、举报、医疗等全链路数据透明可追溯。

> ⚠️ 当前 TNR 任务建议完全基于规则引擎和 Mock 模拟输入生成，不涉及真实 AI 识别。系统在置信度不足时不会做出结论，而是保留待人工确认状态。任何 TNR 救助决策均应以现场人工核验和专业判断为准，系统不应被视为独立的决策依据。

### 三、智能设备与边缘计算

CatTrace 的 CatVision 模块设计为在树莓派等边缘设备上运行：

- **多源摄像头接入**：支持 CSI（树莓派官方摄像头）、USB、RTSP、文件回放和合成数据源，对下游统一为 `FramePacket` 接口（"源等价"原则）。
- **帧率控制与内存管理**：通用流水线固定 2~3 fps 抽帧、帧暂存内存盘（`/dev/shm`）保留最近 120 帧；树莓派实时服务把采集推流与 AI 推理解耦（直播 24 fps 小帧、推理 1 fps，互不拖累），并用 v4l2 锁定 4000K 白平衡避免自动白平衡漂移。
- **模块化流水线**：采集 → 识别 → 聚合 → 决策 → 事件总线，各环节通过 `contracts/` 接口契约解耦。
- **网页实时直播与识别叠加**：树莓派把 USB 彩色画面推成 MJPEG（`scripts/pi_phone_demo.py`），`/stats` 输出当前 bbox、识别结果与实测节点温度，Flask 用同源 `/api/live/*` 代理给首页与 `/live` 直播页；支持识别框叠加（绿=已匹配 / 黄=待确认 / 橙=未建档）、真实识别历史、今日统计、陌生猫一键建档；断流或画面冻结时自动退回占位动画。详见 [docs/live-stream.md](./docs/live-stream.md)。

**树莓派实测记录**（树莓派 4B，1GB 内存，USB 彩色摄像头，5V/3A 稳定电源）：

| 项目 | 实测结果 |
|------|---------|
| 实时直播 | MJPEG 24 fps（小帧缩放 0.75、JPEG q60），与识别帧率解耦 |
| 实时识别 | 1.0 fps（YOLOv8n 320 输入 0.30s/帧，640 版 1.14s/帧）；16 张猫图召回 14 张（640 版 13 张），无猫帧无误检 |
| 资源与温度 | CPU 约 100%，节点温度 53~66°C，供电稳定 `throttled=0x0` |
| 历史 Mock 基线 | 合成源 `PIPELINE OK`（60 帧约 20 秒）；CSI 全链路（Mock 模型）10 帧约 9 秒 |
| 单元测试 | CI 全绿，以 `pytest -q` 为准 |

> 旧版供电欠压（`throttled=0x50005`）已在更换 5V/3A 电源后消除；上表历史 Mock 基线仅用于契约层验证，实时识别性能以真实模型实测为准。

### 四、自主学习与持续优化

CatTrace 将自主学习与持续优化作为重要的技术发展方向，目标是建立一条从数据采集到模型迭代的完整闭环。

> ⚠️ **以下是当前实现与目标架构相结合的技术路线，不代表完整闭环已经交付。**

#### 目标流程与当前状态

| 环节 | 说明 | 当前状态 |
|------|------|---------|
| **数据采集** | 从摄像头收集图像帧，附带时间戳和来源信息 | ✅ 已实现：`scripts/record_frames.py` 可录制图像序列及元数据 |
| **AI 识别** | 对采集图像进行猫脸检测和个体识别 | 🔶 部分实现：Pipeline 框架就绪，真实模型待开发（当前使用 Mock） |
| **人工反馈与纠错** | 记录人工核验的正确识别结果 | ✅ 已实现：`POST /api/learning/feedback` API + 持久化 |
| **样本整理** | 建立带来源、标签和质量检查的数据集 | 📋 规划中：帧录制工具已有，标注与质量检查流程待建立 |
| **效果评估** | 使用独立测试数据评估模型表现 | 📋 规划中：独立评估体系待建立 |
| **模型迭代** | 根据评估结果进行模型训练或优化 | 📋 规划中：`retrain()` 当前仅执行规则重扫描 |
| **版本验证** | 通过必要测试后再部署新版本 | 📋 规划中：模型版本管理和回滚机制待建立 |
| **部署与回退** | 部署新模型，出现异常时回退到已验证版本 | 📋 规划中：模型部署与回退流程待建立 |

#### 当前已实现的基础能力

- **猫咪行为画像**：基于投喂记录统计每只猫的活跃时段、进食频率和趋势变化。
- **用户行为画像**：分析用户关注偏好、活跃时间和参与程度。
- **异常检测与健康评分**：基于统计规则发现投喂异常，生成 0~100 分的健康评分。
- **反馈记录**：通过 API 记录识别纠错反馈，统计反馈正确率。
- **模块化接口契约**：摄像头、视觉识别、决策和事件存储等环节通过契约解耦。

#### 当前限制

- `SelfLearningEngine` 基于 Python 标准库的统计规则引擎，不等同于机器学习模型。
- `retrain()` 方法执行数据重新加载和规则检测，不是真正的模型训练。
- 尚无完整的数据标注与质量管理流程、独立模型评估体系、模型版本管理或审核发布机制。
- MVP 阶段不进行未经审核的在线深度学习。

详见 [docs/self-learning.md](./docs/self-learning.md)。

---

## 自主学习闭环图示

> 📌 **此图是当前实现与目标架构相结合的路线图，不是完整闭环已经交付的声明。**

```mermaid
flowchart LR
    A["✅ 数据采集"] --> B["🔶 AI 识别"]
    B --> C["✅ 人工反馈"]
    C --> D["⬜ 样本整理"]
    D --> E["⬜ 效果评估"]
    E --> F["⬜ 模型迭代"]
    F --> G["⬜ 验证与部署"]
    G --> A
```

| 标记 | 含义 |
|------|------|
| ✅ | 当前已实现 |
| 🔶 | 部分实现（框架就绪，核心待补） |
| ⬜ | 规划中或尚未实现 |

---

## 自主学习技术原则

- **自主学习不是模型无约束地自动修改自身。** 任何规则参数或模型权重的变更，必须经过人工审核后才能生效。
- **人工反馈应经过必要的质量检查。** 不确定或有争议的反馈应标记并单独处理。
- **训练数据和独立测试数据应合理区分，** 避免数据泄漏导致评估失真。
- **模型升级前应进行效果评估和必要验证。** 不采用未经验证的自动模型更新机制。
- **不确定的识别结果允许进入待人工确认状态。** 宁可不做结论，也不要在低置信度时给出错误判断。
- **涉及真实救助决策时，不应仅凭未经验证的 AI 结果采取不可逆操作。**
- **图像和救助记录应考虑隐私、访问权限与数据安全。**

---

## 项目进展

| 能力项 | 状态 | 说明 |
|--------|------|------|
| 摄像头采集（CSI/USB/RTSP/文件/合成） | ✅ 已实现 | 五种数据源均已实现，Pi4 CSI 实测通过 |
| 猫/非猫分类 | 🔶 部分实现 | `models/cat_vs_notcat.onnx` + `CatClassifier` 可用，但只被演示脚本调用，未接入 pipeline |
| 猫检测与个体档案匹配（Pi 实时） | ✅ 已实现 | YOLOv8n 320 + `color_features.onnx` GAP 特征/花色比对，7 只猫档案，3 帧均值建档与陌生猫一键建档；仅识别已建档猫，非通用猫脸 ReID |
| 猫脸识别（`pipeline` 契约层 ID + 关键点） | ⏳ 占位实现 | 接口协议已定义，`pipeline` 默认用 Mock 跑通链路 |
| 剪耳识别（绝育状态） | 🔶 可运行基线 | `modules/earnotch:EarNotchModel` + ONNX 权重；整图级二分类，左右耳为启发式，Pi 实时链路按 YOLO 检测框裁耳 |
| 投票聚合与结果稳定 | ✅ 已实现 | 跨帧多数票聚合，防抖、多猫拒绝等逻辑完备 |
| TNR 决策逻辑 | ✅ 已实现 | 基于规则引擎生成投粮和 TNR 任务建议，当前使用 Mock 输入驱动 |
| 人工反馈记录 | ✅ 已实现 | 反馈 API + JSON 持久化 |
| 猫咪/用户行为画像 | ✅ 已实现 | 基于统计规则的行为分析和健康评分 |
| 图像帧录制工具 | ✅ 已实现 | `scripts/record_frames.py` 可录制帧序列及元数据 |
| 模型训练（真实 ML） | 📋 规划中 | `retrain()` 当前仅执行规则重扫描 |
| 模型效果评估 | 📋 规划中 | 独立评估体系待建立 |
| 模型版本管理 | 📋 规划中 | 版本记录和回滚机制待建立 |
| 自动化模型更新 | 📋 规划中 | MVP 阶段不做自动模型更新 |
| 树莓派部署 | ✅ 已实现 | Pi 4B 上运行 `catvision-camera.service`（8000 端口，真实 YOLO + 档案 + 剪耳 + 花色）与 `cattrace-web.service`（5000 端口主站/代理），均为开机自启；5V/3A 供电 `throttled=0x0`，见 [实测记录](./docs/pi-kiosk-实测记录.md) |
| 网页实时直播（MJPEG 同源代理） | ✅ 已实现 | 树莓派 `/stream` → Flask `/api/live/*` → 首页与 `/live` 直播间；24 fps 推流，断流/冻结自动回退，未配地址时整体关闭 |
| 实时识别历史与现场建档 | ✅ 已实现 | `/api/live/history`、`/api/live/register` 与 `/stats` 识别框/节点温度接入直播页；档案库 `models/cat_gallery.json` 与历史 `data/cat_history.json` 本地持久化 |
| 云端视觉复核（可选） | 🔶 可选、默认关闭 | `modules/cloud/deepseek_vision.py` 支持 `deepseek-flash` 复核，未配置时 `/api/cloud/analyze` 返回 503，见 [docs/cloud-deepseek.md](./docs/cloud-deepseek.md) |
| 与 Flask 平台联调 | 🔶 部分实现 | 直播画面、识别框、真实识别历史、现场建档与节点温度已接入 Web 平台；CatVision 契约层的 `DetectionEvent` 与剪耳结论尚未接入 Web 平台 |

> 状态说明：✅ 已实现 · 🔶 部分实现 · ⏳ 占位实现 · 📋 规划中 · ❓ 待验证

---

## 如何体验项目

### 在线体验（无需安装）

最新网页已上线，直接访问：**<https://cattrace.onrender.com>**

> 免费托管，首次访问约 30~60 秒冷启动；数据为演示用，会定期重置。

### Flask Web 平台（本地运行）

```bash
python --version   # 需要 3.10+（见 pyproject.toml 的 requires-python）
pip install -r requirements.txt
python app.py
# 浏览器打开 http://localhost:5000
```

页面路由：`/`（首页）、`/cats`（猫咪档案）、`/diary`（日记）、`/adopt`（领养中心）、`/live`（直播页）、`/dashboard`（财务看板）。

摄像头画面接进首页直播间是**可选**的，不配也能正常跑（显示占位动画）：

```bash
# 树莓派上启动实时识别与直播服务（USB 彩色 → YOLOv8n 320 + 档案匹配 + MJPEG）
python scripts/pi_phone_demo.py --source usb --rotate 0 --port 8000 \
  --fps 1 --stream-fps 24 --stream-quality 60 --stream-scale 0.75 \
  --threads 2 --earnotch auto --earnotch-model models/tnr_best.onnx --no-tta \
  --detector yolo --detector-model models/yolov8n_320.onnx \
  --color-model models/color_best.onnx --gallery models/cat_gallery.json --wb-temp 4000

# 在跑 Flask 的那台机器上带地址启动
export CATTRACE_LIVE_URL=http://<树莓派IP>:8000/stream
export CATTRACE_LIVE_STATS=http://<树莓派IP>:8000/stats        # 可选：识别徽标/识别框/节点温度
export CATTRACE_LIVE_SNAPSHOT=http://<树莓派IP>:8000/snapshot.jpg  # 可选：首屏单帧
export CATTRACE_LIVE_HISTORY=http://<树莓派IP>:8000/history    # 可选：真实识别历史与今日统计
python app.py
```

`/api/live/info` 会自动推导 `history_url` / `register_url`；直播页「给它建档」按钮经 `POST /api/live/register` 转发到树莓派 `/cat/register`。树莓派常驻单元见 [deploy/catvision-camera.service](./deploy/catvision-camera.service)（`catvision-camera.service` 与 `cattrace-web.service` 均开机自启）。

完整链路、systemd 常驻和排障见 [docs/live-stream.md](./docs/live-stream.md)。

> 手边没有树莓派时，可以先用 `python scripts/mock_live_source.py --port 8100` 起一个假摄像头，
> 把 `CATTRACE_LIVE_URL` 指到 `http://127.0.0.1:8100/stream`，就能验证「Flask 代理 → 网页直播间」整条链路。
> 注意：GitHub Pages 上的静态版没有后端代理，接摄像头必须打开 Flask 版的 `/live`。

### CatVision 全链路验证（无需摄像头）

```bash
pip install -e ".[dev]"
pytest -q
python -m pipeline.runner --source synthetic:60 --mock-all   # 看到 PIPELINE OK 即通过
```

> **当前限制**：`--mock-all` 使用 Mock 猫脸与 Mock 剪耳。剪耳模块已有真实 ONNX 模型，
> 可用 `--catface mocks:MockCatFaceModule --earnotch modules.earnotch:EarNotchModel` 跑真实推理；
> 真实猫脸检测模型仍在开发中，详见 [docs/earnotch.md](./docs/earnotch.md)。

### 五层验证脚本

一条命令自证「摄像头接入 + 模块联调」是否打通（五层验证，逐项 PASS/FAIL）：

```bash
python scripts/verify_catvision.py
```

没有摄像头的开发机 L1~L4 全绿、L5 自动 `[SKIP]`；树莓派插着 CSI 摄像头时 L1~L5 全绿。
判据和实测记录见 [docs/验证指南.md](./docs/验证指南.md)。

### 离线版网页（双击即开，无需安装）

仓库根目录的 `index.html`、`live.html`、`cats.html`、`adopt.html` 就是**最新网页的离线版**：
由 `scripts/build_offline_site.py` 从 `templates/` + `static/` 导出，并把 `/api/*` 接口数据
打包进 `static/js/offline-mock.js`，所以双击就能看到带数据的完整页面 —— 不需要 Python、
不需要后端、也不需要联网。在线预览：<https://chenglian07.github.io/CatTrace/>。

投喂、领养申请这类写操作在离线版里只给成功提示，不会真的写入数据。

网页改完后重新导出一份：

```bash
python scripts/build_offline_site.py
```

> `demo.html` 是最早的产品原型静态页（旧版界面），仅作历史对照保留，已不代表最新界面。
> 两者的区别与使用方式见 [docs/demo-guide.md](./docs/demo-guide.md)。

---

## 文档索引

### 核心文档

| 文档 | 内容 |
|------|------|
| [docs/user-guide.md](./docs/user-guide.md) | 用户说明书（面向使用者与评审） |
| [docs/api.md](./docs/api.md) | REST API 完整接口文档 |
| [docs/self-learning.md](./docs/self-learning.md) | 自学习模块：目标、边界、数据闭环、评价指标 |
| [docs/earnotch.md](./docs/earnotch.md) | 剪耳识别：模型能力、阈值策略、指标与已知局限 |
| [docs/pi-kiosk.md](./docs/pi-kiosk.md) | 树莓派桌面 kiosk：双击图标全屏看摄像头 + 剪耳（绝育）判定 |
| [docs/live-stream.md](./docs/live-stream.md) | 树莓派摄像头接入网页直播间的完整链路与部署说明 |
| [docs/cloud-deepseek.md](./docs/cloud-deepseek.md) | 云端视觉复核（deepseek-flash）：显式启用、成本与边界（默认关闭） |
| [docs/roadmap.md](./docs/roadmap.md) | P0-P3 路线图与远期规划 |
| [docs/business-plan.md](./docs/business-plan.md) | 市场分析、技术方案、产品范围 |
| [docs/demo-guide.md](./docs/demo-guide.md) | 离线版网页（双击即开）与 demo.html 使用说明 |
| [docs/验证指南.md](./docs/验证指南.md) | 摄像头接入 + 模块联调五层验证说明 |
| [docs/pi-kiosk-实测记录.md](./docs/pi-kiosk-实测记录.md) | 2026-10-31 实测：kiosk 部署、已修问题、摄像头 CSI 超时 |
| [docs/接手流程.md](./docs/接手流程.md) | 新成员必读：环境搭建、分工、PR 流程 |

### CatVision 模块文档

| 文档 | 内容 |
|------|------|
| [README-catvision.md](./README-catvision.md) | CatVision 树莓派 AI 识别模块总览 |
| [docs/接口规范.md](./docs/接口规范.md) | 字段级接口说明 |
| [docs/联调checklist.md](./docs/联调checklist.md) | 联调检查表 |
| [docs/验收记录.md](./docs/验收记录.md) | 实测数据与验收记录 |
| [docs/部署.md](./docs/部署.md) | 树莓派环境搭建与故障排查 |
| [docs/camera-selection.md](./docs/camera-selection.md) | 摄像头选型决策 |

---

## 参与项目

无论你是开发者、设计师还是志愿者，都可以通过以下方式参与 CatTrace：

| 方向 | 说明 |
|------|------|
| 摄像头接入与边缘计算 | 完善树莓派部署、优化采集性能、适配更多摄像头型号 |
| 视觉识别与模型评估 | 开发猫脸识别和剪耳识别模型、建立评估基准 |
| 反馈纠错与数据质量管理 | 设计标注流程、建立数据质量检查规范 |
| 自主学习机制研究 | 探索模型迭代策略、版本管理和安全部署流程 |
| 测试、文档与真实场景验证 | 完善测试覆盖、改进文档、组织实地试点 |

详细的开发环境搭建、分工和 PR 流程见 [docs/接手流程.md](./docs/接手流程.md)。

---

## 项目前身（1.0 存档）

CatTrace 的前身是个人项目阶段的「城市流浪猫计划」（仓库 [chenglian07/mao](https://github.com/chenglian07/mao)）：单体 Flask 平台，无 AI 能力。演进为小组项目后，代码与文档在本仓库重组为「Web 平台 + CatVision 子系统」。

早期协作者快照（原 `collaborators/mao-main`、`collaborators/项目猫-MVP`）已从工作区移除，需要时可用 `git log --all -- collaborators/` 或 `git checkout <commit> -- collaborators` 从历史中取回。

---

## 许可证

本项目以 [MIT 许可证](./LICENSE) 发布：可以自由使用、修改、分发，包括商业用途，
只需在副本中保留版权声明与许可声明。

---

CatTrace 项目组 -- [chenglian07/CatTrace](https://github.com/chenglian07/CatTrace)