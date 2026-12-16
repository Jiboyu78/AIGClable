"""核心回归测试：标识载荷、写入器无损性、MP4 完整性。

这些测试对应方案 §8.1 的 A1 / A2 / A7，是「能跑」与「可信」之间的分界。
"""

from __future__ import annotations

import json
import struct
from pathlib import Path

import pytest

import tests.fixtures as F
from aigclabel.payload import (
    PayloadError,
    build_payload,
    derive_produce_id,
    dumps,
    parse,
    try_parse,
)
from aigclabel.writers import audio, image, text, video

# ---------------------------------------------------------------- payload


class TestPayload:
    def test_roundtrip_all_fields(self) -> None:
        payload = build_payload(
            label="1", content_producer="NeomaStudio", produce_id="ABC123DEF456"
        )
        parsed = parse(dumps(payload))
        assert parsed.label == "1"
        assert parsed.content_producer == "NeomaStudio"
        assert parsed.produce_id == "ABC123DEF456"

    def test_appendix_e_key_order(self) -> None:
        """附录 E 规定的 7 个键必须齐全且顺序稳定。"""
        payload = build_payload(content_producer="P", produce_id="ID12345678")
        inner = payload["AIGC"]
        assert list(inner.keys()) == [
            "Label",
            "ContentProducer",
            "ProduceID",
            "ReservedCode1",
            "ContentPropagator",
            "PropagateID",
            "ReservedCode2",
        ]

    def test_propagator_defaults_to_producer(self) -> None:
        """附录 E 注 1：首次写入时传播方要素应与生成方一致。"""
        parsed = parse(dumps(build_payload(content_producer="Me", produce_id="ID12345678")))
        assert parsed.content_propagator == "Me"
        assert parsed.propagate_id == parsed.produce_id

    def test_reserved_code1_derived(self) -> None:
        parsed = parse(dumps(build_payload(content_producer="Me", produce_id="ID12345678")))
        assert len(parsed.reserved_code1) == 64  # sha256 十六进制

    @pytest.mark.parametrize("label", ["0", "4", "", "x"])
    def test_invalid_label_rejected(self, label: str) -> None:
        with pytest.raises(PayloadError):
            build_payload(label=label, content_producer="P", produce_id="ID12345678")

    def test_empty_producer_rejected(self) -> None:
        with pytest.raises(PayloadError):
            build_payload(content_producer="", produce_id="ID12345678")

    def test_parse_rejects_garbage(self) -> None:
        with pytest.raises(PayloadError):
            parse("not a payload at all")
        assert try_parse("garbage") is None

    def test_parse_accepts_base64_and_prefix(self) -> None:
        raw = dumps(build_payload(content_producer="P", produce_id="ID12345678"))
        import base64

        assert parse(base64.b64encode(raw.encode()).decode()).produce_id == "ID12345678"
        assert parse("AIGC=" + raw).produce_id == "ID12345678"

    def test_produce_id_deterministic(self) -> None:
        """同输入必得同输出（方案 §4.4）。"""
        a = derive_produce_id("sha", "producer", "2026-10-22T00:00:00+08:00")
        b = derive_produce_id("sha", "producer", "2026-10-22T00:00:00+08:00")
        assert a == b
        assert len(a) == 26

    def test_produce_id_sensitive_to_input(self) -> None:
        a = derive_produce_id("sha1", "producer", "2026-10-22T00:00:00+08:00")
        b = derive_produce_id("sha2", "producer", "2026-10-22T00:00:00+08:00")
        assert a != b


# ---------------------------------------------------------------- image


@pytest.fixture()
def payload_json() -> str:
    return dumps(build_payload(content_producer="NeomaStudio", produce_id="TESTID123456"))


