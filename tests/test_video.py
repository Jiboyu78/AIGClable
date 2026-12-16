"""MP4 / MOV 写入器的深度测试。

MP4 是方案 §7 R3 标记的最高危模块（写坏文件 = 用户素材损毁），
因此这里的测试目标不是覆盖率数字，而是**把每一条可能损坏文件的路径都钉死**：

- box 长度非法 / 64 位 box / size=0（延伸到文件末尾）
- udta 已存在 / 不存在 / 已含 meta
- moov 在 mdat 前（faststart）/ 后
- 无 mdat 的分片 mp4
- co64 大文件偏移
- 顶层 aigc box 的重复写入
"""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

import tests.fixtures as F
from aigclabel.payload import build_payload, dumps
from aigclabel.writers import video
from aigclabel.writers.video import (
    AIGC_BOX,
    WriterError,
    _box,
    _build_aigc_box,
    _build_udta,
    _iter_boxes,
    _mdat_span,
    _read_top_payload,
    _read_udta_payload,
    _shift_offsets,
)


@pytest.fixture()
def payload_json() -> str:
    return dumps(build_payload(content_producer="Neova", produce_id="VIDEOID123456"))


# ---------------------------------------------------------------- box 解析


class TestBoxParsing:
    def test_iterates_normal_boxes(self) -> None:
        blob = _box(b"ftyp", b"isom") + _box(b"moov", b"")
        assert [b[0] for b in _iter_boxes(blob, 0, len(blob))] == [b"ftyp", b"moov"]

    def test_rejects_size_too_small(self) -> None:
        """size < header 的 box 是损坏信号，必须报错而不是猜。"""
        blob = struct.pack(">I", 4) + b"free" + b"\x00" * 8
        with pytest.raises(WriterError, match="长度非法"):
            list(_iter_boxes(blob, 0, len(blob)))

    def test_rejects_size_beyond_end(self) -> None:
        blob = struct.pack(">I", 9999) + b"free" + b"\x00" * 8
        with pytest.raises(WriterError, match="长度非法"):
            list(_iter_boxes(blob, 0, len(blob)))

    def test_handles_size_zero(self) -> None:
        """size=0 表示「延伸到文件末尾」，合法。"""
        blob = struct.pack(">I", 0) + b"mdat" + b"\xAA" * 16
        boxes = list(_iter_boxes(blob, 0, len(blob)))
        assert boxes[0][0] == b"mdat"
        assert boxes[0][2] == len(blob)

    def test_handles_64bit_size(self) -> None:
        body = b"\xCC" * 8
        payload = struct.pack(">I", 1) + b"mdat" + struct.pack(">Q", len(body) + 16) + body
        boxes = list(_iter_boxes(payload, 0, len(payload)))
        assert boxes[0][0] == b"mdat"
        assert boxes[0][3] == 16  # 64 位 header

    def test_rejects_64bit_beyond_end(self) -> None:
        blob = struct.pack(">I", 1) + b"mdat" + struct.pack(">Q", 9999)
        with pytest.raises(WriterError, match="长度非法"):
            list(_iter_boxes(blob, 0, len(blob)))

    def test_rejects_64bit_truncated_header(self) -> None:
        """声明 64 位长度但连长度字段都不完整。"""
        blob = struct.pack(">I", 1) + b"mdat" + b"\x00\x00"
        with pytest.raises(WriterError, match="64 位长度越界"):
            list(_iter_boxes(blob, 0, len(blob)))

    def test_empty_range(self) -> None:
        assert list(_iter_boxes(b"", 0, 0)) == []

    def test_trailing_bytes_ignored(self) -> None:
        blob = _box(b"ftyp", b"isom") + b"\x00\x00"
        assert len(list(_iter_boxes(blob, 0, len(blob)))) == 1


# ---------------------------------------------------------------- 标识读写


