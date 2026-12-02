# Codex 主控巡检

本流程使用 FaceFlow 自身的任务范围与已授权账号。

## 建议定时任务提示词

在 FaceFlow 项目中阅读 AGENTS.md。按已明确授权的业务范围，用 Fireplay MCP 只读查看待处理媒体加工需求。没有明确的执行人或业务范围时仅汇报候选，不把可见需求自动认领为本人任务。发现候选后读取实际需求正文，按真实意图、来源、需求版本、数量歧义和风险分类；不要只凭关键词断定为换脸需求。

将已返回的 `requirement_list` 摘要或 `blind_brief` 响应保存到本项目 `inputs/` 的 JSON 文件，用 `python faceflow.py ingest --file <文件>` 更新本地账本；按 `agent/contracts/decision.md` 登记判断结果。只读检查真实任务的状态，保留缺失证据和异常。必要时列出需业务方明确的事项。不要调用生产写工具、下载未获授权的参考素材、执行真实身份替换或提交广告。没有新增或变化时，简短汇报无新增，不重做既有任务。

## 每次运行

1. `.\run.ps1 doctor` 核对项目内运行环境，必要时使用 `.\run.ps1 pfr-probe` 核实筛查服务连接。
2. 查询 `requirement_list`，按授权范围及实际需要分页；实时分页不是历史快照。
3. 利用 `view=summary` 发现候选，必要时 `view=blind_brief` 读取当前正文。登记真实 ID、更新时间、来源和证据。
4. 用 `assess` 保存结构化判断。依据 `updatedAt` 和 `evidence_version` 去重，`evidence_added` 时重新判断。
5. 用 `report` 汇总；只汇报实际登记结果，查询失败不解释为没有需求。

建议先以非重复、有限范围的手动运行验证连接器和判断质量。正式巡检频率、执行人及范围由业务授权决定。
