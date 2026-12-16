# AIGCLabel

> 为 AI 生成内容写入标识，并保留可离线复核的交付记录。
> 依据 **GB 45438-2025**（强制性国标）与《人工智能生成合成内容标识办法》。
> 默认路径**完全离线、不用 LLM、结果确定性可复现**。

**优先适配平台：小红书 · 微信公众号 / 视频号**

---

## 这个工具做什么

### 出库前验收

```bash
pip install -e .
mkdir -p originals
echo "示例文案" > originals/post.txt
aigclabel stamp originals --producer-code Studio --out delivery --manifest delivery/manifest.json
aigclabel verify delivery/manifest.json --format json
```

清单记录原件和成品各自的 SHA-256。验收逐件回读嵌入标识，并单独检查文本旁路文件。移交后用 `--root 新目录` 指定成品位置。退出码 0 表示所列文件一致，1 表示缺件、标识或内容变化、旧清单缺少指纹等，3 表示输入错误。额外文件不参与验收。请另存可信清单，清单本身没有数字签名。完整性通过不能证明内容来源、法律合规或平台实际展示效果。


| 你要解决的问题 | 对应命令 |
|---|---|
| 图片要发布到小红书、公众号，需要带 AI 标识 | `aigclabel stamp --explicit badge` |
| 不知道元数据字段该写什么、写在哪个容器 | `aigclabel stamp`（自动按国标附录 E 写） |
| 想知道手上的素材到底合不合规 | `aigclabel check` |
| 想看某个文件里到底嵌了什么 | `aigclabel inspect` |
| 发布后被平台转码，标识还在不在 | `aigclabel probe` |

---

## 立场声明（请先读这一段）

《标识办法》第十条明确禁止**恶意删除、篡改、伪造、隐匿**生成合成内容标识。

因此本项目：

- ✅ 只做**写入**与**校验**
- ❌ **不提供任何移除、擦除、伪造标识的能力**，一条命令都没有
- ❌ 不做「内容是否真由 AI 生成」的鉴定（这类检测本身不可靠）
- ❌ 不出具法律意见，只输出**字段级合规判定**

如果你发现素材被误加了标识，正确做法是**重新生成素材**，而不是抹掉标识。
这个取舍不是功能缺失，而是本工具最清晰的价值主张。

---

## 5 分钟上手

```bash
pip install -e .            # 本仓库内安装（依赖仅 Pillow + PyYAML）
```

Linux 图片显式渲染需中文字体。Ubuntu 可运行 `sudo apt install fonts-noto-cjk`，也可用 --font 指定中文字体文件。缺少字体时不会绘制乱码角标。

### 可选的视频角标

```bash
pip install -e ".[video]"
aigclabel stamp clip.mp4 --explicit video --producer-code Studio --out delivery --manifest delivery/manifest.json
aigclabel verify delivery/manifest.json
```

此模式将第一个视频流重新编码为 H.264，全程叠加角标，复制音频流。适用于普通单视频轨 MP4/MOV。要求宽高为偶数、短边至少 160 像素，且在第 2 秒仍有可解码帧。输出前抽检首帧和第 2 秒。字幕、其他视频轨、HDR 和相机专用元数据不保证保留，请保管原件。只写隐式标识时不用安装视频扩展，也不重编码。视频不使用图片的裁切预设。

### 1. 给图片打标（含显式标识），适配小红书 3:4

```bash
aigclabel stamp cover.jpg \
  --producer-code "你的主体名称或编码" \
  --explicit badge \
  --for-platform xiaohongshu-3:4 \
  --out ./labeled \
  --manifest ./labeled/manifest.json
```

输出示例：

```
✓ 合规  cover.jpg  [image/jpeg]  23ms
   输出：labeled/cover.jpg
   ProduceID：V6AQGK9WTZJ4EX4RRAM7MAV4HH
   显式标识：badge 「人工智能生成合成」 字高 6.3%  对比度 18.9:1  位置 bottom-left
合计 1 个素材：合规 1，blocker 0 项，无法判定 0 项
```

### 2. 校验（CI 用）

```bash
aigclabel check ./labeled/**/*.jpg --fail-on blocker
# 退出码：0 合规 / 1 有 blocker / 2 有 warn / 3 参数错误 / 4 解析失败
```

### 3. 看文件里到底写了什么

```bash
aigclabel inspect ./labeled/cover.jpg
```

