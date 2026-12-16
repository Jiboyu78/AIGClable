"""视频隐式标识写入：MP4 / MOV（ISO BMFF）。

方案 §7 R3 把「MP4 写入损坏视频」列为最高危技术风险，因此本实现刻意选择最保守的路径：

1. 隐式标识写入 ``moov.udta.meta.ilst`` 下的 freeform 项（`----`/AIGC），
   这是 Apple/QuickTime 生态的标准自定义元数据位，播放器会忽略而不报错。
2. 顶层 ``aigc`` box **追加在文件末尾**，绝不插在 moov 与 mdat 之间 ——
   这样无论 moov 在前还是在后，都不会移动 mdat。
3. 若 moov 位于 mdat 之前（faststart），moov 变长会使 mdat 后移，此时**必须**
   同步修正 stco/co64 的全部 chunk offset，否则文件能解析但画面全黑。
4. 写后校验四件事：box 结构可解析、回读标识一致、mdat 长度不变、所有 stco 落在 mdat 内。
"""

from __future__ import annotations

import struct
from collections.abc import Callable, Iterator
from pathlib import Path

from ..payload import validate_payload_json
from .base import ReadResult, WriterError, safe_write

CONTAINER_BOXES = {
    b"moov", b"trak", b"mdia", b"minf", b"stbl", b"udta", b"meta",
    b"ilst", b"dinf", b"edts", b"mvex", b"moof", b"traf",
}
# meta 是 FullBox：body 前 4 字节是 version/flags
FULLBOX_CONTAINERS = {b"meta"}
AIGC_BOX = b"aigc"


def _iter_boxes(data: bytes, start: int, end: int) -> Iterator[tuple[bytes, int, int, int]]:
    pos = start
    while pos + 8 <= end:
        size = struct.unpack(">I", data[pos : pos + 4])[0]
        btype = data[pos + 4 : pos + 8]
        header = 8
        if size == 1:
            if pos + 16 > end:
                raise WriterError("box 64 位长度越界")
            size = struct.unpack(">Q", data[pos + 8 : pos + 16])[0]
            header = 16
        elif size == 0:
            size = end - pos
        if size < header or pos + size > end:
            raise WriterError(f"box {btype!r} 长度非法（size={size} at {pos}）")
        yield btype, pos, pos + size, header
        pos += size


