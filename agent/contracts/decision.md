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

从 `report` 取当前记录的 `revision` 和 `evidence_version`，随判断一起提交。更新时间相同但正文更新时，`ingest` 计作 `evidence_added`，需要重新判断。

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

执行：`python faceflow.py assess --file <判断文件>`。

真实工单状态只包括 `discovered` 与 `review_required`。不得将模型判断、规则预检、低风险筛查、模拟回执或技术成功解释为授权、实际交付或用户验收。

模拟工单的 `mock_delivered` 仅在隔离目录里存在，使用专门的虚构 ID 和模拟回执。

## 建议需求入口

接单可使用一段文字及一个视频。目标截图和时间段是可选补充信息，存在多人、遮挡或目标歧义时请需求方确认。原片来源、使用许可、允许的处理方式及最终用途应一并确认。替换素材可随工单提供，或在明确授权的范围内使用经登记的默认素材。涉及公众人物的真实工单归入 `risk_review`，筛查结果仅作为风险审核证据。

使用 `.\run.ps1 sample-shots --file <本地视频>` 生成审查用代表帧。结合原片核对切点及人物变化，同一镜头中出现不同人物时用 `--person-change-at <秒>` 补采样边界。无法从代表帧确认目标时记入待复核事项。

内置 `demo-media` 覆盖固定虚构素材和单人场景。对明确授权的真实本地测试，按 `skills/faceflow/SKILL.md` 进行原片核对、筛查、渲染和预览。将工单版本与本地回执对应，保留平台交付的独立审核。
