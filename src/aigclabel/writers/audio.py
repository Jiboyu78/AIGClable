"""音频隐式标识写入：MP3（ID3v2 TXXX）/ WAV（RIFF LIST-INFO）/ M4A（走 MP4 udta）。

选择 TXXX 而非 COMM：自定义描述符不会被播放器改写为「用户评论」，
且不同工具写 COMM 时会互相覆盖。ID3 实现为自研最小读写器，避免 mutagen 依赖。
"""

from __future__ import annotations

import struct
from collections.abc import Callable
from pathlib import Path

from ..payload import validate_payload_json
from . import video as _video
from .base import ReadResult, WriterError, safe_write

TXXX_DESC = "AIGC"
ID3_ENC_UTF8 = 3


# ---------------------------------------------------------------- ID3v2


def _syncsafe(n: int) -> bytes:
    return bytes([(n >> 21) & 0x7F, (n >> 14) & 0x7F, (n >> 7) & 0x7F, n & 0x7F])


def _unsyncsafe(b: bytes) -> int:
    return (b[0] << 21) | (b[1] << 14) | (b[2] << 7) | b[3]


def _id3_version(data: bytes) -> tuple[int, int, int, int]:
    """返回 (major, revision, flags, tag_size)。tag_size 含 header。"""
    if len(data) < 10 or data[:3] != b"ID3":
        return (0, 0, 0, 0)
    major, rev, flags = data[3], data[4], data[5]
    size = _unsyncsafe(data[6:10]) + 10
    return (major, rev, flags, size)


def _parse_id3_frames(tag: bytes, major: int) -> list[tuple[bytes, bytes]]:
    """解析帧列表，返回 [(frame_id, raw_frame_bytes)]。"""
    frames: list[tuple[bytes, bytes]] = []
    pos = 10
    n = len(tag)
    while pos + 10 <= n:
        fid = tag[pos : pos + 4]
        if not fid.strip(b"\x00") or not fid.isalnum():
            break
        if major >= 4:
            size = _unsyncsafe(tag[pos + 4 : pos + 8])
        else:
            size = struct.unpack(">I", tag[pos + 4 : pos + 8])[0]
        end = pos + 10 + size
        if size <= 0 or end > n:
            break
        frames.append((fid, tag[pos:end]))
        pos = end
    return frames


def _build_txxx(payload: str, major: int) -> bytes:
    """构造 TXXX 帧。

    编码字节必须与 ID3 版本匹配：
    - v2.4 允许 0x03 (UTF-8)
    - v2.3 **只允许** 0x00 (ISO-8859-1)、0x01 (UTF-16 带 BOM)、0x02 (UTF-16BE)。
      在 v2.3 里写 0x03 是非规范帧，id3lib 等解析器会拒绝或误读——
      这是实锤的缺陷，因此 v2.3 一律用 UTF-16。
    """
    if major >= 4:
        body = bytes([ID3_ENC_UTF8]) + TXXX_DESC.encode("utf-8") + b"\x00" + payload.encode("utf-8")
        header = b"TXXX" + _syncsafe(len(body)) + b"\x00\x00"
    else:
        # UTF-16LE + BOM；终止符是 0x00 0x00（UTF-16 的 NUL 是两个字节）
        desc = TXXX_DESC.encode("utf-16-le")
        desc = b"\xff\xfe" + desc + b"\x00\x00"
        value = b"\xff\xfe" + payload.encode("utf-16-le")
        body = bytes([1]) + desc + value
        header = b"TXXX" + struct.pack(">I", len(body)) + b"\x00\x00"
    return header + body


def _decode_id3_text(data: bytes, enc: int) -> str:
    """按 ID3 编码字节解码文本。v2.3 的 0x01 是 UTF-16 带 BOM。"""
    if enc == 3:
        return data.decode("utf-8", "replace")
    if enc == 2:
        return data.decode("utf-16-be", "replace")
    if enc == 1:
        return data.decode("utf-16", "replace")  # BOM 决定字节序
    return data.decode("latin-1", "replace")


