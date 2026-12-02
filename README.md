# FaceFlow · Codex 主控的媒体加工自动化原型

这是一个由 Codex 主控的独立媒体加工项目。Windows x64 CPU 运行环境安装在项目根目录 `.runtime/`，包含 Python、FaceFusion、模型、依赖和 FFmpeg。所有运行路径相对于项目根目录解析。

## 当前能力

| 能力 | 状态 |
| --- | --- |
| Fireplay 需求发现 | Codex 宿主可通过已有 MCP 只读查询；本项目可登记返回的需求摘要 |
| 需求理解 | Codex 阅读正文，登记业务路线、缺失信息和依据 |
| 持久化、去重、版本更新 | 已实现 SQLite 账本 |
| PFR 审核 | 已授权原片通过原有 MCP 提交单脸裁图并保存逐张回执 |
| 视频预分析 | 本地检测镜头切点、稀疏采样、逐脸分组和失败后换帧复测 |
| FaceFusion | 3.9.2、Python 3.12.13、FFmpeg 7.1.1，项目内 CPU 环境 |
| 端到端测试 | 固定虚构工单、内置虚构素材、实际本地视频渲染、音视频检查和回执 |
| 真实本地预览 | 单命令筛查、按命中换脸、回贴原片并验证音视频 |
| 平台交付 | 独立授权流程 |
| 定时任务 | 已提供只读巡检提示词；尚未安装或启用 |

## 运行

Windows x64，首次安装需要互联网访问及足够的磁盘空间。以项目根目录为工作目录。

```powershell
.\setup.ps1
.\run.ps1 doctor
.\run.ps1 demo-media
.\run.ps1 report
```

`setup.ps1` 按 `config/runtime.json` 中的固定版本、官方来源和 SHA-256 安装运行库及模型，按 `config/requirements-windows-cpu.lock` 安装已锁定的 Python 包。安装完成后的启动入口只使用项目自带的解释器。

`doctor` 核对运行时文件及源码版本，缺件或版本不符时以非零状态退出。实际推理验证以 `demo-media` 的运行回执为准。

如需连接已授权的 PFR，在 `config/settings.local.json` 中写入 `{"pfr":{"endpoint":"https://your-authorized-pfr.example/mcp"}}`。该文件由 Git 忽略。`.\run.ps1 pfr-probe` 发送纯白 PNG 验证连通及 `NO_FACE` 回执结构。

`demo` 验证虚构需求账本及模拟回执。`demo-media` 在 `runs/demo/media/` 下创建独立运行目录，生成测试输入视频，用 FaceFusion 实际渲染，然后用 FFprobe 校验视频和音频，写入本地 `receipt.json`。该命令使用固定的生成式人物图像。

`.\run.ps1 presets` 列出内置虚构头像，也可按角色设定、年龄、外观和脸型筛选。用 `.\run.ps1 demo-media --preset portrait-01` 或 `.\run.ps1 demo-targets --preset portrait-01` 实际试换。省略 `--preset` 时使用原版默认头像。演示回执记录素材 ID、相对路径和 SHA-256。素材矩阵和筛选参数见 [虚构演示素材](fixtures/demo/README.md)。

`.\run.ps1 sample-shots --file .\inputs\example.mp4` 在本地找出画面切点，每段取一张中间帧，并在 `runs/review/SHOTS-*/` 保存截图和 `shots.json`。Codex 结合原片和截图检查切点与人物变化。同一镜头内出现其他人物时，可加 `--person-change-at 3.5` 按秒补一个边界，参数可重复使用。闪光与快速运动可能误触发切点，渐变与同镜头换人需要结合原片复核。此命令只生成本地审查材料。

`.\run.ps1 demo-targets --pfr` 用两段时长不同、人物左右换位的虚构镜头验证流程。FFmpeg 按切点取样，FaceFusion 在代表帧中逐脸裁图。PFR 通过原有 MCP 接收这些裁图，FaceFlow 按批次索引和 `client_id` 将回执对应到原帧及脸框。演示使用预先确定的虚构目标与内置默认替换图，验证目标换位后仍能正确替换。移除 `--pfr` 可单独复跑本地选脸测试。`SIM-TARGETS-*` 目录保存抽帧清单、逐脸回执和 `before-after.mp4`，视频左侧是原片，右侧是换脸结果。

