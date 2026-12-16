"""边界与容错测试。

目的不只是提高覆盖率，而是覆盖「真实用户会遇到的坏输入」：
被截断的文件、伪造扩展名、带奇怪 chunk 的容器、非 UTF-8 文本等。
这些路径如果不测，线上就会以静默失败的方式出现。
"""

from __future__ import annotations

import json
import struct
import zlib
from pathlib import Path

import pytest

import tests.fixtures as F
from aigclabel.assets import detect_container, expand_paths, probe_asset, sha256_file
from aigclabel.models import MediaKind
from aigclabel.payload import (
    PayloadError,
    build_payload,
    derive_reserved_code,
    dumps,
    find_payload_in_blob,
    parse,
    try_parse,
    validate_payload_json,
)
from aigclabel.writers import audio, image, text, video
from aigclabel.writers.base import ReadResult, WriterError, xmp_extract_aigc, xmp_packet


@pytest.fixture()
def payload_json() -> str:
    return dumps(build_payload(content_producer="Neova", produce_id="EDGEID123456"))


# ---------------------------------------------------------------- payload


class TestPayloadEdgeCases:
    def test_validate_rejects_bad_label(self) -> None:
        bad = json.dumps({"AIGC": {"Label": "9", "ContentProducer": "P", "ProduceID": "X1234567"}})
        with pytest.raises(PayloadError, match="Label"):
            validate_payload_json(bad)

    def test_validate_rejects_empty_producer(self) -> None:
        bad = json.dumps({"AIGC": {"Label": "1", "ContentProducer": "", "ProduceID": "X1234567"}})
        with pytest.raises(PayloadError, match="ContentProducer"):
            validate_payload_json(bad)

    def test_validate_rejects_empty_produce_id(self) -> None:
        bad = json.dumps({"AIGC": {"Label": "1", "ContentProducer": "P", "ProduceID": ""}})
        with pytest.raises(PayloadError, match="ProduceID"):
            validate_payload_json(bad)

    def test_validate_rejects_oversized_reserved(self) -> None:
        bad = json.dumps(
            {"AIGC": {"Label": "1", "ContentProducer": "P", "ProduceID": "X1234567", "ReservedCode2": "z" * 300}}
        )
        with pytest.raises(PayloadError, match="ReservedCode2"):
            validate_payload_json(bad)

    def test_validate_accepts_good(self, payload_json: str) -> None:
        assert validate_payload_json(payload_json).content_producer == "Neova"

    def test_parse_rejects_non_json_non_base64(self) -> None:
        with pytest.raises(PayloadError, match="Base64"):
            parse("!!!not-base64!!!")

    def test_parse_rejects_json_without_aigc(self) -> None:
        with pytest.raises(PayloadError, match="AIGC"):
            parse('{"other": 1}')

    def test_parse_rejects_non_object_aigc(self) -> None:
        with pytest.raises(PayloadError, match="对象"):
            parse('{"AIGC": "string"}')

    def test_parse_rejects_invalid_json(self) -> None:
        with pytest.raises(PayloadError, match="JSON"):
            parse('{"AIGC": {')

    def test_parse_tolerates_missing_optional_fields(self) -> None:
        parsed = parse('{"AIGC":{"Label":"1","ContentProducer":"P","ProduceID":"X1234567"}}')
        assert parsed.reserved_code1 == ""
        assert parsed.content_propagator == ""

    def test_reserved_code_is_deterministic(self) -> None:
        assert derive_reserved_code("P", "I") == derive_reserved_code("P", "I")
        assert derive_reserved_code("P", "I") != derive_reserved_code("P", "J")

    def test_find_payload_in_blob_exact(self, payload_json: str) -> None:
        blob = b"\x00\xff junk " + payload_json.encode() + b" trailing"
        assert find_payload_in_blob(blob) == payload_json

    def test_find_payload_in_blob_without_leading_brace(self) -> None:
        """有时容器会存成 ``"AIGC":{...}`` 片段，仍应能定位。"""
        blob = b'prefix "AIGC":{"Label":"1"} suffix'
        found = find_payload_in_blob(blob)
        assert found is not None and "AIGC" in found

    def test_find_payload_returns_none_when_absent(self) -> None:
        assert find_payload_in_blob(b"nothing here") is None

    def test_find_payload_handles_escaped_quotes(self) -> None:
        blob = b'{"AIGC":{"Label":"1","ReservedCode1":"a\\"b"}}'
        assert find_payload_in_blob(blob) is not None

    def test_find_payload_handles_unterminated(self) -> None:
        assert find_payload_in_blob(b'{"AIGC":{"Label":"1"') is None

    def test_dumps_is_compact_and_stable(self) -> None:
        p = build_payload(content_producer="P", produce_id="ID12345678")
        assert dumps(p) == dumps(p)
        assert " " not in dumps(p)

    def test_try_parse_none_on_garbage(self) -> None:
        assert try_parse("garbage") is None