```
隐式标识  : 已找到 @ JPEG:APP1/XMP:aigc:AIGC
  Label              = 1
  ContentProducer    = 你的主体名称或编码
  ProduceID          = V6AQGK9WTZJ4EX4RRAM7MAV4HH
  ReservedCode1      = 3f2a…（64 位 sha256）
  ContentPropagator  = 你的主体名称或编码
  PropagateID        = V6AQGK9WTZJ4EX4RRAM7MAV4HH
  ReservedCode2      =
```

### 4. 发布后验证标识是否被平台剥离

```bash
aigclabel probe --platform xiaohongshu \
  --file ./downloaded-from-platform.jpg \
  --expect ./labeled/manifest.json \
  --record ./data/platform-matrix.csv
```

---

## 字段写到哪（国标附录 E）

国标要求文件元数据中出现**含 `AIGC` 的扩展字段**，值为这个 JSON：

```json
{"AIGC":{"Label":"1","ContentProducer":"…","ProduceID":"…",
         "ReservedCode1":"…","ContentPropagator":"…",
         "PropagateID":"…","ReservedCode2":"…"}}
```

`Label` 取值：`1` 属于 / `2` 可能为 / `3` 疑似为。创作者自主发布 AI 内容应取 `1`。

本工具的落盘位置：

| 媒体 | 容器 | 位置 |
|---|---|---|
| JPEG | APP1 XMP | `aigc:AIGC` 属性 |
| PNG | `tEXt` chunk | keyword = `AIGC` |
| WebP | RIFF `XMP ` chunk | `aigc:AIGC` 属性 |
| MP4 / MOV | `moov.udta.meta.ilst` + 顶层 `aigc` box | freeform `----`/AIGC |
| MP3 | ID3v2 `TXXX` 帧 | 描述符 `AIGC` |
| WAV | RIFF `LIST/INFO` | 子块 `AIGC` |
| Markdown | front-matter | `aigc_label: '{…}'` |
| HTML | `<head>` | `<meta name="aigc-label" content="…">` |
| TXT | 尾注注释块 + sidecar | `<!-- AIGCLABEL:AIGC:BEGIN -->` |

---

## 显式标识：国标要求的是可测量条件

GB 45438-2025 §5.2 / §5.4 把「用户可明显感知」写成了硬指标：

| 要求 | 国标原文 | 本工具如何核验 |
|---|---|---|
| 文案 | 同时含「人工智能/AI」+「生成/合成」 | 字符串双要素检查 |
| 位置 | 位于画面的**边或角** | 记录 region，非边角判 blocker |
| 字号 | 文字高度 ≥ 画面最短边的 **5%** | 渲染后**实测墨迹高度**，不按字号 |
| 清晰 | 字型清晰可辨 | 以 WCAG AA 4.5:1 作为可测代理 |
| 视频 | 起始画面 + 持续 ≥ 2 秒 | 可选 H.264 重编码，首帧及第 2 秒抽检 |

> 示例换算：1080×1920 竖屏，最短边 1080，5% = **54 像素**文字高度。

---

## 关于「抗裁切」：一个必须说清楚的结构性冲突

国标要求标识在**边或角**，而平台会做**居中裁切**。两者天然冲突：

```
居中裁切 0.90 → 角落标识存活
居中裁切 0.80 → 角落标识被裁掉
```

任何工具都无法同时满足「贴角」与「抗激进裁切」。本工具的处理方式：

1. **如实测量**并输出 `survival_report`，不为了让指标好看而挪动标识位置；
2. 提供 `--for-platform` 把素材**先调整到平台投放比例**（如 3:4），
   素材本身合规，平台侧就不会二次裁切；
3. 默认在对角补一枚**冗余角标**，提高中等裁切下的存活率；
4. 结论写进 `docs/platform-notes.md`，而不是藏在代码注释里。

---

## 三个「不静默失败」的硬约束

这是本工具与「能跑就行」的脚本的根本区别：

1. **查不到 ≠ 不存在**。读取失败产出 `unverifiable`，绝不产出 `blocker`，也绝不当作通过。
2. **写入前强校验**。载荷不符合附录 E 就拒绝写盘，不把垃圾写进用户文件。
3. **写后必回读**。写入值与回读值不一致直接报 blocker，并提示可能是 bug。

---

## MCP Server：Claude Code / Cursor 直接调用

```bash
# 启动（stdio，一行即起，不引入额外依赖）
aigclabel-mcp

# 在 Claude Code 中注册
claude mcp add aigclabel aigclabel-mcp
```

暴露 4 个工具：`aigclabel_stamp` / `aigclabel_check` / `aigclabel_inspect` / `aigclabel_rules_list`。
自然语言入口示例：「帮我把这批封面图打上 AIGC 标识并适配小红书 3:4」。

