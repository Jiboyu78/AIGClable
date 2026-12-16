"""图片隐式标识写入：JPEG / PNG / WebP。

全部采用**字节级容器改写**，不经过 Pillow 重新编码，因此像素与其余元数据保持一致。

落盘位置（container_map）：
- JPEG → APP1 XMP，属性 ``aigc:AIGC``（XMP 比 COM 更被主流工具保留，且不破坏 EXIF）
- PNG  → ``tEXt`` chunk，keyword = ``AIGC``（uncompressed，兼容性优于 iTXt/zTXt）
- WebP → RIFF ``XMP `` chunk

注意：本模块内部的 ``_remove_existing`` 仅用于「保证只保留一份标识」（附录 E / 6.1 c），
**不对外暴露任何移除能力**（方案 §4.5 红线）。
"""

from __future__ import annotations

import struct
import zlib
from collections.abc import Callable
from pathlib import Path

from ..payload import validate_payload_json
from .base import ReadResult, WriterError, safe_write, xmp_extract_aigc, xmp_packet

XMP_SIG = b"http://ns.adobe.com/xap/1.0/\x00"
PNG_SIG = b"\x89PNG\r\n\x1a\n"
AIGC_KEYWORD = b"AIGC"


# ---------------------------------------------------------------- JPEG


def _jpeg_segments(data: bytes) -> list[tuple[int, int, int]]:
    """返回 [(marker, seg_start, seg_end)]，seg 覆盖 marker 与长度字段。"""
    if not data.startswith(b"\xff\xd8"):
        raise WriterError("不是 JPEG（缺少 SOI）")
    out: list[tuple[int, int, int]] = []
    pos = 2
    n = len(data)
    while pos + 4 <= n:
        if data[pos] != 0xFF:
            # 进入压缩数据区，停止
            break
        # 标准允许 marker 前有任意个 0xFF 填充字节；不跳过会把填充当成 marker，
        # 用 2 个垃圾字节当长度去切，导致段解析整体错位。
        while pos + 1 < n and data[pos] == 0xFF and data[pos + 1] == 0xFF:
            pos += 1
        if pos + 4 > n:
            break
        marker = data[pos + 1]
        if marker == 0xD9:  # EOI
            out.append((marker, pos, min(pos + 2, n)))
            break
        if marker == 0xDA:  # SOS，之后是熵编码数据
            length = struct.unpack(">H", data[pos + 2 : pos + 4])[0]
            out.append((marker, pos, pos + 2 + length))
            break
        if 0xD0 <= marker <= 0xD8 or marker == 0x01:
            out.append((marker, pos, pos + 2))
            pos += 2
            continue
        length = struct.unpack(">H", data[pos + 2 : pos + 4])[0]
        end = pos + 2 + length
        out.append((marker, pos, end))
        pos = end
    return out


def _jpeg_read(path: Path) -> ReadResult:
    data = path.read_bytes()
    for marker, start, end in _jpeg_segments(data):
        if marker != 0xE1:
            continue
        body = data[start + 4 : end]
        if not body.startswith(XMP_SIG):
            continue
        payload = xmp_extract_aigc(body[len(XMP_SIG) :])
        if payload:
            return ReadResult(True, payload, "JPEG:APP1/XMP:aigc:AIGC")
    return ReadResult(False, "", "JPEG:APP1/XMP:aigc:AIGC", "未找到 XMP AIGC 字段")