# ---------------------------------------------------------------- assets


class TestAssetDetection:
    def test_detects_jpeg_by_magic_not_extension(self, tmp_path: Path) -> None:
        """扩展名不可信：用户常把 PNG 存成 .jpg。"""
        png = F.make_png(tmp_path / "real.png")
        disguised = tmp_path / "disguised.jpg"
        disguised.write_bytes(png.read_bytes())
        assert detect_container(disguised) == "png"
        assert probe_asset(disguised).kind is MediaKind.IMAGE

    def test_detects_webp(self, tmp_path: Path) -> None:
        p = F.make_webp(tmp_path / "c.webp")
        assert detect_container(p) == "webp"

    def test_detects_wav_via_riff_subtype(self, tmp_path: Path) -> None:
        p = F.make_wav(tmp_path / "f.wav")
        assert detect_container(p) == "wav"

    def test_detects_mp4_and_mov_brand(self, tmp_path: Path) -> None:
        assert detect_container(F.make_mp4(tmp_path / "v.mp4")) == "mp4"
        mov = tmp_path / "v.mov"
        mov.write_bytes(b"\x00\x00\x00\x14ftypqt  " + b"\x00" * 32)
        assert detect_container(mov) == "mov"

    def test_detects_m4a_brand(self, tmp_path: Path) -> None:
        p = tmp_path / "a.m4a"
        p.write_bytes(b"\x00\x00\x00\x14ftypM4A " + b"\x00" * 32)
        assert detect_container(p) == "m4a"

    def test_mp3_without_id3(self, tmp_path: Path) -> None:
        p = tmp_path / "raw.mp3"
        p.write_bytes(b"\xff\xfb\x90\x64" + b"\x00" * 100)
        assert detect_container(p) == "mp3"

    def test_unknown_container_is_unsupported_not_compliant(self, tmp_path: Path) -> None:
        p = tmp_path / "x.bin"
        p.write_bytes(b"random bytes that are not media")
        asset = probe_asset(p)
        assert asset.supported is False
        assert "跳过" in asset.note

    def test_missing_file_raises(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            probe_asset(tmp_path / "nope.jpg")

    def test_directory_raises(self, tmp_path: Path) -> None:
        with pytest.raises(IsADirectoryError):
            probe_asset(tmp_path)

    def test_sha256_stable(self, tmp_path: Path) -> None:
        p = F.make_png(tmp_path / "b.png")
        assert sha256_file(p) == sha256_file(p)

    def test_expand_paths_directory(self, tmp_path: Path) -> None:
        F.make_png(tmp_path / "a.png")
        F.make_png(tmp_path / "b.png")
        assert len(expand_paths([str(tmp_path)])) == 2

    def test_expand_paths_glob_and_dedupe(self, tmp_path: Path) -> None:
        F.make_png(tmp_path / "a.png")
        paths = expand_paths([str(tmp_path / "*.png"), str(tmp_path / "a.png")])
        assert len(paths) == 1

    def test_expand_paths_missing_returns_empty(self, tmp_path: Path) -> None:
        assert expand_paths([str(tmp_path / "nope-*.png")]) == []


# ---------------------------------------------------------------- xmp


class TestXmpHelpers:
    def test_roundtrip_with_special_chars(self) -> None:
        payload = '{"AIGC":{"ContentProducer":"某&<>工作室"}}'
        xml = xmp_packet(payload)
        assert xmp_extract_aigc(xml) == payload

    def test_extract_returns_empty_without_attr(self) -> None:
        assert xmp_extract_aigc(b"<x:xmpmeta/>") == ""

    def test_extract_handles_single_quotes(self) -> None:
        xml = b'<' + b'a aigc:AIGC=\'{"AIGC":{}}\'/>'
        assert xmp_extract_aigc(xml) == '{"AIGC":{}}'


# ---------------------------------------------------------------- image edges


class TestImageEdgeCases:
    def test_read_unsupported_extension(self, tmp_path: Path) -> None:
        p = tmp_path / "x.gif"
        p.write_bytes(b"GIF89a")
        got = image.read_label(p)
        assert got.found is False
        assert "不支持" in got.note

    def test_read_corrupt_png(self, tmp_path: Path) -> None:
        p = tmp_path / "bad.png"
        p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 4)
        assert image.read_label(p).found is False

    def test_write_rejects_non_png(self, tmp_path: Path, payload_json: str) -> None:
        p = tmp_path / "fake.png"
        p.write_bytes(b"not a png")
        with pytest.raises(WriterError):
            image.write_label(p, payload_json)

    def test_read_itxt_chunk(self, tmp_path: Path) -> None:
        """部分工具写 iTXt 而非 tEXt，读取侧必须兼容。"""
        base = F.make_png(tmp_path / "i.png", (100, 100))
        data = base.read_bytes()
        # iTXt: flag(0) + method(0) + lang\0 + translated\0 + text
        payload = dumps(build_payload(content_producer="P", produce_id="ITXT12345678"))
        body = b"AIGC" + b"\x00" + b"\x00\x00" + b"\x00" + b"\x00" + payload.encode()
        chunk = struct.pack(">I", len(body)) + b"iTXt" + body + struct.pack(
            ">I", zlib.crc32(b"iTXt" + body) & 0xFFFFFFFF
        )
        idx = data.find(b"IEND") - 4
        base.write_bytes(data[:idx] + chunk + data[idx:])
        got = image.read_label(base)
        assert got.found
        assert got.payload_text == payload

    def test_read_ztxt_chunk(self, tmp_path: Path) -> None:
        base = F.make_png(tmp_path / "z.png", (100, 100))
        data = base.read_bytes()
        payload = dumps(build_payload(content_producer="P", produce_id="ZTXT12345678"))
        compressed = zlib.compress(payload.encode())
        body = b"AIGC" + b"\x00" + b"\x00" + compressed
        chunk = struct.pack(">I", len(body)) + b"zTXt" + body + struct.pack(
            ">I", zlib.crc32(b"zTXt" + body) & 0xFFFFFFFF
        )
        idx = data.find(b"IEND") - 4
        base.write_bytes(data[:idx] + chunk + data[idx:])
        assert image.read_label(base).payload_text == payload

    def test_jpeg_oversized_payload_rejected(self, tmp_path: Path) -> None:
        p = F.make_jpeg(tmp_path / "a.jpg")
        huge = json.dumps(
            {"AIGC": {"Label": "1", "ContentProducer": "P", "ProduceID": "X1234567", "ReservedCode1": "z" * 70000}}
        )
        with pytest.raises((WriterError, Exception)):
            image.write_label(p, huge)

    def test_webp_preserves_riff_size(self, tmp_path: Path, payload_json: str) -> None:
        p = F.make_webp(tmp_path / "c.webp")
        image.write_label(p, payload_json)
        data = p.read_bytes()
        assert struct.unpack("<I", data[4:8])[0] == len(data) - 8