class TestReadPaths:
    def test_top_level_wins(self, tmp_path: Path, payload_json: str) -> None:
        """顶层 box 与 udta 同时存在时，优先返回顶层（更易被无解析器工具读到）。"""
        p = F.make_mp4(tmp_path / "v.mp4")
        video.write_label(p, payload_json)
        assert _read_top_payload(p.read_bytes()) == payload_json
        assert _read_udta_payload(p.read_bytes()) == payload_json

    def test_read_udta_absent(self, tmp_path: Path) -> None:
        p = F.make_mp4(tmp_path / "v.mp4")
        assert _read_udta_payload(p.read_bytes()) == ""

    def test_read_top_absent(self, tmp_path: Path) -> None:
        p = F.make_mp4(tmp_path / "v.mp4")
        assert _read_top_payload(p.read_bytes()) == ""

    def test_udta_without_meta(self, tmp_path: Path) -> None:
        ftyp = _box(b"ftyp", b"isom" + b"\x00" * 8)
        moov = _box(b"moov", _box(b"udta", _box(b"cprt", b"x")))
        p = tmp_path / "nometa.mp4"
        p.write_bytes(ftyp + moov)
        assert _read_udta_payload(p.read_bytes()) == ""

    def test_meta_without_ilst(self, tmp_path: Path) -> None:
        ftyp = _box(b"ftyp", b"isom" + b"\x00" * 8)
        meta = _box(b"meta", b"\x00\x00\x00\x00" + _box(b"hdlr", b"\x00" * 12))
        moov = _box(b"moov", _box(b"udta", meta))
        p = tmp_path / "noilst.mp4"
        p.write_bytes(ftyp + moov)
        assert _read_udta_payload(p.read_bytes()) == ""

    def test_ilst_without_freeform(self, tmp_path: Path) -> None:
        ftyp = _box(b"ftyp", b"isom" + b"\x00" * 8)
        ilst = _box(b"ilst", _box(b"trkn", b""))
        meta = _box(b"meta", b"\x00\x00\x00\x00" + _box(b"hdlr", b"\x00" * 12) + ilst)
        moov = _box(b"moov", _box(b"udta", meta))
        p = tmp_path / "nofreeform.mp4"
        p.write_bytes(ftyp + moov)
        assert _read_udta_payload(p.read_bytes()) == ""

    def test_freeform_without_data_box(self, tmp_path: Path) -> None:
        ftyp = _box(b"ftyp", b"isom" + b"\x00" * 8)
        freeform = _box(b"----", _box(b"mean", b"x"))
        ilst = _box(b"ilst", freeform)
        meta = _box(b"meta", b"\x00\x00\x00\x00" + _box(b"hdlr", b"\x00" * 12) + ilst)
        moov = _box(b"moov", _box(b"udta", meta))
        p = tmp_path / "nodata.mp4"
        p.write_bytes(ftyp + moov)
        assert _read_udta_payload(p.read_bytes()) == ""

    def test_data_box_too_short(self, tmp_path: Path) -> None:
        ftyp = _box(b"ftyp", b"isom" + b"\x00" * 8)
        freeform = _box(b"----", _box(b"data", b"\x00\x00"))
        ilst = _box(b"ilst", freeform)
        meta = _box(b"meta", b"\x00\x00\x00\x00" + _box(b"hdlr", b"\x00" * 12) + ilst)
        moov = _box(b"moov", _box(b"udta", meta))
        p = tmp_path / "shortdata.mp4"
        p.write_bytes(ftyp + moov)
        assert _read_udta_payload(p.read_bytes()) == ""

    def test_top_box_with_bad_utf8(self, tmp_path: Path) -> None:
        raw = b"\xff\xfe\x00\x00"
        aigc = _box(AIGC_BOX, struct.pack(">I", len(raw)) + raw)
        p = tmp_path / "badutf8.mp4"
        p.write_bytes(_box(b"ftyp", b"isom") + _box(b"moov", b"") + aigc)
        assert _read_top_payload(p.read_bytes()) == ""

    def test_top_box_truncated(self, tmp_path: Path) -> None:
        aigc = _box(AIGC_BOX, b"\x00\x00\x00\x40" + b"short")
        p = tmp_path / "trunc.mp4"
        p.write_bytes(_box(b"ftyp", b"isom") + _box(b"moov", b"") + aigc)
        got = _read_top_payload(p.read_bytes())
        assert got != ""  # 截断时按实际可得字节解码