def _jpeg_write(path: Path, payload_json: str) -> None:
    data = path.read_bytes()
    xml = xmp_packet(payload_json)
    seg_body = XMP_SIG + xml
    if len(seg_body) + 2 > 0xFFFF:
        raise WriterError("XMP 载荷超过 JPEG APP1 上限（65533 字节），请缩短 ReservedCode")
    new_seg = b"\xff\xe1" + struct.pack(">H", len(seg_body) + 2) + seg_body

    segments = _jpeg_segments(data)
    if not segments:
        raise WriterError("JPEG 结构解析失败")

    # 统一路径：SOI + 新 XMP + 其余段（剔除旧 XMP，保证「仅保留一份」）+ 尾部
    pieces: list[bytes] = [data[:2], new_seg]
    last_end = 2
    for marker, start, end in segments:
        if start > last_end:
            pieces.append(data[last_end:start])
        is_xmp = marker == 0xE1 and data[start + 4 : end].startswith(XMP_SIG)
        if not is_xmp:
            pieces.append(data[start:end])
        last_end = end
    pieces.append(data[last_end:])
    _write(path, b"".join(pieces))


def _write(path: Path, blob: bytes) -> None:
    with path.open("wb") as fh:
        fh.write(blob)


# ---------------------------------------------------------------- PNG


def _png_chunks(data: bytes) -> list[tuple[bytes, int, int]]:
    """返回 [(type, chunk_start, chunk_end)]，含长度/类型/数据/CRC。"""
    if not data.startswith(PNG_SIG):
        raise WriterError("不是 PNG（签名不符）")
    out: list[tuple[bytes, int, int]] = []
    pos = len(PNG_SIG)
    n = len(data)
    while pos + 8 <= n:
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        end = pos + 12 + length
        if end > n:
            raise WriterError("PNG chunk 越界，文件可能已损坏")
        out.append((ctype, pos, end))
        pos = end
        if ctype == b"IEND":
            break
    return out


def _png_read(path: Path) -> ReadResult:
    data = path.read_bytes()
    for ctype, start, end in _png_chunks(data):
        if ctype not in (b"tEXt", b"iTXt", b"zTXt"):
            continue
        length = struct.unpack(">I", data[start : start + 4])[0]
        body = data[start + 8 : start + 8 + length]
        keyword, _, value = body.partition(b"\x00")
        if keyword != AIGC_KEYWORD:
            continue
        if ctype == b"zTXt":
            # 1 字节压缩方法 + zlib 数据
            try:
                value = zlib.decompress(value[1:])
            except zlib.error:
                return ReadResult(False, "", "PNG:tEXt:AIGC", "zTXt 解压失败")
        elif ctype == b"iTXt":
            # flag + method + lang\0 + translated\0 + text
            if value[:1] == b"\x01":
                try:
                    rest = value[2:]
                    _, _, rest = rest.partition(b"\x00")
                    _, _, rest = rest.partition(b"\x00")
                    value = zlib.decompress(rest)
                except zlib.error:
                    return ReadResult(False, "", "PNG:tEXt:AIGC", "iTXt 解压失败")
            else:
                rest = value[2:]
                _, _, rest = rest.partition(b"\x00")
                _, _, value = rest.partition(b"\x00")
        try:
            text = value.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if text:
            return ReadResult(True, text, f"PNG:{ctype.decode()}:AIGC")
    return ReadResult(False, "", "PNG:tEXt:AIGC", "未找到 AIGC 文本块")


def _png_write(path: Path, payload_json: str) -> None:
    data = path.read_bytes()
    body = AIGC_KEYWORD + b"\x00" + payload_json.encode("utf-8")
    chunk = (
        struct.pack(">I", len(body))
        + b"tEXt"
        + body
        + struct.pack(">I", zlib.crc32(b"tEXt" + body) & 0xFFFFFFFF)
    )
    pieces: list[bytes] = [PNG_SIG]
    inserted = False
    pos = len(PNG_SIG)
    for ctype, start, end in _png_chunks(data):
        if start > pos:
            pieces.append(data[pos:start])
        if ctype in (b"tEXt", b"zTXt", b"iTXt"):
            length = struct.unpack(">I", data[start : start + 4])[0]
            kw = data[start + 8 : start + 8 + length].split(b"\x00", 1)[0]
            if kw == AIGC_KEYWORD:
                pos = end
                continue  # 丢弃旧的，保证仅一份
        if ctype == b"IEND" and not inserted:
            pieces.append(chunk)
            inserted = True
        pieces.append(data[start:end])
        pos = end
    if not inserted:
        raise WriterError("PNG 缺少 IEND，拒绝写入")
    pieces.append(data[pos:])
    _write(path, b"".join(pieces))