# ---------------------------------------------------------------- audio edges


class TestAudioEdgeCases:
    def test_read_mp3_without_tag(self, tmp_path: Path) -> None:
        p = tmp_path / "raw.mp3"
        p.write_bytes(b"\xff\xfb\x90\x64" + b"\x00" * 200)
        got = audio.read_label(p)
        assert got.found is False
        assert "ID3v2" in got.note

    def test_write_mp3_without_existing_tag_creates_v24(self, tmp_path: Path, payload_json: str) -> None:
        p = tmp_path / "raw.mp3"
        p.write_bytes(b"\xff\xfb\x90\x64" + b"\x00" * 200)
        audio.write_label(p, payload_json)
        data = p.read_bytes()
        assert data[:3] == b"ID3"
        assert data[3] == 4
        assert audio.read_label(p).payload_text == payload_json

    def test_wav_preserves_other_info_fields(self, tmp_path: Path, payload_json: str) -> None:
        p = F.make_wav(tmp_path / "f.wav")
        data = p.read_bytes()
        # 手工塞一个 INAM 子块
        sub = b"INAM" + struct.pack("<I", 4) + b"test"
        list_body = b"INFO" + sub
        chunk = b"LIST" + struct.pack("<I", len(list_body)) + list_body
        idx = data.find(b"data")  # 插在 data 分块之前（不能减 4，那会插进上一块的载荷里）
        p.write_bytes(data[:idx] + chunk + data[idx:])
        audio.write_label(p, payload_json)
        assert b"INAM" in p.read_bytes()
        assert audio.read_label(p).payload_text == payload_json

    def test_read_unsupported_audio(self, tmp_path: Path) -> None:
        p = tmp_path / "x.flac"
        p.write_bytes(b"fLaC")
        assert audio.read_label(p).found is False

    def test_write_rejects_non_wav(self, tmp_path: Path, payload_json: str) -> None:
        p = tmp_path / "fake.wav"
        p.write_bytes(b"not a wav file at all")
        with pytest.raises(WriterError):
            audio.write_label(p, payload_json)

    def test_m4a_delegates_to_mp4(self, tmp_path: Path) -> None:
        """M4A 与 MP4 同机制，必须能共用写入路径。"""
        p = tmp_path / "a.m4a"
        p.write_bytes(F.make_mp4(tmp_path / "tmp.mp4").read_bytes())
        got = audio.read_label(p)
        assert isinstance(got, ReadResult)


