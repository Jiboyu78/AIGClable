"""文本显式标识：GB 45438-2025 §5.1。

国标要求（文本内容显式标识）：
- a) 采用文字或角标形式
- b) 文字形式应同时包含「人工智能/AI」+「生成/合成」双要素
- d) 位于文本的**起始 / 末尾 / 中间适当位置**
- e) 字型和颜色清晰可辨

本实现固定放在**起始位置**（读者最先看到，符合 §5.1 d) 1)），
并把默认文案定为「本内容由人工智能（AI）生成」——同时满足双要素。

Markdown 会插在 front-matter **之后**（front-matter 不是正文），
HTML 插在 `<body>` 开头，纯文本插在文件开头。
"""

from __future__ import annotations

import re
from pathlib import Path

from ..models import ExplicitMark
from ..writers.base import WriterError, safe_write

DEFAULT_TEXT_NOTE = "本内容由人工智能（AI）生成"

FM_END = re.compile(r"\A---\s*\n.*?\n---\s*\n", re.DOTALL)
BODY_TAG = re.compile(r"<body[^>]*>", re.IGNORECASE)
NOTE_TAG = re.compile(r"<p[^>]*data-aigc-note[^>]*>.*?</p>", re.IGNORECASE | re.DOTALL)
MD_NOTE = re.compile(r"^\*\*本内容由人工智能（AI）生成\*\*\s*$", re.MULTILINE)
TXT_NOTE = re.compile(r"^\u3010本内容由人工智能（AI）生成\u3011\s*$", re.MULTILINE)


def insert_text_note(path: Path, text: str = DEFAULT_TEXT_NOTE) -> ExplicitMark:
    """在文本起始位置插入可见的显式标识（幂等：已存在则更新）。

    三种容器各自的呈现方式：
    - Markdown：front-matter 之后插入粗体引用行
    - HTML：`<body>` 开头插入带 data-aigc-note 标记的 <p>
    - 纯文本：文件开头插入【】包裹的一行
    """
    suffix = path.suffix.lower()
    if suffix in (".md", ".markdown"):
        note_line = f"**{text}**\n\n"
        marker_re = MD_NOTE
    elif suffix in (".html", ".htm"):
        note_line = f'<p data-aigc-note style="font-weight:bold">{text}</p>\n'
        marker_re = NOTE_TAG
    elif suffix == ".txt":
        note_line = f"【{text}】\n\n"
        marker_re = TXT_NOTE
    else:
        raise WriterError(f"不支持的文本容器：{suffix}")

    def _mutate(tmp: Path) -> None:
        content = tmp.read_text(encoding="utf-8", errors="replace")
        if marker_re.search(content):
            # 更新已有标识（幂等），不重复插入
            content = marker_re.sub("", content, count=1).lstrip("\n")
        out = _insert_after_body_start(content, note_line, suffix)
        tmp.write_text(out, encoding="utf-8")

    def _verify(tmp: Path) -> None:
        content = tmp.read_text(encoding="utf-8", errors="replace")
        if text not in content[: len(content)]:
            raise WriterError("写入后回读未见显式标识文案")

    safe_write(path, _mutate, _verify)
    return ExplicitMark(
        kind="text_note",
        rendered=True,
        text=text,
        position="start",
        region="start",
        note=f"文本起始位置（{suffix.lstrip('.')}）",
    )


def read_text_note(path: Path, text: str = DEFAULT_TEXT_NOTE) -> bool:
    """回读：文本起始位置是否可见显式标识。

    「起始位置」按容器各自的正文起点计算：
    - Markdown：front-matter 之后
    - HTML：`<body>` 标签之后（文件开头是 doctype/head，不算正文起点）
    - 纯文本：文件开头
    """
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    suffix = path.suffix.lower()
    if suffix in (".html", ".htm"):
        m = BODY_TAG.search(content)
        body = content[m.end() :] if m else content
    elif FM_END.match(content):
        body = FM_END.sub("", content, count=1)
    else:
        body = content
    return body.lstrip().startswith(("【" + text, f"**{text}", "<p data-aigc-note"))


def _insert_after_body_start(content: str, note_line: str, suffix: str) -> str:
    if suffix in (".md", ".markdown"):
        fm = FM_END.match(content)
        if fm:
            return content[: fm.end()] + "\n" + note_line + content[fm.end() :].lstrip("\n")
        return note_line + content
    if suffix in (".html", ".htm"):
        m = BODY_TAG.search(content)
        if m:
            idx = m.end()
            return content[:idx] + "\n" + note_line + content[idx:]
        return note_line + content
    return note_line + content
