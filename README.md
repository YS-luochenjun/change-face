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
| 原片换脸 | `prepare` 筛查，Codex 逐轨迹选脸，`render` 生成成片和保留原音轨的同步对比 |
| 多人换脸演示 | 两名虚构人物分别换脸，按镜头一次渲染，保留原音轨 |
| 本地工作台 | `.\run.ps1 workbench` 查看工单、筛查结果、头像、阶段用时、原片和成片 |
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

`.\run.ps1 presets` 列出 32 张虚构头像，也可按角色设定、年龄、外观和脸型筛选。用 `.\run.ps1 demo-media --preset portrait-01` 或 `.\run.ps1 demo-targets --preset portrait-01` 实际试换。演示中的人物也取自图库，回执记录所用头像 ID 和 SHA-256。素材矩阵见 [虚构演示素材](fixtures/demo/README.md)。

`.\run.ps1 sample-shots --file .\inputs\example.mp4` 在本地找出画面切点，每段取一张中间帧，并在 `runs/review/SHOTS-*/` 保存截图和 `shots.json`。Codex 结合原片和截图检查切点与人物变化。同一镜头内出现其他人物时，可加 `--person-change-at 3.5` 按秒补一个边界，参数可重复使用。闪光与快速运动可能误触发切点，渐变与同镜头换人需要结合原片复核。此命令只生成本地审查材料。

`.\run.ps1 demo-targets --pfr` 用两段时长不同、人物左右换位的虚构镜头验证流程。FFmpeg 按切点取样，FaceFusion 在代表帧中逐脸裁图。PFR 通过原有 MCP 接收这些裁图，FaceFlow 按批次索引和 `client_id` 将回执对应到原帧及脸框。演示使用预先确定的虚构目标与内置默认替换图，验证目标换位后仍能正确替换。移除 `--pfr` 可单独复跑本地选脸测试。`SIM-TARGETS-*` 目录保存抽帧清单、逐脸回执和 `before-after.mp4`，视频左侧是原片，右侧是换脸结果。

### 风险筛查

对获准送检的本地 MP4／MOV 执行以下命令。

```powershell
.\run.ps1 preview --file .\inputs\example.mp4 --pfr-approved
```

关联工单前先登记工单，再从 `.\run.ps1 report` 取得 `id`、`revision` 和 `evidence_version`，分别传入 `--requirement-id`、`--requirement-revision`、`--requirement-evidence-version`。`--pfr-approved` 表示本次裁图获准发给已配置的 PFR。`preview` 保留原命令名，执行到风险复核为止。

先核对原片和配置的 PFR 目的地。现有授权覆盖两者时直接执行 `prepare`，同一素材的必要补筛沿用该授权。遇到授权范围缺失或平台审批拦截时，报告具体缺口。补筛优先复用现有回执与本地轨迹，只发送新增证据所需的单脸裁图。

筛查按镜头取代表帧，短镜头留少量备选帧，长镜头约每 2.5 秒补采。遇到同镜头换人、遮挡或短暂出镜，可用 `--person-change-at` 补边界。每组优先送最清晰一张，高置信命中即停。首次 `NO_MATCH` 再检查独立帧，细则见 [PFR 合同](agent/contracts/pfr.md)。各轮共用一个 MCP 会话，CLI 输出批次量、阶段耗时和回执位置。`runs/review/PREVIEW-*/receipt.json` 留存输入哈希、轨迹证据、空白采样及失败阶段。`no_match_in_samples` 表示采样范围内未命中。

### Codex 选脸与渲染

```powershell
.\run.ps1 prepare --file .\inputs\example.mp4 --pfr-approved
.\run.ps1 render --run PREVIEW-<运行ID> --choices .\inputs\choices.json
.\run.ps1 review-run --run PREVIEW-<运行ID> --file .\inputs\review.json
```

Codex 执行全部三步。`prepare` 返回命中裁图和对应轨迹。关联工单版本的参数与 `preview` 一致。已获准使用的随单头像在 `prepare` 时用 `--replacement` 登记。选脸文件中的每条轨迹对应一个高置信命中，随单头像写 `provided`，否则填图库 ID。