def _split_txxx_body(body: bytes) -> tuple[str, str] | None:
    """拆 TXXX 帧 body：[encoding] + desc + 终止符 + value。

    UTF-16 必须先解码、再按字符 ``\\x00`` 切分：用字节 ``b"\\x00\\x00"`` 去切
    会把上一个字符的低位 00 误当成终止符（"AIGC" 的 UTF-16LE 以 43 00 结尾，
    加上终止符后有 3 个连续 00，切分点会提前一个字节，导致描述符解码乱码）。
    这是实锤过的读取侧缺陷。
    """
    if not body:
        return None
    enc = body[0]
    rest = body[1:]
    if enc in (1, 2):
        try:
            decoded = rest.decode("utf-16" if enc == 1 else "utf-16-be", "replace")
        except (UnicodeDecodeError, LookupError):
            return None
        desc, sep, value = decoded.partition("\x00")
        if not sep:
            return None
        # ID3 允许每个字符串自带 BOM（mutagen 也这么写）；解码后它会残留为 U+FEFF，
        # 不剥离会破坏载荷的逐字节一致性（回读比写入多一个字符）。
        return desc.lstrip("\ufeff"), value.lstrip("\ufeff")
    raw_desc, b_sep, raw_value = rest.partition(b"\x00")
    if not b_sep:
        return None
    return _decode_id3_text(raw_desc, enc), _decode_id3_text(raw_value, enc)


def _frame_payload(frame: bytes, major: int) -> bytes:
    if major >= 4:
        size = _unsyncsafe(frame[4:8])
    else:
        size = struct.unpack(">I", frame[4:8])[0]
    return frame[10 : 10 + size]


def _mp3_read(path: Path) -> ReadResult:
    data = path.read_bytes()
    major, _rev, _flags, tag_size = _id3_version(data)
    if tag_size == 0:
        return ReadResult(False, "", "MP3:ID3v2:TXXX:AIGC", "无 ID3v2 标签")
    tag = data[:tag_size]
    for fid, frame in _parse_id3_frames(tag, major):
        if fid != b"TXXX":
            continue
        body = _frame_payload(frame, major)
        parts = _split_txxx_body(body)
        if parts is None:
            continue
        desc_text, text = parts
        if desc_text != TXXX_DESC:
            continue
        if text:
            return ReadResult(True, text, "MP3:ID3v2:TXXX:AIGC")
    return ReadResult(False, "", "MP3:ID3v2:TXXX:AIGC", "未找到 TXXX:AIGC 帧")


def _mp3_write(path: Path, payload_json: str) -> None:
    data = path.read_bytes()
    major, _rev, _flags, tag_size = _id3_version(data)
    if tag_size == 0:
        major = 4  # 无标签时写 ID3v2.4（UTF-8 原生支持）
        existing_frames: list[tuple[bytes, bytes]] = []
        audio = data
    else:
        existing_frames = _parse_id3_frames(data[:tag_size], major)
        audio = data[tag_size:]

    def _is_our_txxx(fid: bytes, frame: bytes) -> bool:
        if fid != b"TXXX":
            return False
        body = _frame_payload(frame, major)
        parts = _split_txxx_body(body)
        if parts is None:
            return False
        return parts[0] == TXXX_DESC

    kept = [frame for fid, frame in existing_frames if not _is_our_txxx(fid, frame)]
    new_frame = _build_txxx(payload_json, major)
    body = b"".join(kept) + new_frame
    # 保留 padding，便于后续工具追加帧
    padding = b"\x00" * 256
    body += padding
    header = b"ID3" + bytes([major, 0, 0]) + _syncsafe(len(body))
    blob = header + body + audio
    with path.open("wb") as fh:
        fh.write(blob)


# ---------------------------------------------------------------- WAV


def _wav_read(path: Path) -> ReadResult:
    try:
        chunks = _wav_parse(path.read_bytes())
    except WriterError as exc:
        return ReadResult(False, "", "WAV:LIST-INFO:AIGC", str(exc))
    for cid, payload in chunks:
        if cid != b"LIST" or payload[:4] != b"INFO":
            continue
        for sid, sub in _info_children(payload):
            if sid != b"AIGC":
                continue
            try:
                return ReadResult(True, sub.rstrip(b"\x00").decode("utf-8"), "WAV:LIST-INFO:AIGC")
            except UnicodeDecodeError:
                return ReadResult(False, "", "WAV:LIST-INFO:AIGC", "AIGC 子块编码非法")
    return ReadResult(False, "", "WAV:LIST-INFO:AIGC", "未找到 LIST-INFO/AIGC")