# ---------------------------------------------------------------- WebP


def _webp_chunks(data: bytes) -> list[tuple[bytes, int, int]]:
    if not (data.startswith(b"RIFF") and data[8:12] == b"WEBP"):
        raise WriterError("不是 WebP（RIFF/WEBP 头不符）")
    out: list[tuple[bytes, int, int]] = []
    pos = 12
    n = len(data)
    while pos + 8 <= n:
        ctype = data[pos : pos + 4]
        size = struct.unpack("<I", data[pos + 4 : pos + 8])[0]
        end = min(pos + 8 + size + (size & 1), n)
        out.append((ctype, pos, end))
        pos = end
    return out


def _webp_read(path: Path) -> ReadResult:
    data = path.read_bytes()
    for ctype, start, end in _webp_chunks(data):
        if ctype != b"XMP ":
            continue
        size = struct.unpack("<I", data[start + 4 : start + 8])[0]
        payload = xmp_extract_aigc(data[start + 8 : start + 8 + size])
        if payload:
            return ReadResult(True, payload, "WebP:RIFF/XMP :aigc:AIGC")
    return ReadResult(False, "", "WebP:RIFF/XMP :aigc:AIGC", "未找到 XMP 块")


def _webp_canvas(data: bytes) -> tuple[int, int] | None:
    """从 VP8 / VP8L 块解析画布尺寸，用于把「简单格式」升级为「扩展格式」。

    - VP8（有损）：3 字节帧标记 + 起始码 9d 01 2a + 宽(14bit) + 高(14bit)
    - VP8L（无损）：签名 0x2f + 4 字节小端位流，低 14 位 = 宽-1，随后 14 位 = 高-1
    """
    for ctype, start, end in _webp_chunks(data):
        if ctype == b"VP8 ":
            payload = data[start + 8 : end]
            if len(payload) >= 10 and payload[3:6] == b"\x9d\x01\x2a":
                width = payload[6] | ((payload[7] & 0x3F) << 8)
                height = payload[8] | ((payload[9] & 0x3F) << 8)
                if width and height:
                    return width, height
            return None
        if ctype == b"VP8L":
            payload = data[start + 8 : end]
            if len(payload) >= 5 and payload[0] == 0x2F:
                bits = int.from_bytes(payload[1:5], "little")
                width = (bits & 0x3FFF) + 1
                height = ((bits >> 14) & 0x3FFF) + 1
                if width and height:
                    return width, height
            return None
        if ctype in (b"VP8X",):
            return None  # 已是扩展格式，不需要从这里推
    return None


def _build_vp8x(width: int, height: int, *, flags: int) -> bytes:
    """构造 VP8X 块：flags(1) + reserved(3) + 宽-1(3) + 高-1(3)。

    注意：规范存的是**尺寸减 1**（canvas width minus one）。
    直接存尺寸会让解码器拿到错误画布，出现「could not create decoder object」
    ——这是实锤过的缺陷。
    """
    payload = (
        bytes([flags & 0xFF])
        + b"\x00\x00\x00"
        + (width - 1).to_bytes(3, "little")
        + (height - 1).to_bytes(3, "little")
    )
    return b"VP8X" + struct.pack("<I", len(payload)) + payload


# 简单格式 → 扩展格式的标志位（WebP 规范）
VP8X_FLAG_ICC = 0x20
VP8X_FLAG_ALPHA = 0x10
VP8X_FLAG_EXIF = 0x08
VP8X_FLAG_XMP = 0x04


