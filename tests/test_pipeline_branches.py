"""图片写入器与流水线的补漏测试。

聚焦之前未覆盖的分支：损坏容器的报错路径、iTXt 压缩变体、
以及 pipeline 中「显式标识渲染失败」「回读不一致」「不支持容器」等降级分支。
这些正是「无静默失败」承诺的实际落点。
"""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

import pytest

import tests.fixtures as F
from aigclabel import pipeline as P
from aigclabel.models import Severity
from aigclabel.payload import build_payload, dumps
from aigclabel.rules.pack import load_pack
from aigclabel.writers import image


@pytest.fixture()
def payload_json() -> str:
    return dumps(build_payload(content_producer="Neova", produce_id="PIPEID123456"))


@pytest.fixture(scope="module")
def gb():
    return load_pack("gb45438-2025")


# ---------------------------------------------------------------- image 分支


class TestImageBranches:
    def test_jpeg_without_soi_rejected(self, tmp_path: Path, payload_json: str) -> None:
        p = tmp_path / "bad.jpg"
        p.write_bytes(b"not a jpeg")
        with pytest.raises(image.WriterError, match="SOI"):
            image.write_label(p, payload_json)

    def test_png_chunk_overflow_rejected(self, tmp_path: Path, payload_json: str) -> None:
        p = tmp_path / "bad.png"
        p.write_bytes(image.PNG_SIG + struct.pack(">I", 9999) + b"tEXt" + b"\x00" * 4)
        with pytest.raises(image.WriterError, match="越界"):
            image.write_label(p, payload_json)

    def test_png_without_iend_rejected(self, tmp_path: Path, payload_json: str) -> None:
        p = tmp_path / "noiend.png"
        p.write_bytes(image.PNG_SIG + struct.pack(">I", 0) + b"IHDR")
        with pytest.raises(image.WriterError):
            image.write_label(p, payload_json)

    def test_webp_bad_header_rejected(self, tmp_path: Path, payload_json: str) -> None:
        p = tmp_path / "bad.webp"
        p.write_bytes(b"RIFF\x00\x00\x00\x00WAVE")
        with pytest.raises(image.WriterError, match="WebP"):
            image.write_label(p, payload_json)

    def test_itxt_compressed_variant(self, tmp_path: Path) -> None:
        """iTXt 的 flag=1 表示文本被压缩，读取侧必须解压。"""
        base = F.make_png(tmp_path / "ic.png", (100, 100))
        data = base.read_bytes()
        payload = dumps(build_payload(content_producer="P", produce_id="ITXTC1234567"))
        compressed = zlib.compress(payload.encode())
        body = b"AIGC" + b"\x00" + b"\x01\x00" + b"\x00" + b"\x00" + compressed
        chunk = struct.pack(">I", len(body)) + b"iTXt" + body + struct.pack(
            ">I", zlib.crc32(b"iTXt" + body) & 0xFFFFFFFF
        )
        idx = data.find(b"IEND") - 4
        base.write_bytes(data[:idx] + chunk + data[idx:])
        assert image.read_label(base).payload_text == payload

    def test_ztxt_corrupt_compression_reported(self, tmp_path: Path) -> None:
        base = F.make_png(tmp_path / "zc.png", (100, 100))
        data = base.read_bytes()
        body = b"AIGC" + b"\x00" + b"\x00" + b"not-zlib-data"
        chunk = struct.pack(">I", len(body)) + b"zTXt" + body + struct.pack(
            ">I", zlib.crc32(b"zTXt" + body) & 0xFFFFFFFF
        )
        idx = data.find(b"IEND") - 4
        base.write_bytes(data[:idx] + chunk + data[idx:])
        got = image.read_label(base)
        assert got.found is False
        assert "解压失败" in got.note

    def test_itxt_corrupt_compression_reported(self, tmp_path: Path) -> None:
        base = F.make_png(tmp_path / "ic2.png", (100, 100))
        data = base.read_bytes()
        body = b"AIGC" + b"\x00" + b"\x01\x00" + b"\x00" + b"\x00" + b"broken"
        chunk = struct.pack(">I", len(body)) + b"iTXt" + body + struct.pack(
            ">I", zlib.crc32(b"iTXt" + body) & 0xFFFFFFFF
        )
        idx = data.find(b"IEND") - 4
        base.write_bytes(data[:idx] + chunk + data[idx:])
        assert image.read_label(base).found is False

    def test_non_utf8_text_chunk_skipped(self, tmp_path: Path) -> None:
        base = F.make_png(tmp_path / "nu.png", (100, 100))
        data = base.read_bytes()
        body = b"AIGC" + b"\x00" + b"\xff\xfe\xfd"
        chunk = struct.pack(">I", len(body)) + b"tEXt" + body + struct.pack(
            ">I", zlib.crc32(b"tEXt" + body) & 0xFFFFFFFF
        )
        idx = data.find(b"IEND") - 4
        base.write_bytes(data[:idx] + chunk + data[idx:])
        assert image.read_label(base).found is False

    def test_other_text_keyword_ignored(self, tmp_path: Path) -> None:
        """别的工具写的 tEXt 不能被我方读取器误认成标识。"""
        base = F.make_png(tmp_path / "other.png", (100, 100))
        data = base.read_bytes()
        body = b"Comment\x00harmless"
        chunk = struct.pack(">I", len(body)) + b"tEXt" + body + struct.pack(
            ">I", zlib.crc32(b"tEXt" + body) & 0xFFFFFFFF
        )
        idx = data.find(b"IEND") - 4
        base.write_bytes(data[:idx] + chunk + data[idx:])
        assert image.read_label(base).found is False

    def test_image_size_helper(self, tmp_path: Path) -> None:
        p = F.make_png(tmp_path / "b.png", (321, 456))
        assert image.image_size(p) == (321, 456)