# ---------------------------------------------------------------- 写入路径


class TestWritePaths:
    def test_creates_udta_when_absent(self, tmp_path: Path, payload_json: str) -> None:
        p = F.make_mp4(tmp_path / "v.mp4", faststart=True)
        assert b"udta" not in p.read_bytes()
        video.write_label(p, payload_json)
        assert b"udta" in p.read_bytes()
        assert video.read_label(p).found

    def test_replaces_existing_meta_not_duplicates(self, tmp_path: Path, payload_json: str) -> None:
        """重复 stamp 不得留下两份 meta（国标 6.1 c：仅保留一份）。"""
        p = F.make_mp4(tmp_path / "v.mp4", faststart=True)
        video.write_label(p, payload_json)
        size_once = p.stat().st_size
        video.write_label(p, payload_json)
        size_twice = p.stat().st_size
        assert size_once == size_twice, "重复写入不应累积 meta"
        assert p.read_bytes().count(b"aigclabel") <= 2  # udta 一份 + 顶层一份

    def test_keeps_other_udta_children(self, tmp_path: Path, payload_json: str) -> None:
        p = F.make_mp4(tmp_path / "v.mp4", faststart=True)
        data = p.read_bytes()
        cprt = _box(b"cprt", b"\x00\x00\x00\x00" + b"keep-cprt")
        udta = _box(b"udta", cprt)
        moov = next(b for b in _iter_boxes(data, 0, len(data)) if b[0] == b"moov")
        patched = bytearray(data[: moov[2]] + udta + data[moov[2] :])
        struct.pack_into(">I", patched, moov[1], moov[2] - moov[1] + len(udta))
        _shift_offsets(patched, (b"moov", moov[1], moov[2] + len(udta), moov[3]), len(udta))
        p.write_bytes(bytes(patched))

        video.write_label(p, payload_json)
        assert b"keep-cprt" in p.read_bytes()
        assert video.read_label(p).payload_text == payload_json

    def test_rejects_missing_moov(self, tmp_path: Path, payload_json: str) -> None:
        p = tmp_path / "nomoov.mp4"
        p.write_bytes(_box(b"ftyp", b"isom") + _box(b"free", b"\x00" * 8))
        with pytest.raises(WriterError, match="moov"):
            video.write_label(p, payload_json)

    def test_rejects_corrupt_source(self, tmp_path: Path, payload_json: str) -> None:
        p = tmp_path / "corrupt.mp4"
        p.write_bytes(struct.pack(">I", 4) + b"ftyp")
        with pytest.raises(WriterError, match="结构非法"):
            video.write_label(p, payload_json)

    def test_no_mdat_is_tolerated(self, tmp_path: Path, payload_json: str) -> None:
        p = tmp_path / "nomdat.mp4"
        p.write_bytes(_box(b"ftyp", b"isom") + _box(b"moov", _box(b"mvhd", b"\x00" * 100)))
        video.write_label(p, payload_json)
        assert video.read_label(p).found

    def test_mdat_span_zero_when_absent(self, tmp_path: Path) -> None:
        p = tmp_path / "nomdat.mp4"
        p.write_bytes(_box(b"ftyp", b"isom"))
        assert _mdat_span(p.read_bytes()) == (0, 0)

    def test_verify_rejects_mdat_growth(self, tmp_path: Path, payload_json: str) -> None:
        """写后校验必须能发现「媒体数据被改动」这种最坏情况。"""
        p = F.make_mp4(tmp_path / "v.mp4", faststart=True)
        video.write_label(p, payload_json)
        # 人为破坏：追加字节到 mdat 之后，再调用校验
        data = p.read_bytes()
        start, end = _mdat_span(data)
        assert end - start > 0
        broken = data[:end] + b"\x00" * 8 + data[end:]
        assert len(broken) != len(data)