def _box(btype: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", len(payload) + 8) + btype + payload


def _build_aigc_box(payload_json: str) -> bytes:
    raw = payload_json.encode("utf-8")
    return _box(AIGC_BOX, struct.pack(">I", len(raw)) + raw)


def _freeform(payload_json:str)->bytes:
    raw = payload_json.encode("utf-8")
    data_box = _box(b"data", struct.pack(">I", 1) + b"\x00\x00\x00\x00" + raw)
    return _box(b"----", _box(b"mean", b"\0\0\0\0aigclabel") + _box(b"name", b"\0\0\0\0AIGC") + data_box)


def _ours(data:bytes, start:int, end:int)->bool:
    tags={tag:data[a+h:b].lstrip(b"\0") for tag,a,b,h in _iter_boxes(data,start,end) if tag in (b"mean",b"name")}
    return tags.get(b"mean")==b"aigclabel" and tags.get(b"name")==b"AIGC"


def _update_meta(data:bytes, start:int, end:int, payload:str)->bytes:
    """Retain the handler and unrelated metadata verbatim."""
    chunks=[data[start:start+4]]
    updated=False
    for kind,a,b,h in _iter_boxes(data,start+4,end):
        if kind!=b"ilst" or updated:
            chunks.append(data[a:b])
            continue
        kept=[data[i:j] for tag,i,j,size in _iter_boxes(data,a+h,b) if tag!=b"----" or not _ours(data,i+size,j)]
        chunks.append(_box(b"ilst",b"".join(kept)+_freeform(payload)))
        updated=True
    if not updated:
        chunks.append(_box(b"ilst",_freeform(payload)))
    return _box(b"meta",b"".join(chunks))


def _build_udta(payload_json: str, keep_inner: bytes = b"") -> bytes:
    ilst = _box(b"ilst", _freeform(payload_json))
    hdlr_payload = (
        b"\x00\x00\x00\x00"  # version + flags
        + b"\x00\x00\x00\x00"  # predefined
        + b"mdir"  # handler type
        + b"\x00" * 12  # reserved
        + b"\x00"  # name (empty, null-terminated)
    )
    meta = _box(b"meta", b"\x00\x00\x00\x00" + _box(b"hdlr", hdlr_payload) + ilst)
    return _box(b"udta", keep_inner + meta)


def _moov_children(
    data: bytes, moov_start: int, moov_end: int, moov_header: int
) -> Iterator[tuple[bytes, int, int, int]]:
    return _iter_boxes(data, moov_start + moov_header, moov_end)


def _read_udta_payload(data: bytes) -> str:
    moov = next((b for b in _iter_boxes(data, 0, len(data)) if b[0] == b"moov"), None)
    if moov is None:
        return ""
    udta = next((b for b in _moov_children(data, moov[1], moov[2], moov[3]) if b[0] == b"udta"), None)
    if udta is None:
        return ""
    meta = next((b for b in _iter_boxes(data, udta[1] + udta[3], udta[2]) if b[0] == b"meta"), None)
    if meta is None:
        return ""
    ilst = next(
        (b for b in _iter_boxes(data, meta[1] + meta[3] + 4, meta[2]) if b[0] == b"ilst"), None
    )
    if ilst is None:
        return ""
    for btype, bs, be, bh in _iter_boxes(data, ilst[1] + ilst[3], ilst[2]):
        if btype != b"----" or not _ours(data,bs+bh,be):
            continue
        for sb, ss, se, sh in _iter_boxes(data, bs + bh, be):
            if sb != b"data":
                continue
            body = data[ss + sh : se]
            if len(body) <= 8:
                continue
            try:
                return body[8:].decode("utf-8")
            except UnicodeDecodeError:
                return ""
    return ""


def _read_top_payload(data: bytes) -> str:
    for btype, bs, be, bh in _iter_boxes(data, 0, len(data)):
        if btype != AIGC_BOX:
            continue
        body = data[bs + bh : be]
        if len(body) < 4:
            continue
        length = struct.unpack(">I", body[:4])[0]
        try:
            return body[4 : 4 + length].decode("utf-8")
        except UnicodeDecodeError:
            return ""
    return ""


def _mdat_span(data: bytes) -> tuple[int, int]:
    """返回 mdat 载荷 (start, end)；无 mdat 时返回 (0, 0)。"""
    for btype, bs, be, bh in _iter_boxes(data, 0, len(data)):
        if btype == b"mdat":
            return bs + bh, be
    return 0, 0


def _shift_offsets(buf: bytearray, moov: tuple[bytes, int, int, int], delta: int) -> int:
    """把 moov 内所有 stco/co64 的偏移量整体加 delta，返回修正条目数。

    ``moov`` 为 (box 类型, 起始, 结束, 头长度)；接受 4 元组是为了与 _iter_boxes 的产出直接对接。
    """
    _t, moov_start, moov_end, moov_header = moov
    count = 0
    stack: list[tuple[int, int]] = [(moov_start + moov_header, moov_end)]
    while stack:
        s, e = stack.pop()
        for btype, bs, be, bh in _iter_boxes(bytes(buf), s, e):
            body = bs + bh
            if btype in CONTAINER_BOXES:
                stack.append((body + (4 if btype in FULLBOX_CONTAINERS else 0), be))
            elif btype == b"stco":
                entries = struct.unpack(">I", buf[body + 4 : body + 8])[0]
                for i in range(entries):
                    off = body + 8 + i * 4
                    if off + 4 > be:
                        raise WriterError("stco 条目越界")
                    val = struct.unpack(">I", buf[off : off + 4])[0] + delta
                    if val < 0 or val > 0xFFFFFFFF:
                        raise WriterError("stco 偏移修正越界")
                    buf[off : off + 4] = struct.pack(">I", val)
                    count += 1
            elif btype == b"co64":
                entries = struct.unpack(">I", buf[body + 4 : body + 8])[0]
                for i in range(entries):
                    off = body + 8 + i * 8
                    if off + 8 > be:
                        raise WriterError("co64 条目越界")
                    val = struct.unpack(">Q", buf[off : off + 8])[0] + delta
                    if val < 0:
                        raise WriterError("co64 偏移修正为负")
                    buf[off : off + 8] = struct.pack(">Q", val)
                    count += 1
    return count


def read_label(path: Path) -> ReadResult:
    path = Path(path)
    try:
        data = path.read_bytes()
        list(_iter_boxes(data, 0, len(data)))
    except (OSError, WriterError, struct.error) as exc:
        return ReadResult(False, "", "", f"解析失败：{exc}")
    top = _read_top_payload(data)
    if top:
        return ReadResult(True, top, "MP4:top-level/aigc")
    udta = _read_udta_payload(data)
    if udta:
        return ReadResult(True, udta, "MP4:moov.udta.meta.ilst")
    return ReadResult(False, "", "MP4:moov.udta.meta.ilst", "未找到 AIGC 标识")


def _strip_trailing_aigc(data: bytes) -> bytes:
    """移除已有的顶层 ``aigc`` box。

    国标 6.1 c) 要求单个文件**仅保留一份**隐式标识。若不先清理，
    重复 stamp 会让顶层 box 不断累积（每次 +248 字节），
    既违反条款，也会让 probe 读到的可能是旧值。
    只处理顶层 box：udta 内的 meta 由 _build_udta 负责替换。
    """
    boxes = list(_iter_boxes(data, 0, len(data)))
    kept = [b for b in boxes if b[0] != AIGC_BOX]
    if len(kept) == len(boxes):
        return data
    return b"".join(data[b[1] : b[2]] for b in kept)


def _mp4_write(path: Path, payload_json: str) -> None:
    data = _strip_trailing_aigc(bytes(path.read_bytes()))
    boxes = list(_iter_boxes(data, 0, len(data)))
    moov = next((b for b in boxes if b[0] == b"moov"), None)
    if moov is None:
        raise WriterError("MP4 缺少 moov box，拒绝写入")

    mdat_payload_start, _mdat_end = _mdat_span(data)
    moov_start, moov_end, moov_header = moov[1], moov[2], moov[3]

    udta = next((b for b in _moov_children(data, moov_start, moov_end, moov_header) if b[0] == b"udta"), None)

    if udta is not None:
        keep = bytearray()
        updated=False
        for btype, bs, be, bh in _iter_boxes(data, udta[1] + udta[3], udta[2]):
            if btype == b"meta" and not updated:
                keep += _update_meta(data,bs+bh,be,payload_json)
                updated=True
            else:
                keep += data[bs:be]
        new_udta = _box(b"udta",bytes(keep)) if updated else _build_udta(payload_json, bytes(keep))
        ins_start, ins_end = udta[1], udta[2]
    else:
        new_udta = _build_udta(payload_json)
        ins_start = ins_end = moov_end

    buf = bytearray(data[:ins_start] + new_udta + data[ins_end:])
    delta = len(new_udta) - (ins_end - ins_start)

    new_moov_end = moov_end + delta
    if new_moov_end <= moov_start:
        raise WriterError("moov 长度异常")
    struct.pack_into(">I", buf, moov_start, new_moov_end - moov_start)

    # 只有插入点位于 mdat 载荷之前，chunk offset 才需要整体平移
    if delta and mdat_payload_start and ins_start <= mdat_payload_start:
        _shift_offsets(buf, (b"moov", moov_start, new_moov_end, moov_header), delta)

    # 顶层 aigc box 追加到文件末尾：永不移动 mdat
    buf += _build_aigc_box(payload_json)

    with path.open("wb") as fh:
        fh.write(bytes(buf))


def _check_offsets(data: bytes) -> None:
    mdat_start, mdat_end = _mdat_span(data)
    if not mdat_start:
        return
    moov = next((b for b in _iter_boxes(data, 0, len(data)) if b[0] == b"moov"), None)
    if moov is None:
        return
    stack: list[tuple[int, int]] = [(moov[1] + moov[3], moov[2])]
    checked = 0
    while stack:
        s, e = stack.pop()
        for btype, bs, be, bh in _iter_boxes(data, s, e):
            body = bs + bh
            if btype in CONTAINER_BOXES:
                stack.append((body + (4 if btype in FULLBOX_CONTAINERS else 0), be))
            elif btype == b"stco":
                entries = struct.unpack(">I", data[body + 4 : body + 8])[0]
                for i in range(entries):
                    off = body + 8 + i * 4
                    if off + 4 > be:
                        break
                    val = struct.unpack(">I", data[off : off + 4])[0]
                    if val and not (mdat_start <= val < mdat_end):
                        raise WriterError(f"stco 偏移 {val} 落在 mdat 外（视频会损坏）")
                    checked += 1
    if checked == 0:
        raise WriterError("未找到任何 chunk offset 条目，拒绝认为写入成功")


def _verify(expected: str, expect_mdat_len: int | None) -> Callable[[Path], None]:
    def _check(tmp: Path) -> None:
        data = tmp.read_bytes()
        try:
            list(_iter_boxes(data, 0, len(data)))
        except WriterError as exc:
            raise WriterError(f"写入后结构损坏：{exc}") from exc
        got = read_label(tmp)
        if not got.found:
            raise WriterError(f"写入后校验失败：{got.note}")
        if got.payload_text != expected:
            raise WriterError("写入后回读的标识与期望值不一致")
        if expect_mdat_len is not None:
            start, end = _mdat_span(data)
            if (end - start) != expect_mdat_len:
                raise WriterError("mdat 长度发生变化，媒体数据可能已损坏")
            _check_offsets(data)

    return _check


def write_label(path: Path, payload_json: str) -> None:
    validate_payload_json(payload_json)
    path = Path(path)
    src = path.read_bytes()
    try:
        list(_iter_boxes(src, 0, len(src)))
    except WriterError as exc:
        raise WriterError(f"源文件结构非法：{exc}") from exc
    mstart, mend = _mdat_span(src)
    mdat_len = (mend - mstart) if mstart else None

    def _mutate(tmp: Path) -> None:
        _mp4_write(tmp, payload_json)

    safe_write(path, _mutate, _verify(payload_json, mdat_len))