class TestImageWriter:
    @pytest.mark.parametrize(
        ("maker", "name"),
        [(F.make_jpeg, "a.jpg"), (F.make_png, "b.png"), (F.make_webp, "c.webp")],
    )
    def test_write_read_roundtrip(self, tmp_path: Path, payload_json: str, maker, name: str) -> None:
        path = maker(tmp_path / name)
        assert not image.read_label(path).found
        image.write_label(path, payload_json)
        got = image.read_label(path)
        assert got.found
        assert got.payload_text == payload_json

    def test_idempotent_single_label(self, tmp_path: Path, payload_json: str) -> None:
        """重复 stamp 只能保留一份标识（国标 6.1 c）。"""
        path = F.make_png(tmp_path / "b.png")
        image.write_label(path, payload_json)
        size_once = path.stat().st_size
        image.write_label(path, payload_json)
        size_twice = path.stat().st_size
        assert size_once == size_twice
        assert path.read_bytes().count(b'{"AIGC"') == 1

    def test_preserves_existing_png_text(self, tmp_path: Path, payload_json: str) -> None:
        """A2：除标识字段外，原有元数据必须保留。"""
        path = F.make_png_with_text_chunks(tmp_path / "d.png")
        assert b"keep-me-please" in path.read_bytes()
        image.write_label(path, payload_json)
        assert b"keep-me-please" in path.read_bytes()

    def test_jpeg_replaces_only_xmp_app1(self, tmp_path: Path, payload_json: str) -> None:
        path = F.make_jpeg(tmp_path / "a.jpg")
        before = path.read_bytes()
        image.write_label(path, payload_json)
        after = path.read_bytes()
        assert after.startswith(b"\xff\xd8")
        # 熵编码数据（SOS 之后）必须逐字节不变
        sos = before.find(b"\xff\xda")
        assert sos > 0
        assert before[sos:] == after[after.find(b"\xff\xda") :]

    def test_invalid_payload_rejected_before_write(self, tmp_path: Path) -> None:
        """写入前强校验：非法载荷直接拒绝，原文件必须字节不变。"""
        from aigclabel.payload import PayloadError

        path = F.make_png(tmp_path / "b.png")
        before = path.read_bytes()
        with pytest.raises(PayloadError):
            image.write_label(path, "x" * 10)
        assert path.read_bytes() == before


# ---------------------------------------------------------------- audio


class TestAudioWriter:
    def test_mp3_roundtrip(self, tmp_path: Path, payload_json: str) -> None:
        path = F.make_mp3(tmp_path / "e.mp3")
        audio.write_label(path, payload_json)
        got = audio.read_label(path)
        assert got.found
        assert got.payload_text == payload_json

    def test_mp3_preserves_existing_title_frame(self, tmp_path: Path, payload_json: str) -> None:
        """原有 TIT2 帧必须保留，不能被我们的写入冲掉。"""
        path = F.make_mp3(tmp_path / "e.mp3")
        assert b"TIT2" in path.read_bytes()
        audio.write_label(path, payload_json)
        assert b"TIT2" in path.read_bytes()

    def test_wav_roundtrip(self, tmp_path: Path, payload_json: str) -> None:
        path = F.make_wav(tmp_path / "f.wav")
        audio.write_label(path, payload_json)
        got = audio.read_label(path)
        assert got.found
        assert got.payload_text == payload_json

    def test_wav_preserves_data_chunk(self, tmp_path: Path, payload_json: str) -> None:
        path = F.make_wav(tmp_path / "f.wav")
        before = path.read_bytes()
        audio.write_label(path, payload_json)
        after = path.read_bytes()
        assert before[before.find(b"data") :] in after


# ---------------------------------------------------------------- video