### 自动本地预览

对已授权的本地 MP4／MOV 执行：

```powershell
.\run.ps1 preview --file .\inputs\example.mp4 --pfr-approved
```

`--replacement` 可指定任务提供的替换图。关联工单时同时传 `--requirement-id` 和 `--requirement-revision`，后者取原始的 `updatedAt`。`--pfr-approved` 表示本次裁图获准发给本地配置的 PFR。`runs/review/PREVIEW-*/receipt.json` 记录失败阶段、输入与成片哈希、未决轨迹和未检出人脸的采样帧。成片可与覆盖待复核同时存在。`before-after.mp4` 并排显示原片和处理结果，`swap-preview.mp4` 保留原音轨。

FaceFusion 的 `--target-path` 指向要编辑的整段原视频，`--source-paths` 指向提供新面孔的图片。在虚构演示里，`input.mp4` 提供场景、动作和镜头，`synthetic_default.png` 提供新面孔，`output.mp4` 是换完脸的原场景。

## 迁移与 GitHub

- 整目录复制到另一台 Windows x64 机器时保留 `.runtime/`、`fixtures/` 和项目源码。进入新位置后执行 `.\run.ps1 doctor` 和 `.\run.ps1 demo-media`。
- GitHub 中保存项目源码、配置、锁定清单、安装脚本、生成式测试素材和文档。模型、安装包、Python 环境、日志、工单台账和视频产物通过 `.gitignore` 排除。
- 从 GitHub 下载项目后执行 `.\setup.ps1` 重建运行环境。FaceFusion 与依赖使用各自上游许可证，首次安装所需网络服务及 Fireplay MCP 的账号配置由目标机器提供。
- Fireplay MCP 继续通过 Codex 宿主查询。迁移后验证账号、可见范围及工具连通性。

测试命令（已安装运行环境后）：

```powershell
& .\.runtime\python\cpython-3.12.13-windows-x86_64-none\python.exe -X utf8 -B -m unittest discover -s tests -v
& .\.runtime\python\cpython-3.12.13-windows-x86_64-none\python.exe -X utf8 -B tests/preview_smoke.py
```

视频回归使用虚构人物和模拟 PFR 回执，实际运行 FaceFusion，在 `runs/demo/` 保存对比视频和回执。

## Codex 主控入口

在 Codex 中打开本项目，阅读 [FaceFlow 技能](skills/faceflow/SKILL.md)。可以先提出：

> 运行本项目的 demo，检查状态和回执；再只读检查 Fireplay 是否存在需要归类的媒体加工需求，不进行真实制作或平台写入。

需要持续巡检时，使用 [巡检工作流](agent/workflows/monitor.md) 中的提示词，在本项目中建立独立的 Codex 定时任务。使用本项目自己的授权范围，不继承视频翻译项目的人员、额度、凭据、发布同意或定时任务。

## 结构

- `faceflow.py`：稳定的命令接口。
- `src/faceflow/ledger.py`：工单状态及事件记录。
- `src/faceflow/pfr.py`：风险筛查回执适配器。
- `src/faceflow/engine.py`：环境诊断、模拟工单执行器。
- `src/faceflow/preview.py`、`src/faceflow/preview_worker.py`：自动筛查、选脸、渲染和校验。
- `src/faceflow/runtime.py`：项目内运行环境和 FaceFusion 调用。
- `setup.ps1`、`config/runtime.json`：可重建的运行环境。
- `fixtures/demo/`：生成式虚构人物场景与默认替换素材。
- `agent/`：Codex 工作流和操作合同。
- `config/settings.json`：本机环境路径。
- `docs/architecture.md`：项目分层与实际集成边界。
- `tests/`：可重复运行的验收测试。

在正式环境中，授权不明、公众人物风险、可能误导的身份呈现及筛查故障均需阻断自动处理。PFR 未命中不是肖像或版权授权，不能通过修改外观来取得审核放行。