def _wav_parse(data: bytes) -> list[tuple[bytes, bytes]]:
    """解析 RIFF 分块，返回 [(id, payload)]。

    RIFF 的每个分块按偶数字节对齐；payload 长度为奇数时尾部有 1 字节填充。
    """
    if not (data.startswith(b"RIFF") and data[8:12] == b"WAVE"):
        raise WriterError("不是 WAV（RIFF/WAVE 头不符）")
    chunks: list[tuple[bytes, bytes]] = []
    pos = 12
    n = len(data)
    while pos + 8 <= n:
        cid = data[pos : pos + 4]
        size = struct.unpack("<I", data[pos + 4 : pos + 8])[0]
        payload = data[pos + 8 : pos + 8 + size]
        if len(payload) != size:
            # 末尾被截断：截断的分块不能保留，否则重建后文件更坏
            break
        chunks.append((cid, payload))
        pos += 8 + size + (size & 1)
    return chunks


def _wav_build(chunks: list[tuple[bytes, bytes]]) -> bytes:
    body = bytearray(b"WAVE")
    for cid, payload in chunks:
        pad = b"\x00" if len(payload) & 1 else b""
        body += cid + struct.pack("<I", len(payload)) + payload + pad
    return b"RIFF" + struct.pack("<I", len(body)) + bytes(body)


def _info_children(payload: bytes) -> list[tuple[bytes, bytes]]:
    """解析 LIST/INFO 的子块（同样按偶数对齐）。"""
    if payload[:4] != b"INFO":
        return []
    out: list[tuple[bytes, bytes]] = []
    pos = 4
    n = len(payload)
    while pos + 8 <= n:
        sid = payload[pos : pos + 4]
        size = struct.unpack("<I", payload[pos + 4 : pos + 8])[0]
        data = payload[pos + 8 : pos + 8 + size]
        if len(data) != size:
            break
        out.append((sid, data))
        pos += 8 + size + (size & 1)
    return out


def _wav_write(path: Path, payload_json: str) -> None:
    data = path.read_bytes()
    chunks = _wav_parse(data)
    if not chunks:
        raise WriterError("WAV 没有任何可解析的分块")

    value = payload_json.encode("utf-8")
    replaced = False
    rebuilt: list[tuple[bytes, bytes]] = []

    for cid, payload in chunks:
        if cid == b"LIST" and payload[:4] == b"INFO":
            # 保留其它 INFO 子块，剔除旧的 AIGC，再追加唯一一份
            subs = [(sid, p) for sid, p in _info_children(payload) if sid != b"AIGC"]
            if not replaced:
                subs.append((b"AIGC", value))
                replaced = True
            inner = bytearray(b"INFO")
            for sid, p in subs:
                pad = b"\x00" if len(p) & 1 else b""
                inner += sid + struct.pack("<I", len(p)) + p + pad
            rebuilt.append((b"LIST", bytes(inner)))
            continue
        rebuilt.append((cid, payload))

    if not replaced:
        inner = bytearray(b"INFO")
        inner += b"AIGC" + struct.pack("<I", len(value)) + value
        if len(value) & 1:
            inner += b"\x00"
        rebuilt.append((b"LIST", bytes(inner)))

    with path.open("wb") as fh:
        fh.write(_wav_build(rebuilt))


# ---------------------------------------------------------------- 公共入口


def read_label(path: Path, suffix: str | None = None) -> ReadResult:
    path = Path(path)
    suffix = (suffix or path.suffix).lower()
    try:
        if suffix == ".mp3":
            return _mp3_read(path)
        if suffix == ".wav":
            return _wav_read(path)
        if suffix == ".m4a":
            return _video.read_label(path)
    except (OSError, WriterError, struct.error) as exc:
        return ReadResult(False, "", "", f"解析失败：{exc}")
    return ReadResult(False, "", "", f"不支持的音频容器：{suffix}")


def _verify(expected: str, suffix: str) -> Callable[[Path], None]:
    def _check(tmp: Path) -> None:
        got = read_label(tmp, suffix)
        if not got.found:
            raise WriterError(f"写入后校验失败：{got.note}")
        if got.payload_text != expected:
            raise WriterError("写入后回读的标识与期望值不一致")

    return _check


def write_label(path: Path, payload_json: str) -> None:
    validate_payload_json(payload_json)
    path = Path(path)
    suffix = path.suffix.lower()

    def _mutate(tmp: Path) -> None:
        if suffix == ".mp3":
            _mp3_write(tmp, payload_json)
        elif suffix == ".wav":
            _wav_write(tmp, payload_json)
        elif suffix == ".m4a":
            _video._mp4_write(tmp, payload_json)  # 同包内复用 MP4 实现
        else:
            raise WriterError(f"不支持的音频容器：{suffix}")

    safe_write(path, _mutate, _verify(payload_json, suffix))