```json
{
  "run_id": "PREVIEW-0123456789ab",
  "tracks": [{"track_id": 1, "preset_id": "portrait-18", "reason": "脸宽和取光接近，两张照片都无遮挡。"}]
}
```

`render` 复用同一份 PFR 回执并验证原片与工单版本。FaceFusion 接收原片、每个镜头的参考帧和脸框，以及每条轨迹对应的替换图。`review-run` 接收含 `decision`（`local_ready`、`issues` 或 `no_target_in_review`）和 `notes` 的复核文件。真实运行经技术与画面复核后，返回 `final_video`，位于 `outputs/<运行ID>/final.mp4`。同步对比 `before-after.mp4` 在运行目录供复核。有效未命中时保留原片。阶段耗时来自 `timing_seconds`，选脸墙钟独立记录。

遇到未判定轨迹或未检测到脸的采样帧，先核对原片连续画面或补筛回执。确认覆盖后，在 `local_ready` 的复核文件中填写 `coverage.tracks` 和 `coverage.frames`，以轨迹 ID 和帧号为键，记录每项结论和证据位置。项目保留原 PFR 回执。全部已命中目标须通过渲染验证后才能导出。

### 补采与恢复

`prepare` 在首次送检前只对出现漏检或可用帧不足的镜头做一轮补采，每镜头最多加 4 帧，整片最多加 24 帧。补采帧参与本地重新分组，PFR 每轮每组仍只接收一张必要裁图。`supplemental_frames` 记录实际增加量。

本地步骤中断后使用原命令和参数续跑。`prepare` 核对原片、工单版本、PFR 目的地和已保存分析，再复用已落盘的批次。出现 `requires reconciliation` 时保留请求标记，先核对该批次实际回执。`render` 沿用原选脸文件和已校验的镜头文件。若已合成的视频哈希有效，校验失败后仅重建同步对比并复核，沿用同一运行 ID 和 PFR 回执。

`.\run.ps1 swap` 保留直接运行方式，可按分类自动选图或传 `--preset`、`--replacement`。Codex 按技能入口使用 `prepare` 和 `render`。

### 开发回归

```powershell
.\run.ps1 demo-preview
.\run.ps1 demo-preview --track-preset 1=portrait-03 --track-preset 2=portrait-04
.\run.ps1 demo-prepare
```

回归素材用于验证同一人物在切镜换位后保持头像一致，使用模拟 PFR 回执，结果写入隔离的 `runs/demo/`。真实工单盲测使用对应原片及实测 PFR。`--track-preset` 用于覆盖某条演示轨迹的替换头像。

`runs/demo/PREVIEW-*/` 记录每条轨迹的头像 ID 和哈希、原帧和脸框、音视频校验与阶段耗时。`before-after.mp4` 左侧显示原片，右侧显示处理结果。`swap-preview.mp4` 保留原音轨。像素变化检查辅助人工复核选脸及画质。

FaceFusion 的 `--target-path` 指向要编辑的原视频，`--source-paths` 指向提供新面孔的图片。`demo-prepare` 使用 32 张图库中的人物生成原片，并提供与真实 `prepare` 相同的选脸入口。

### 工作台

`.\run.ps1 workbench` 在 `http://127.0.0.1:8769/` 启动只读工作台。媒体放在 `inputs/` 和项目运行目录。选择真实工单或本地演示，查看已落盘的 PFR、选脸依据、阶段用时、复核和同步对比。工作台可浏览 32 张头像。进度由 Codex 和本地执行器写入，点击刷新读取最新记录。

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

> 从需求面板读取指定工单及原视频，按 FaceFlow 技能完成筛查、选脸、渲染和复核，返回本地最终成片。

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
- `docs/architecture.md`：项目分层与实际集成边界。
- `tests/`：可重复运行的验收测试。

在正式环境中，授权不明、公众人物风险、可能误导的身份呈现及筛查故障均需阻断自动处理。PFR 未命中不是肖像或版权授权，不能通过修改外观来取得审核放行。