# ---------------------------------------------------------------- video edges


class TestVideoEdgeCases:
    def test_read_reports_no_label(self, tmp_path: Path) -> None:
        p = F.make_mp4(tmp_path / "v.mp4")
        got = video.read_label(p)
        assert got.found is False
        assert "未找到" in got.note

    def test_read_corrupt_returns_note(self, tmp_path: Path) -> None:
        p = tmp_path / "bad.mp4"
        p.write_bytes(b"\x00\x00\x00\x08ftyp" + b"\x00" * 4)
        assert video.read_label(p).found is False

    def test_existing_udta_is_preserved(self, tmp_path: Path, payload_json: str) -> None:
        """已有 udta 里放了别的 box，写入时不能把它丢掉。"""
        p = F.make_mp4(tmp_path / "v.mp4", faststart=True)
        data = p.read_bytes()
        # 在 moov 内插入一个只含 cprt 的 udta
        cprt = video._box(b"cprt", b"\x00\x00\x00\x00" + b"marker-text")
        udta = video._box(b"udta", cprt)
        moov = next(b for b in video._iter_boxes(data, 0, len(data)) if b[0] == b"moov")
        insert_at = moov[2]
        patched = bytearray(data[:insert_at] + udta + data[insert_at:])
        struct.pack_into(">I", patched, moov[1], moov[2] - moov[1] + len(udta))
        # moov 在 mdat 之前，插入会让 mdat 后移
        mstart, _mend = video._mdat_span(bytes(patched))
        if mstart:
            video._shift_offsets(patched, (b"moov", moov[1], moov[2] + len(udta), moov[3]), len(udta))
        p.write_bytes(bytes(patched))

        video.write_label(p, payload_json)
        out = p.read_bytes()
        assert b"marker-text" in out
        assert video.read_label(p).payload_text == payload_json

    def test_top_level_payload_readable(self, tmp_path: Path, payload_json: str) -> None:
        """顶层 aigc box 必须能被独立读到（无结构解析器的工具也能 grep）。"""
        p = F.make_mp4(tmp_path / "v.mp4")
        video.write_label(p, payload_json)
        assert video._read_top_payload(p.read_bytes()) == payload_json

    def test_no_mdat_still_writes(self, tmp_path: Path, payload_json: str) -> None:
        """有些分片 mp4 没有 mdat，写入不应崩溃（只是无法校验偏移）。"""
        p = tmp_path / "nomdat.mp4"
        ftyp = video._box(b"ftyp", b"isom" + b"\x00" * 8)
        moov = video._box(b"moov", video._box(b"mvhd", b"\x00" * 100))
        p.write_bytes(ftyp + moov)
        video.write_label(p, payload_json)
        assert video.read_label(p).found

    def test_co64_offsets_shifted(self, tmp_path: Path, payload_json: str) -> None:
        p = F.make_mp4(tmp_path / "v.mp4", faststart=True)
        data = p.read_bytes()
        assert b"stco" in data
        video.write_label(p, payload_json)
        video._check_offsets(p.read_bytes())