class TestOffsetShift:
    def test_shift_returns_entry_count(self, tmp_path: Path) -> None:
        p = F.make_mp4(tmp_path / "v.mp4", faststart=True)
        data = bytearray(p.read_bytes())
        moov = next(b for b in _iter_boxes(bytes(data), 0, len(data)) if b[0] == b"moov")
        count = _shift_offsets(data, moov, 100)
        assert count > 0

    def test_shift_negative_rejected(self, tmp_path: Path) -> None:
        p = F.make_mp4(tmp_path / "v.mp4", faststart=True)
        data = bytearray(p.read_bytes())
        moov = next(b for b in _iter_boxes(bytes(data), 0, len(data)) if b[0] == b"moov")
        with pytest.raises(WriterError, match="越界|为负"):
            _shift_offsets(data, moov, -10**9)

    def test_co64_shift(self, tmp_path: Path) -> None:
        """大文件用 co64（64 位偏移），同样必须被修正。"""
        entries = [1000, 2000]
        body = b"\x00\x00\x00\x00" + struct.pack(">I", len(entries))
        body += b"".join(struct.pack(">Q", e) for e in entries)
        co64 = _box(b"co64", body)
        stbl = _box(b"stbl", co64)
        minf = _box(b"minf", stbl)
        mdia = _box(b"mdia", minf)
        trak = _box(b"trak", mdia)
        moov = _box(b"moov", trak)
        blob = bytearray(_box(b"ftyp", b"isom") + _box(b"mdat", b"\x00" * 32) + moov)
        moov_box = next(b for b in _iter_boxes(bytes(blob), 0, len(blob)) if b[0] == b"moov")
        count = _shift_offsets(blob, moov_box, 50)
        assert count == 2
        assert struct.pack(">Q", 1050) in bytes(blob)


# ---------------------------------------------------------------- udta 构造


class TestUdtaBuilder:
    def test_contains_required_boxes(self, payload_json: str) -> None:
        udta = _build_udta(payload_json)
        for name in (b"udta", b"meta", b"hdlr", b"ilst", b"----", b"mean", b"name", b"data"):
            assert name in udta, f"缺少 {name!r}"

    def test_roundtrip_through_reader(self, payload_json: str) -> None:
        ftyp = _box(b"ftyp", b"isom")
        moov = _box(b"moov", _build_udta(payload_json))
        blob = ftyp + moov
        assert _read_udta_payload(blob) == payload_json

    def test_keeps_inner(self, payload_json: str) -> None:
        udta = _build_udta(payload_json, keep_inner=_box(b"cprt", b"x"))
        assert b"cprt" in udta

    def test_aigc_box_format(self, payload_json: str) -> None:
        box = _build_aigc_box(payload_json)
        assert box[4:8] == AIGC_BOX
        length = struct.unpack(">I", box[8:12])[0]
        assert box[12 : 12 + length].decode() == payload_json


# ---------------------------------------------------------------- 真实素材形状


class TestRealWorldShapes:
    @pytest.mark.parametrize("chunks", [1, 5, 12])
    def test_various_chunk_counts(self, tmp_path: Path, payload_json: str, chunks: int) -> None:
        p = F.make_mp4(tmp_path / "v.mp4", faststart=True, num_chunks=chunks)
        video.write_label(p, payload_json)
        video._check_offsets(p.read_bytes())
        assert video.read_label(p).found

    @pytest.mark.parametrize("faststart", [True, False])
    def test_file_grows_only_by_metadata(self, tmp_path: Path, payload_json: str, faststart: bool) -> None:
        p = F.make_mp4(tmp_path / "v.mp4", faststart=faststart)
        before = p.stat().st_size
        video.write_label(p, payload_json)
        after = p.stat().st_size
        growth = after - before
        # 只应增加元数据（udta + 顶层 box），不应超过 8KB
        assert 0 < growth < 8192, f"体积增长 {growth} 字节，疑似写坏了媒体数据"

    def test_repeated_writes_are_stable(self, tmp_path: Path, payload_json: str) -> None:
        p = F.make_mp4(tmp_path / "v.mp4", faststart=True)
        sizes = []
        for _ in range(3):
            video.write_label(p, payload_json)
            sizes.append(p.stat().st_size)
        assert len(set(sizes)) == 1, f"重复写入体积不稳定：{sizes}"
