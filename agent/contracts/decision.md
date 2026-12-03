# 需求理解与状态合同

Codex 的职责是解释需求，不能以关键词或模型的自信代替事实。

示例路线：

| route | 适用情况 |
| --- | --- |
| `media_edit` | 明确的媒体编辑候选，仍需确认素材来源与许可 |
| `reuse_review` | 历史素材复用、返工或引用其他需求 |
| `risk_review` | 公众人物、身份误导、授权或政策风险 |
| `clarify` | 数量、目标、原片、历史引用等不明确 |
| `out_of_scope` | 不属于此业务 |

从 `.\run.ps1 report` 取当前记录的 `revision` 和 `evidence_version`，随判断一起提交。更新时间相同但正文更新时，`ingest` 计作 `evidence_added`，需要重新判断。摘要的空正文视为缺失字段，`blind_brief` 的显式空正文按实际变更登记。

```json
{
  "requirement_id": "example-id",
  "revision": "2026-12-01T00:00:00Z",
  "evidence_version": "<report 返回的值>",
  "route": "clarify",
  "reason": "标题与正文数量不一致",
  "missing": ["明确成片数量", "明确素材来源"]
}
```

执行 `.\run.ps1 assess --file <判断文件>`。

真实工单状态只包括 `discovered` 与 `review_required`。不得将模型判断、规则预检、低风险筛查、模拟回执或技术成功解释为授权、实际交付或用户验收。

模拟工单的 `mock_delivered` 仅在隔离目录里存在，使用专门的虚构 ID 和模拟回执。

## 建议需求入口

单个明确关联的视频足以进入已授权的本地处理。目标截图和时间段是可选补充信息。多人镜头和遮挡先由 Codex 结合原片与 PFR 处理，仍无法确认时登记具体缺项。替换素材可随工单提供，或使用经登记的默认素材。

使用 `.\run.ps1 sample-shots --file <本地视频>` 生成审查用代表帧。结合原片核对切点及人物变化，同一镜头中出现不同人物时用 `--person-change-at <秒>` 补采样边界。无法从代表帧确认目标时记入待复核事项。

真实工单按 `skills/faceflow/SKILL.md` 核对原片、授权和风险信息，将工单版本与筛查回执对应。获准的原片换脸以指定附件为底片。用户要求只换脸时，商品画面、字幕、口播和片尾均沿用原片。