def _webp_write(path: Path, payload_json: str) -> None:
    data = path.read_bytes()
    xml = xmp_packet(payload_json)
    body = xml + (b"\x00" if len(xml) & 1 else b"")
    chunk = b"XMP " + struct.pack("<I", len(xml)) + body

    pieces: list[bytes] = [b"RIFF\x00\x00\x00\x00WEBP"]
    pos = 12
    replaced = False
    has_vp8x = False
    image_chunk_seen = False
    for ctype, start, end in _webp_chunks(data):
        if start > pos:
            pieces.append(data[pos:start])
        if ctype == b"VP8X":
            has_vp8x = True
        if ctype in (b"VP8 ", b"VP8L", b"VP8X") and not image_chunk_seen and not has_vp8x:
            # 简单格式 → 扩展格式：XMP 只在扩展格式里合法（WebP 规范），
            # 严格按规范实现的读取器在简单格式里不会找 XMP。
            canvas = _webp_canvas(data)
            if canvas is not None:
                flags = VP8X_FLAG_XMP
                for probe_type, probe_flag in (
                    (b"ICCP", VP8X_FLAG_ICC),
                    (b"EXIF", VP8X_FLAG_EXIF),
                    (b"ALPH", VP8X_FLAG_ALPHA),
                ):
                    if any(c[0] == probe_type for c in _webp_chunks(data)):
                        flags |= probe_flag
                pieces.append(_build_vp8x(canvas[0], canvas[1], flags=flags))
                image_chunk_seen = True
        if ctype == b"XMP ":
            if not replaced:
                pieces.append(chunk)
                replaced = True
            pos = end
            continue
        pieces.append(data[start:end])
        pos = end
    pieces.append(data[pos:])
    if not replaced:
        pieces.append(chunk)
    raw = b"".join(pieces)
    out = bytearray(raw)
    out[4:8] = struct.pack("<I", len(raw) - 8)

    # 已有 VP8X 时，补上 XMP 标志位（读取器据此才知道该找 XMP）
    if has_vp8x:
        idx = bytes(out).find(b"VP8X")
        if idx > 0:
            flags_offset = idx + 8
            out[flags_offset] |= VP8X_FLAG_XMP
    _write(path, bytes(out))


# ---------------------------------------------------------------- 公共入口


def read_label(path: Path, suffix: str | None = None) -> ReadResult:
    path = Path(path)
    suffix = (suffix or path.suffix).lower()
    try:
        if suffix in (".jpg", ".jpeg", ".jpe"):
            return _jpeg_read(path)
        if suffix == ".png":
            return _png_read(path)
        if suffix == ".webp":
            return _webp_read(path)
    except (OSError, WriterError, struct.error) as exc:
        return ReadResult(False, "", "", f"解析失败：{exc}")
    return ReadResult(False, "", "", f"不支持的图片容器：{suffix}")


def _verify_reader(expected: str, suffix: str) -> Callable[[Path], None]:
    def _verify(tmp: Path) -> None:
        got = read_label(tmp, suffix)
        if not got.found:
            raise WriterError(f"写入后校验失败：{got.note}")
        if got.payload_text != expected:
            raise WriterError("写入后回读的标识与期望值不一致")

    return _verify


def write_label(path: Path, payload_json: str) -> None:
    """写入隐式标识；已存在则替换为唯一一份。"""
    validate_payload_json(payload_json)
    path = Path(path)
    suffix = path.suffix.lower()

    def _mutate(tmp: Path) -> None:
        if suffix in (".jpg", ".jpeg", ".jpe"):
            _jpeg_write(tmp, payload_json)
        elif suffix == ".png":
            _png_write(tmp, payload_json)
        elif suffix == ".webp":
            _webp_write(tmp, payload_json)
        else:
            raise WriterError(f"不支持的图片容器：{suffix}")

    safe_write(path, _mutate, _verify_reader(payload_json, suffix))


def image_size(path: Path) -> tuple[int, int]:
    from PIL import Image

    with Image.open(path) as img:
        return img.size
