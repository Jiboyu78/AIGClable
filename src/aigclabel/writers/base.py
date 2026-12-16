"""写入器公共设施。

两条硬约束（方案 §4.1）：
1. ``safe_write``：先复制到同目录临时文件 → 改写 → 重新解析校验 → ``os.replace`` 原子替换。
   绝不在原文件上就地写，失败必须回滚。
2. 无损：图片/音频/视频的隐式标识只增删元数据容器，不重编码像素与音视频帧。
"""

from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

XMP_NS = "http://ns.aigclabel.dev/aigc/1.0/"
XMP_NS_PREFIX = "aigc"


@dataclass
class ReadResult:
    """读取结果：三种状态必须可区分，禁止把「读不到」写成「不存在」。"""

    found: bool
    payload_text: str = ""
    container: str = ""
    note: str = ""


class WriterError(RuntimeError):
    pass


def safe_write(target: Path, mutate: Callable[[Path], None], verify: Callable[[Path], None]) -> None:
    """原子写入：临时副本 → 改写 → 校验 → 替换。

    ``verify`` 必须能独立重新解析产物；抛异常即视为写入失败并回滚。
    """
    target = target.expanduser()
    parent = target.parent
    if not parent.exists():
        raise WriterError(f"目标目录不存在：{parent}")
    fd, tmp_name = tempfile.mkstemp(prefix=target.name + ".", suffix=".aigclabel.tmp", dir=parent)
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        shutil.copyfile(target, tmp)
        mutate(tmp)
        verify(tmp)
        # os.replace 在同一文件系统内是原子操作
        os.replace(tmp, target)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def xmp_packet(payload_json: str, extra: dict[str, str] | None = None) -> bytes:
    """构造最小 XMP 包：AIGC 属性值即附录 E 规定的 JSON 字符串。"""
    attrs = {"AIGC": payload_json}
    if extra:
        attrs.update(extra)
    body = "".join(
        f'\n     aigc:{k}="{_xml_escape(v)}"' for k, v in attrs.items()
    )
    xml = (
        '<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>\n'
        '<x:xmpmeta xmlns:x="adobe:ns:meta/">\n'
        f' <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">\n'
        f'  <rdf:Description rdf:about="" xmlns:{XMP_NS_PREFIX}="{XMP_NS}"{body}/>\n'
        " </rdf:RDF>\n"
        "</x:xmpmeta>\n"
        '<?xpacket end="w"?>'
    )
    return xml.encode("utf-8")


def xmp_extract_aigc(xml: bytes | str) -> str:
    """从 XMP 包中取出 AIGC 属性值（未转义还原）。"""
    text = xml.decode("utf-8", "ignore") if isinstance(xml, bytes) else xml
    marker = f"{XMP_NS_PREFIX}:AIGC="
    idx = text.find(marker)
    if idx < 0:
        return ""
    rest = text[idx + len(marker) :]
    quote = rest[:1]
    if quote not in ("'", '"'):
        return ""
    end = rest.find(quote, 1)
    if end < 0:
        return ""
    return _xml_unescape(rest[1:end])


def _xml_escape(value: str) -> str:
    return (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("\n", "&#10;")
    )


def _xml_unescape(value: str) -> str:
    return (
        value.replace("&#10;", "\n")
        .replace("&quot;", '"')
        .replace("&gt;", ">")
        .replace("&lt;", "<")
        .replace("&amp;", "&")
    )


def be32(value: int) -> bytes:
    return value.to_bytes(4, "big")


def le32(value: int) -> bytes:
    return value.to_bytes(4, "little")


def read_be32(data: bytes, offset: int) -> int:
    return int.from_bytes(data[offset : offset + 4], "big")


def read_le32(data: bytes, offset: int) -> int:
    return int.from_bytes(data[offset : offset + 4], "little")


def align2(value: int) -> int:
    return value + (value & 1)
