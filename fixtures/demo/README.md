# 虚构演示素材

`synthetic_actor.png` 用于生成测试输入视频，`synthetic_default.png` 是原版默认替换素材。这两张图片的哈希由 `src/faceflow/runtime.py` 核验。

`presets.json` 统一管理原版默认头像和 32 张组合头像。新增头像于 2026-12-02 通过内置 ImageGen 逐张生成，提示词使用虚构人物、正面单人平视、均匀柔光、自然表情、无配饰遮挡、纯色背景和素色上衣。儿童素材约 11 岁，其他三档分别约 30、52 和 72 岁。

| 筛选参数 | 标签 |
| --- | --- |
| `--presentation` | 女性 `female`、男性 `male` |
| `--age` | 儿童 `child`、青年 `young`、中年 `middle`、老年 `older` |
| `--look` | 东亚风格 `east_asian`、深棕肤色 `deep`、浅肤色 `fair`、暖橄榄肤色 `olive` |
| `--face-shape` | 圆润 `round`、椭圆 `oval`、偏窄 `narrow`、轮廓有棱角 `angular` |

这些标签描述虚构素材的设计外观。脸型独立于基本组合，用于按轮廓和合成接缝挑选。发型、身体与服装由原视频提供。同一角色跨镜头使用同一素材 ID。

| 人物设定 | 东亚风格 | 深棕肤色 | 浅肤色 | 暖橄榄肤色 |
| --- | --- | --- | --- | --- |
| 女童 | 05 | 06 | 07 | 08 |
| 男童 | 09 | 10 | 11 | 12 |
| 青年女性 | 01 | 13 | 14 | 15 |
| 青年男性 | 16 | 02 | 17 | 18 |
| 中年女性 | 19 | 20 | 03 | 21 |
| 中年男性 | 22 | 23 | 24 | 25 |
| 老年女性 | 26 | 27 | 28 | 29 |
| 老年男性 | 30 | 31 | 32 | 04 |

在项目根目录运行 `.\run.ps1 presets --age middle --look deep --face-shape round`，返回 `portrait-23`。运行 `.\run.ps1 demo-targets --preset portrait-23` 试换；结果回执包含素材 ID、相对路径和 SHA-256。新增头像时在 `presets/` 保存图片并登记 `presets.json`，保持已有 ID 稳定。