# ---------------------------------------------------------------- text edges


class TestTextEdgeCases:
    def test_markdown_without_front_matter(self, tmp_path: Path, payload_json: str) -> None:
        p = tmp_path / "plain.md"
        p.write_text("# 标题\n\n正文\n", encoding="utf-8")
        text.write_label(p, payload_json)
        content = p.read_text(encoding="utf-8")
        assert content.startswith("---")
        assert text.read_label(p).payload_text == payload_json

    def test_markdown_unclosed_front_matter_raises(self, tmp_path: Path, payload_json: str) -> None:
        p = tmp_path / "broken.md"
        p.write_text("---\ntitle: x\n\n正文没有闭合\n", encoding="utf-8")
        with pytest.raises(WriterError):
            text.write_label(p, payload_json)

    def test_html_without_head(self, tmp_path: Path, payload_json: str) -> None:
        p = tmp_path / "bare.html"
        p.write_text("<p>hi</p>", encoding="utf-8")
        text.write_label(p, payload_json)
        assert text.read_label(p).payload_text == payload_json

    def test_txt_block_replaced_not_duplicated(self, tmp_path: Path, payload_json: str) -> None:
        p = F.make_txt(tmp_path / "k.txt")
        text.write_label(p, payload_json)
        text.write_label(p, payload_json)
        content = p.read_text(encoding="utf-8")
        assert content.count("AIGCLABEL:AIGC:BEGIN") == 1

    def test_sidecar_fallback_when_body_cleared(self, tmp_path: Path, payload_json: str) -> None:
        """正文被上游工具清空时，sidecar 必须仍能兜底读到标识。"""
        p = F.make_txt(tmp_path / "k.txt")
        text.write_label(p, payload_json)
        p.write_text("正文被重写，标识块没了\n", encoding="utf-8")
        got = text.read_label(p)
        assert got.found
        assert got.container == "sidecar:.aigclabel.json"

    def test_unreadable_sidecar_reported(self, tmp_path: Path, payload_json: str) -> None:
        p = F.make_txt(tmp_path / "k.txt")
        sidecar = text.sidecar_path(p)
        sidecar.write_text("{not json", encoding="utf-8")
        got = text.read_label(p)
        assert got.found is False
        assert "无法解析" in got.note

    def test_unsupported_text_container(self, tmp_path: Path, payload_json: str) -> None:
        p = tmp_path / "x.rst"
        p.write_text("hello", encoding="utf-8")
        with pytest.raises(WriterError):
            text.write_label(p, payload_json)

    def test_non_utf8_text_is_tolerated(self, tmp_path: Path, payload_json: str) -> None:
        p = tmp_path / "gbk.txt"
        p.write_bytes("中文标题".encode("gbk"))
        text.write_label(p, payload_json)
        assert text.read_label(p).payload_text == payload_json
