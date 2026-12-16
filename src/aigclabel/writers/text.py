"""文本隐式标识写入：Markdown / HTML / 纯文本。

文本没有文件元数据，因此按容器约定落盘：
- Markdown → YAML front-matter 的 ``aigc_label`` 块
- HTML     → ``<meta name="aigc-label" content="...">``
- 纯文本   → 尾注注释块（``---`` 分隔），并同时写 sidecar
兜底 sidecar：``<file>.aigclabel.json``，即使正文格式被上游工具重写也能留痕。
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path

from .base import ReadResult, WriterError, safe_write

FM_START = re.compile(r"\A---\s*\n")
FM_END = re.compile(r"\n---\s*(\n|\Z)")
# meta 的属性顺序不固定（<meta content="..." name="aigc-label"> 同样合法），
# 按属性名匹配而不是按顺序，否则会重复插入两条 meta。
HTML_META_TAG = re.compile(r"<meta\s[^>]*>", re.IGNORECASE)
HTML_META_NAME = re.compile(r'name\s*=\s*["\']aigc-label["\']', re.IGNORECASE)
HTML_META_CONTENT = re.compile(r'content\s*=\s*"(.*?)"', re.IGNORECASE | re.DOTALL)
TXT_MARKER_START = "<!-- AIGCLABEL:AIGC:BEGIN -->"
TXT_MARKER_END = "<!-- AIGCLABEL:AIGC:END -->"


def _find_aigc_meta(text: str) -> re.Match[str] | None:
    """找到携带 aigc-label 的 meta 标签，与属性顺序无关。"""
    for m in HTML_META_TAG.finditer(text):
        if HTML_META_NAME.search(m.group(0)):
            return m
    return None


def _escape_attr(value: str) -> str:
    return value.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")


def _unescape_attr(value: str) -> str:
    return (
        value.replace("&quot;", '"').replace("&lt;", "<").replace("&amp;", "&")
    )


def sidecar_path(path: Path) -> Path:
    return path.with_suffix(path.suffix + ".aigclabel.json")


def read_label(path: Path, suffix: str | None = None) -> ReadResult:
    path = Path(path)
    suffix = (suffix or path.suffix).lower()
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return ReadResult(False, "", "", f"读取失败：{exc}")

    if suffix in (".md", ".markdown"):
        payload = _read_front_matter(text)
        if payload:
            return ReadResult(True, payload, "Markdown:front-matter:aigc_label")
    if suffix in (".html", ".htm"):
        m = _find_aigc_meta(text)
        if m:
            cm = HTML_META_CONTENT.search(m.group(0))
            if cm:
                return ReadResult(True, _unescape_attr(cm.group(1)), "HTML:meta[aigc-label]")
    if suffix == ".txt":
        payload = _read_txt_block(text)
        if payload:
            return ReadResult(True, payload, "TXT:trailing-comment")

    # 兜底：sidecar
    sc = sidecar_path(path)
    if sc.exists():
        try:
            obj = json.loads(sc.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return ReadResult(False, "", "sidecar", "sidecar 存在但无法解析")
        sidecar_payload = obj.get("aigc") if isinstance(obj, dict) else None
        if isinstance(sidecar_payload, str) and sidecar_payload:
            return ReadResult(True, sidecar_payload, "sidecar:.aigclabel.json")
    return ReadResult(False, "", "text", "正文与 sidecar 均未找到标识")


def _read_front_matter(text: str) -> str:
    if not FM_START.match(text):
        return ""
    m = FM_END.search(text, 3)
    if not m:
        return ""
    block = text[3 : m.start()]
    for line in block.splitlines():
        stripped = line.strip()
        if stripped.startswith("aigc_label:"):
            raw_value = stripped.split(":", 1)[1].strip()
            value: str = raw_value
            value = stripped.split(":", 1)[1].strip()
            if value.startswith("'") and value.endswith("'"):
                value = value[1:-1].replace("''", "'")
            elif value.startswith('"') and value.endswith('"'):
                value = value[1:-1]
            return value
    return ""


def _read_txt_block(text: str) -> str:
    start = text.find(TXT_MARKER_START)
    end = text.find(TXT_MARKER_END)
    if start < 0 or end < 0 or end < start:
        return ""
    body = text[start + len(TXT_MARKER_START) : end]
    for line in body.splitlines():
        if line.upper().startswith("AIGC:"):
            return line.split(":", 1)[1].strip()
    return ""


def _md_write(text: str, payload: str) -> str:
    line = "aigc_label: '" + payload.replace("'", "''") + "'"
    if not FM_START.match(text):
        return "---\n" + line + "\n---\n\n" + text

    m = FM_END.search(text, 3)
    if not m:
        raise WriterError("Markdown front-matter 未闭合，拒绝写入")

    block = text[3 : m.start()]
    body_after = text[m.end() :]

    cleaned: list[str] = []
    skip_continuation = False
    for ln in block.splitlines():
        if ln.strip().startswith("aigc_label:"):
            skip_continuation = True
            continue
        if skip_continuation and ln.startswith(("  ", "\t")) and ln.strip():
            continue
        skip_continuation = False
        cleaned.append(ln)
    cleaned.append(line)
    return "---\n" + "\n".join(cleaned).strip("\n") + "\n---\n" + body_after.lstrip("\n")


def _html_write(text: str, payload: str) -> str:
    meta = f'<meta name="aigc-label" content="{_escape_attr(payload)}">'
    existing = _find_aigc_meta(text)
    if existing is not None:
        # 替换为唯一一份，与属性顺序无关
        return text[: existing.start()] + meta + text[existing.end() :]
    # 插到 <head> 之后，或文件开头
    head = re.search(r"<head[^>]*>", text, re.IGNORECASE)
    if head:
        idx = head.end()
        return text[:idx] + "\n" + meta + text[idx:]
    return meta + "\n" + text


def _txt_write(text: str, payload: str) -> str:
    block = f"\n{TXT_MARKER_START}\nAIGC: {payload}\n{TXT_MARKER_END}\n"
    start = text.find(TXT_MARKER_START)
    end = text.find(TXT_MARKER_END)
    if start >= 0 and end > start:
        return text[:start] + block.strip() + text[end + len(TXT_MARKER_END) :]
    return text.rstrip("\n") + "\n" + block


def _verify(expected: str, suffix: str) -> Callable[[Path], None]:
    def _check(tmp: Path) -> None:
        got = read_label(tmp, suffix)
        if not got.found:
            raise WriterError(f"写入后校验失败：{got.note}")
        if got.payload_text != expected:
            raise WriterError("写入后回读的标识与期望值不一致")

    return _check


def write_label(path: Path, payload_json: str) -> None:
    path = Path(path)
    suffix = path.suffix.lower()

    def _mutate(tmp: Path) -> None:
        text = tmp.read_text(encoding="utf-8", errors="replace")
        if suffix in (".md", ".markdown"):
            out = _md_write(text, payload_json)
        elif suffix in (".html", ".htm"):
            out = _html_write(text, payload_json)
        elif suffix == ".txt":
            out = _txt_write(text, payload_json)
        else:
            raise WriterError(f"不支持的文本容器：{suffix}")
        tmp.write_text(out, encoding="utf-8")

    safe_write(path, _mutate, _verify(payload_json, suffix))

    # sidecar 与正文同时维护，便于上游重写正文后仍可追溯
    sc = sidecar_path(path)
    sc.write_text(
        json.dumps({"aigc": payload_json, "source": path.name}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