# ---------------------------------------------------------------- pipeline 分支


class TestPipelineBranches:
    def test_unsupported_container_is_unverifiable(self, tmp_path: Path, gb) -> None:
        p = tmp_path / "x.bin"
        p.write_bytes(b"not media")
        from aigclabel.assets import probe_asset

        opts = P.StampOptions(producer_code="NE", produced_at="2026-10-22T00:00:00+08:00", out_dir=tmp_path / "o")
        result = P.stamp_one(probe_asset(p), gb, opts)
        assert result.findings[0].severity is Severity.UNVERIFIABLE
        assert result.output_path is None

    def test_requires_out_or_in_place(self, tmp_path: Path, gb) -> None:
        p = F.make_png(tmp_path / "b.png")
        from aigclabel.assets import probe_asset

        opts = P.StampOptions(producer_code="NE", produced_at="t")
        with pytest.raises(P.PipelineError):
            P.stamp_one(probe_asset(p), gb, opts)

    def test_write_failure_becomes_blocker(self, tmp_path: Path, gb, monkeypatch) -> None:
        """写入抛异常时必须转成可见的 blocker，而不是崩溃或静默跳过。"""
        p = F.make_png(tmp_path / "b.png")
        from aigclabel.assets import probe_asset

        def boom(*_a, **_k):
            raise RuntimeError("模拟写盘失败")

        monkeypatch.setattr(P, "write_label", boom)
        opts = P.StampOptions(producer_code="NE", produced_at="t", out_dir=tmp_path / "o")
        result = P.stamp_one(probe_asset(p), gb, opts)
        assert any(f.severity is Severity.BLOCKER and "写入失败" in f.message for f in result.findings)

    def test_readback_mismatch_is_blocker(self, tmp_path: Path, gb, monkeypatch) -> None:
        from aigclabel.assets import probe_asset
        from aigclabel.writers.base import ReadResult

        monkeypatch.setattr(P, "read_label", lambda *_a, **_k: ReadResult(True, '{"AIGC":{"Label":"9"}}', "x"))
        p = F.make_png(tmp_path / "b.png")
        opts = P.StampOptions(producer_code="NE", produced_at="t", out_dir=tmp_path / "o")
        result = P.stamp_one(probe_asset(p), gb, opts)
        assert any("不一致" in f.message for f in result.findings)

    def test_readback_not_found_is_blocker(self, tmp_path: Path, gb, monkeypatch) -> None:
        from aigclabel.assets import probe_asset
        from aigclabel.writers.base import ReadResult

        monkeypatch.setattr(P, "read_label", lambda *_a, **_k: ReadResult(False, "", "", "读不到"))
        p = F.make_png(tmp_path / "b.png")
        opts = P.StampOptions(producer_code="NE", produced_at="t", out_dir=tmp_path / "o")
        result = P.stamp_one(probe_asset(p), gb, opts)
        assert any("回读失败" in f.message for f in result.findings)

    def test_render_failure_is_unverifiable(self, tmp_path: Path, gb, monkeypatch) -> None:
        monkeypatch.setattr(P, "render_for_kind", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("渲染炸了")))
        p = F.make_png(tmp_path / "b.png")
        opts = P.StampOptions(
            producer_code="NE", produced_at="t", out_dir=tmp_path / "o", explicit=("badge",)
        )
        result = P.stamp_one(probe_asset_safe(p), gb, opts)
        assert any(f.severity is Severity.UNVERIFIABLE and "渲染失败" in f.message for f in result.findings)

    def test_video_explicit_note(self, tmp_path: Path, gb) -> None:
        p = F.make_mp4(tmp_path / "v.mp4")
        opts = P.StampOptions(
            producer_code="NE", produced_at="t", out_dir=tmp_path / "o", explicit=("badge",)
        )
        result = P.stamp_one(probe_asset_safe(p), gb, opts)
        assert any(f.severity is Severity.UNVERIFIABLE and "ffmpeg" in f.message for f in result.findings)

    def test_audio_mp3_explicit_note(self, tmp_path: Path, gb) -> None:
        """MP3 无法直接嵌入节奏提示（需重编码），必须显式产出 unverifiable。"""
        p = F.make_mp3(tmp_path / "a.mp3")
        opts = P.StampOptions(
            producer_code="NE", produced_at="t", out_dir=tmp_path / "o", explicit=("badge",)
        )
        result = P.stamp_one(probe_asset_safe(p), gb, opts)
        assert any(
            f.severity is Severity.UNVERIFIABLE and "仅支持 WAV" in f.message for f in result.findings
        )

    def test_audio_wav_explicit_is_rendered(self, tmp_path: Path, gb) -> None:
        """WAV 现已支持节奏标识（GB 45438-2025 §5.3 b），应实测渲染而不是 unverifiable。"""
        p = F.make_wav(tmp_path / "f.wav")
        opts = P.StampOptions(
            producer_code="NE", produced_at="t", out_dir=tmp_path / "o", explicit=("badge",)
        )
        result = P.stamp_one(probe_asset_safe(p), gb, opts)
        assert result.explicit.kind == "audio_cue"
        assert result.explicit.rendered
        assert result.explicit.duration_s and result.explicit.duration_s > 0
        assert not [f for f in result.findings if f.severity is Severity.BLOCKER]

    def test_text_explicit_is_inserted_and_verified(self, tmp_path: Path, gb) -> None:
        """文本现已支持显式标识（GB 45438-2025 §5.1），写入后必须回读核验。"""
        p = F.make_markdown(tmp_path / "i.md")
        opts = P.StampOptions(
            producer_code="NE", produced_at="t", out_dir=tmp_path / "o", explicit=("badge",)
        )
        result = P.stamp_one(probe_asset_safe(p), gb, opts)
        assert result.explicit.kind == "text_note"
        assert result.explicit.rendered
        assert result.explicit.position == "start"
        assert not [f for f in result.findings if f.severity is Severity.BLOCKER]

    def test_single_char_producer_is_blocker(self, tmp_path: Path, gb) -> None:
        """主体码只给 1 个字符时，规则必须拦下（pattern 要求 2-40 位）。"""
        p = F.make_png(tmp_path / "b.png")
        opts = P.StampOptions(producer_code="P", produced_at="t", out_dir=tmp_path / "o")
        result = P.stamp_one(probe_asset_safe(p), gb, opts)
        assert any(
            f.severity is Severity.BLOCKER and f.field == "ContentProducer" for f in result.findings
        )

    def test_text_explicit_is_ignored_quietly(self, tmp_path: Path, gb) -> None:
        """文本没有像素可叠，不应因此报错。"""
        p = F.make_markdown(tmp_path / "i.md")
        opts = P.StampOptions(
            producer_code="NE", produced_at="t", out_dir=tmp_path / "o", explicit=("badge",)
        )
        result = P.stamp_one(probe_asset_safe(p), gb, opts)
        assert not [f for f in result.findings if f.severity is Severity.BLOCKER]

    def test_no_explicit_gives_info(self, tmp_path: Path, gb) -> None:
        p = F.make_png(tmp_path / "b.png")
        opts = P.StampOptions(producer_code="NE", produced_at="t", out_dir=tmp_path / "o")
        result = P.stamp_one(probe_asset_safe(p), gb, opts)
        assert any(f.severity is Severity.INFO and "未启用显式标识" in f.message for f in result.findings)

    def test_in_place_modifies_source(self, tmp_path: Path, gb) -> None:
        p = F.make_png(tmp_path / "b.png")
        before = p.read_bytes()
        opts = P.StampOptions(producer_code="NE", produced_at="t", in_place=True)
        P.stamp_one(probe_asset_safe(p), gb, opts)
        assert p.read_bytes() != before

    def test_sidecar_copied_to_output(self, tmp_path: Path, gb) -> None:
        """源目录有 sidecar 时，输出目录也要带上，否则 check 会误判。"""
        from aigclabel.writers import text as T

        src = F.make_txt(tmp_path / "k.txt")
        T.sidecar_path(src).write_text('{"aigc":"x"}', encoding="utf-8")
        opts = P.StampOptions(producer_code="NE", produced_at="t", out_dir=tmp_path / "o")
        result = P.stamp_one(probe_asset_safe(src), gb, opts)
        assert result.output_path is not None
        assert T.sidecar_path(result.output_path).exists()

    def test_check_unverifiable_explicit_hint(self, tmp_path: Path, gb) -> None:
        p = F.make_png(tmp_path / "b.png")
        opts = P.StampOptions(producer_code="NE", produced_at="t", out_dir=tmp_path / "o")
        P.stamp_one(probe_asset_safe(p), gb, opts)
        result = P.check_one(tmp_path / "o" / "b.png", gb)
        assert any(f.severity is Severity.UNVERIFIABLE for f in result.findings)

    def test_check_invalid_payload_json(self, tmp_path: Path, gb) -> None:
        """标识存在但不是合法 JSON：必须判 blocker 并给修复建议。"""
        p = F.make_png(tmp_path / "bad.png")
        image.write_label(p, dumps(build_payload(content_producer="P", produce_id="X12345678")))
        data = p.read_bytes()
        # 篡改载荷：替换成非 JSON 文本
        corrupted = data.replace(b'{"AIGC"', b'{"XXGC"')
        p.write_bytes(corrupted)
        result = P.check_one(p, gb)
        assert any(f.severity is Severity.BLOCKER for f in result.findings)

    def test_check_unsupported(self, tmp_path: Path, gb) -> None:
        p = tmp_path / "x.bin"
        p.write_bytes(b"junk")
        result = P.check_one(p, gb)
        assert result.findings[0].severity is Severity.UNVERIFIABLE

    def test_probe_compare_requires_valid_expectation(self, tmp_path: Path) -> None:
        p = F.make_png(tmp_path / "b.png")
        with pytest.raises(P.PipelineError, match="合法"):
            P.probe_compare(p, "garbage", platform="wechat")

    def test_probe_compare_reports_all_stripped(self, tmp_path: Path, payload_json: str) -> None:
        p = F.make_png(tmp_path / "clean.png")
        rows, actual = P.probe_compare(p, payload_json, platform="wechat", tested_at="2026-10-26")
        assert actual == {}
        assert rows
        assert all(not r.survived for r in rows)
        assert all("未读取到任何标识" in r.note for r in rows)


def probe_asset_safe(path: Path):
    from aigclabel.assets import probe_asset

    return probe_asset(path)