class TestVideoWriter:
    def test_moov_at_end_roundtrip(self, tmp_path: Path, payload_json: str) -> None:
        """最危险的情况：moov 在 mdat 之后。"""
        path = F.make_mp4(tmp_path / "h.mp4", faststart=False)
        video.write_label(path, payload_json)
        got = video.read_label(path)
        assert got.found
        assert got.payload_text == payload_json

    def test_faststart_roundtrip(self, tmp_path: Path, payload_json: str) -> None:
        """faststart：moov 在前，改 moov 会移动 mdat，必须修正 stco。"""
        path = F.make_mp4(tmp_path / "g.mp4", faststart=True)
        video.write_label(path, payload_json)
        got = video.read_label(path)
        assert got.found
        assert got.payload_text == payload_json

    @pytest.mark.parametrize("faststart", [True, False])
    def test_mdat_unchanged(self, tmp_path: Path, payload_json: str, faststart: bool) -> None:
        """媒体数据绝不能被改动（方案 R3 最高危风险）。"""
        path = F.make_mp4(tmp_path / "v.mp4", faststart=faststart)
        before_start, before_end = video._mdat_span(path.read_bytes())
        before_payload = path.read_bytes()[before_start:before_end]

        video.write_label(path, payload_json)

        after = path.read_bytes()
        after_start, after_end = video._mdat_span(after)
        assert after[after_start:after_end] == before_payload

    @pytest.mark.parametrize("faststart", [True, False])
    def test_chunk_offsets_point_inside_mdat(
        self, tmp_path: Path, payload_json: str, faststart: bool
    ) -> None:
        """stco 必须全部落在 mdat 内，否则视频能解析但画面全黑。"""
        path = F.make_mp4(tmp_path / "v.mp4", faststart=faststart)
        video.write_label(path, payload_json)
        video._check_offsets(path.read_bytes())  # 内部断言，失败即抛异常

    def test_rejects_file_without_moov(self, tmp_path: Path, payload_json: str) -> None:
        path = tmp_path / "broken.mp4"
        path.write_bytes(struct.pack(">I", 8) + b"ftyp" + b"\x00" * 8)
        with pytest.raises(video.WriterError):
            video.write_label(path, payload_json)


# ---------------------------------------------------------------- text


class TestTextWriter:
    def test_markdown_front_matter(self, tmp_path: Path, payload_json: str) -> None:
        path = F.make_markdown(tmp_path / "i.md")
        text.write_label(path, payload_json)
        got = text.read_label(path)
        assert got.found
        assert got.payload_text == payload_json
        # 原有 front-matter 字段必须保留
        assert "title: 一次山野徒步" in path.read_text(encoding="utf-8")

    def test_markdown_idempotent(self, tmp_path: Path, payload_json: str) -> None:
        path = F.make_markdown(tmp_path / "i.md")
        text.write_label(path, payload_json)
        text.write_label(path, payload_json)
        content = path.read_text(encoding="utf-8")
        assert content.count("aigc_label:") == 1

    def test_html_meta(self, tmp_path: Path, payload_json: str) -> None:
        path = F.make_html(tmp_path / "j.html")
        text.write_label(path, payload_json)
        got = text.read_label(path)
        assert got.found
        assert got.payload_text == payload_json
        assert "<head>" in path.read_text(encoding="utf-8")

    def test_txt_block(self, tmp_path: Path, payload_json: str) -> None:
        path = F.make_txt(tmp_path / "k.txt")
        text.write_label(path, payload_json)
        got = text.read_label(path)
        assert got.found
        assert got.payload_text == payload_json

    def test_sidecar_written(self, tmp_path: Path, payload_json: str) -> None:
        path = F.make_txt(tmp_path / "k.txt")
        text.write_label(path, payload_json)
        sidecar = text.sidecar_path(path)
        assert sidecar.exists()
        assert json.loads(sidecar.read_text(encoding="utf-8"))["aigc"] == payload_json

    def test_html_escapes_attribute(self, tmp_path: Path, payload_json: str) -> None:
        """JSON 里的引号必须转义，否则 HTML 属性会被截断。"""
        path = F.make_html(tmp_path / "j.html")
        text.write_label(path, payload_json)
        content = path.read_text(encoding="utf-8")
        assert 'content="{"AIGC"' not in content
        assert "&quot;" in content
