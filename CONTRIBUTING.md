# 贡献指南

## 最重要的一条

本项目**不接受任何移除、擦除、伪造标识的功能或代码**，包括打着「清理误标」名义的实现。
依据《人工智能生成合成内容标识办法》第十条，这类能力本身就是风险面。
相关 PR 会直接关闭，不接受讨论。

## 本地开发

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
python -m pytest tests/ -q
```

## 代码约定

| 项 | 约定 |
|---|---|
| Python | 3.11+，使用 `from __future__ import annotations` |
| 依赖 | 运行时只允许 Pillow + PyYAML。新增依赖必须有充分理由并在 PR 中说明 |
| 注释/文档 | 中文；术语保留国标原文（如「显式标识」不译成 watermark） |
| 错误处理 | 禁止裸 `except:`；降级必须产出 `unverifiable` 并写明原因 |
| 写盘 | 必须走 `writers.base.safe_write`（临时副本 → 校验 → 原子替换） |

## 三条不可妥协的纪律

1. **查不到 ≠ 不存在**。读取失败必须产出 `Severity.UNVERIFIABLE`，
   既不能算通过，也不能算违规。
2. **写入前校验、写入后回读**。写入值与回读值不一致直接判 blocker。
3. **不静默丢失元数据**。任何重编码操作都要显式搬运原有 EXIF/ICC/文本块，
   并在输出中说明。

## 提交流程

1. Fork → 分支（`feat/xxx`、`fix/xxx`）
2. 补测试。新增判定规则必须有「合规 / 违规」两个方向的用例
3. 跑全量测试，确保 `pytest tests/ -q` 全绿
4. PR 描述写清楚：**改了什么条款解释、为什么、影响哪些素材类型**

## 贡献平台规则包（最有价值的贡献）

不需要写 Python，只改 YAML：

```yaml
# src/aigclabel/rules/builtin/platforms/douyin.yaml
platform: douyin
label: 抖音
fields:
  - key: PlatformDeclaration
    clause: "抖音《关于升级AI内容标识功能的公告》"
    required: false
    severity: warn
    source: platform
    kind: image,video,audio,text
    description: "发布时需在平台内主动声明"
declaration_steps:
  - "发布页 → 更多设置 → 声明内容由 AI 生成"
sources:
  - "公告链接与发布日期"
```

**硬性要求**：`sources` 必须给可追溯链接，并在 `notes` 中标注依据等级：

- `[A]` 平台官方公告 / 权威媒体直接引述官方
- `[B]` 主流媒体报道，未直接引用公告原文
- `[C]` 第三方整理，仅作线索

只能标 `[C]` 的说法**不得设为 blocker**——会误伤真实用户。

## 贡献实测数据（兼容性矩阵）

最有价值也最容易的贡献：一行实测记录。

```bash
aigclabel probe --platform xiaohongshu --file ./downloaded.jpg \
  --expect ./manifest.json --record ./data/platform-matrix.csv --tested-at 2026-10-26
```

**只能提交你自己真实测到的结果**。不得推测、不得根据平台文档推断、不得复制他人数据。
每条记录必须带 `tested_at` 日期——平台行为会变，这张表会失效，失效时间本身就是信息。

## 报告问题

请附上：

- `aigclabel --version`
- 复现命令
- 素材类型与容器（**不要上传含个人信息的原始素材**）
- `--format json` 的完整输出