**不提供** `strip`/`remove` 类工具——红线与 CLI 一致。

## 平台适配：工具能做什么，不能做什么

| 事项 | 工具 | 你需要人工做 |
|---|---|---|
| 隐式标识写入 | ✅ 自动 | — |
| 显式标识渲染 | ✅ 图片、文本、PCM WAV；视频另装 ffmpeg | 剪辑软件中叠加首帧文字 |
| 主动声明 | ❌ 平台账号动作 | **发布页勾选「笔记含 AI 合成内容」** |
| 标识存活验证 | ✅ `probe` 比对 | 从平台下载回传文件 |

### 小红书
发布时：App → 发布页 →【设置】→【内容类型声明】→ 勾选【笔记含 AI 合成内容】。
标注后标识显示在发布时间与 IP 旁。**未主动声明会被平台强制打标，且无法去除。**
若账号以 AI 虚拟人形象运营，还需在主页【职业】展示「AI 虚拟人」身份标签。

### 微信公众号 / 视频号
微信公告的表述是「发布时**需**主动进行声明」，属义务条款，因此本工具把它判为 **blocker**（比小红书的 warn 更严）。
公众号还需注意：**打标不等于免责**，纯 AI 批量代写仍会被判低质清理。

详细依据与出处见 [`docs/platform-notes.md`](docs/platform-notes.md)。

---

## 支持范围

| 媒体 | 格式 | 隐式标识 | 显式标识 | 备注 |
|---|---|---|---|---|
| 图片 | JPEG / PNG / WebP | ✅ | ✅（badge / textbar） | 自动避让主体、抗裁切 |
| 视频 | MP4 / MOV | ✅ | ✅ --explicit video | 含 faststart 偏移修正 |
| 音频 | WAV | ✅ | ✅（节奏提示「短长 短短」） | GB 45438-2025 §5.3 b) |
| 音频 | MP3 / M4A | ✅ | ⚪ 需转 WAV 或 TTS | 提示明确降级 |
| 文本 | Markdown / HTML / TXT | ✅ | ✅（起始声明行） | GB 45438-2025 §5.1 |

**明确不做**：像素级隐形水印（SynthID/TreeRing 类，需 GPU 与对抗训练）、内容真实性鉴定、去标识。

---

## 目录结构

```
src/aigclabel/
├── cli.py            # argparse CLI，6 个子命令
├── pipeline.py       # stamp / check / probe 编排
├── payload.py        # 附录 E 载荷构造、解析、写入前强校验
├── models.py         # 数据类
├── manifest.py       # manifest.json 读写
├── compat.py         # 平台兼容性矩阵
├── assets.py         # 类型探测（按文件头，不信扩展名）
├── writers/          # 各媒体字节级写入器（原子写入 + 回读校验）
│   ├── image.py      # JPEG/PNG/WebP
│   ├── audio.py      # MP3/WAV
│   ├── video.py      # MP4/MOV（stco/co64 偏移修正）
│   └── text.py       # MD/HTML/TXT + sidecar
├── explicit/         # 显式标识渲染（实测字高/对比度/边距）
└── rules/
    ├── engine.py     # 判定引擎
    ├── pack.py       # 规则包加载
    └── builtin/
        ├── gb45438-2025.yaml
        └── platforms/{xiaohongshu,wechat}.yaml
```

---

## 为什么不用 LLM

合规工具的错误代价不对称：**漏标是违规，误标是骚扰**。
确定性规则引擎 100% 可复现、可审计、零成本、零延迟；引入 LLM 只会带来不确定性却几乎不提升能力。

因此本项目的全部判定只依赖**输入字节 + 规则包版本**，不依赖网络、不依赖时钟（时间由调用方显式传入）。

---

## 规则包：法务可以直接改

判定规则外置为 YAML，改规则不需要写代码：

```bash
aigclabel rules list
aigclabel rules show gb45438-2025
aigclabel rules validate my-rules.yaml
```

歧义处理原则：**对歧义条款取最保守解释**，并在 YAML 的 `notes` 里写明判断依据。
条款 ↔ 字段 ↔ 命令的完整对照见 [`docs/clauses-mapping.md`](docs/clauses-mapping.md)。

---

## 开发

```bash
pip install -e ".[dev]"
python -m pytest tests/ -q
```

## 许可

Apache-2.0。标准原文版权归国家标准化管理委员会，本仓库只引用条款编号与技术要求，不复制标准正文。

> 本工具提供**字段级合规判定**，不构成法律意见。正式对外发布前，建议由合规/法务复核。
