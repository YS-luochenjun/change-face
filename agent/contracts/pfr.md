# 公众人物风险回执

通过 Streamable HTTP 调用已授权的 `pfr_check_images` 服务。连接地址由使用者在 `config/settings.local.json` 配置。用 `.\run.ps1 pfr-probe` 发送纯白合成 PNG 检查连接。

工具接受 `images` 数组（1–10 张），每张为 `image_url` 或 `image_base64` 二选一，可附 `mime_type`、`client_id`。URL 必须符合服务端允许的 HTTPS 域名范围；本地文件路径不受支持。结果由 `recognition_profile_id` 和逐图 `items` 组成。

本项目接受已合规取得的真实 `structuredContent` 或测试样例，解析图片级别的判断：

- `HIGH_CONFIDENCE_MATCH`：风险命中。获准的渲染只替换对应脸组。
- `LOW_CONFIDENCE_ONLY`、`INSUFFICIENT_QUALITY`、`NO_FACE`：不能可靠排除风险。
- `NO_MATCH`：仅表示当前目录无高置信匹配，不等于授权或安全证明。
- `null`、失败、缺少 profile、无结果与格式矛盾：筛查不确定。

`.\run.ps1 screen --file <回执文件>` 输出本地解析结果。`.\run.ps1 demo-targets --pfr` 使用固定虚构视频，每个检测到的镜头取一张代表帧，逐脸裁图后按最多 10 张一批调用原有接口。`client_id` 与批次内索引共同对应原帧及位置，形成供审核的候选记录。

`prepare`、`preview` 和 `swap` 共用筛查。每轮给每个待判组发送一张原分辨率单脸裁图，首次优先选最清楚的图，复查优先从尚未送检的镜头取图。高置信命中即结束该组筛查。两次来自不同镜头、或来自同镜头相隔至少 0.5 秒的有效 `NO_MATCH`，记为采样范围内未命中。每组最多送四张，证据不足列入复核。一次运行共用一个 MCP 会话。识别配置变化时停止筛查。各轮目录保留原始回执，裁图保存在运行目录。`render` 读取落盘结果。

联机批次在发送前记录请求哈希。重跑 `prepare` 时，匹配的请求及回执可以复用，只有请求标记、缺少回执时进入待核对。同一素材及目的地沿用现有授权。补采和恢复入口见 [补采与恢复](../../README.md#补采与恢复)。

PFR 的图片筛查并非视频全量审核，亦不提供人物姓名与人脸位置。任何未获授权的素材不得因此自动进入处理或发布。
