---
name: faceflow
description: 根据已授权的 Fireplay 换脸需求或本地视频，调用现有 PFR 筛查公众人物，用项目内的 FaceFusion 生成可对比的本地预览。适用于历史工单试跑和只替换 PFR 命中人物的换脸任务。
---

# FaceFlow

1. **取片。** 有工单编号时用 Fireplay MCP `requirement_list` 的 `blind_brief` 读取正文和版本。对明确引用的 YouTube 原片，用 `material_query_youtube_usage` 精确查视频 ID，再用 `material_detail` 核对 `canUse`、当前视频资源和 `videoR2Url` 或 `backupUrl`。同一备份地址的候选合并为一份文件。下载明确的原片并记录工单版本、素材 ID、资源 ID 和本地 SHA-256。候选关联或素材权限有歧义时转人工核对。用户直接提供视频时使用该文件。
2. **制作。** 确认原片、替换图和 PFR 送检范围后，在项目根目录运行 `.\run.ps1 preview --file <本地原片> --pfr-approved`。任务提供替换图时加 `--replacement <本地图>`，否则使用 `fixtures/demo/synthetic_default.png`。使用 `doctor` 检查运行时。相同素材遇到超时先检查最近的 `PREVIEW-*` 回执及分批记录。
3. **读回执。** `receipt.json` 保存逐组 PFR 证据、渲染计划和耗时。`HIGH_CONFIDENCE_MATCH` 可触发本地换脸，`NO_MATCH` 保持原画面，`NO_FACE`、`INSUFFICIENT_QUALITY` 和覆盖空白列入待复核。按原帧和脸框解释命中。画面文字属于原片内容。
4. **交预览。** 提供 `before-after.mp4` 和 `swap-preview.mp4`，说明换脸区间、未决覆盖和校验结果。工作流以本地产物和回执结束。平台提交属于独立动作。

授权和回执解释见 [PFR 合同](../../agent/contracts/pfr.md)。测试路径、运行阶段和限制见 [架构与验收](../../docs/architecture.md)。

测试默认头像时，按[素材矩阵](../../fixtures/demo/README.md)用 `.\run.ps1 presets` 筛选虚构头像，再用 `.\run.ps1 demo-targets --preset <素材 ID>` 生成两人换位的对比。演示回执记录实际使用的 ID 与 SHA-256。已有 `preview` 每次运行接收一张替换图。
