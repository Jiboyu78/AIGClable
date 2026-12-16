"""音频节奏标识（GB §5.3）与文本显式标识（GB §5.1）的专项测试。

这两个模块是 v0.2.0 的核心新增能力，必须覆盖：
- 编码回读一致性（写的是什么，读的就得是什么）
- 节奏参数与国标条款的对应关系
- 幂等性与回滚
- 不支持容器显式降级（不得假装完成）
"""

from __future__ import annotations

import struct
import wave
from pathlib import Path

import pytest

import tests.fixtures as F
from aigclabel.explicit import audio_cue, text_note
from aigclabel.writers.base import WriterError


@pytest.fixture()
def wav_file(tmp_path: Path) -> Path:
    return F.make_wav(tmp_path / "f.wav")


class TestCueSequence:
    def test_sequence_is_short_long_short_short(self) -> None:
        """GB §5.3 b：节奏应为「短长 短短」（AI 摩斯码）。"""
        seq = audio_cue.cue_sequence()
        tones = [t for t, _d in seq if t != "间隔"]
        assert tones == ["短", "长", "短", "短"]

    def test_dot_dash_gap_relationship(self) -> None:
        """长 = 3 × 短；字符间隔 = 3 × 短；内部间隔 = 1 × 短（摩斯码比例）。"""
        assert audio_cue.DASH_SECONDS == pytest.approx(audio_cue.DOT_SECONDS * 3)
        assert audio_cue.CHAR_GAP == pytest.approx(audio_cue.DOT_SECONDS * 3)
        assert audio_cue.INTRA_GAP == pytest.approx(audio_cue.DOT_SECONDS * 1)

    def test_duration_is_positive(self) -> None:
        assert audio_cue.cue_duration() > 1.0

    def test_cue_note_mentions_pattern(self) -> None:
        assert "短长" in audio_cue.CUE_NOTE and "短短" in audio_cue.CUE_NOTE


class TestWaveEmbedding:
    def test_embed_and_read_back(self, wav_file: Path) -> None:
        audio_cue.embed_cue(wav_file)
        found, _dur = audio_cue.read_cue_info(wav_file)
        assert found

    def test_embed_is_deterministic(self, wav_file: Path) -> None:
        """节奏由参数决定，两次嵌入应得到完全相同的头部采样。"""
        audio_cue.embed_cue(wav_file)
        with wave.Wave_read(str(wav_file)) as w:
            first = w.readframes(4096)
        audio_cue.embed_cue(wav_file)  # 重复嵌入
        with wave.Wave_read(str(wav_file)) as w:
            second = w.readframes(4096)
        # 重复嵌入会再次前置提示，但前 4096 帧仍应是提示音的起始部分
        assert first[:400] == second[:400]

    def test_wav_metadata_preserved(self, tmp_path: Path) -> None:
        """嵌入后置的 INAM 等 INFO 字段必须保留。"""
        src = F.make_wav(tmp_path / "f.wav")
        data = src.read_bytes()
        sub = b"INAM" + struct.pack("<I", 4) + b"test"
        list_body = b"INFO" + sub
        chunk = b"LIST" + struct.pack("<I", len(list_body)) + list_body
        idx = data.find(b"data")
        src.write_bytes(data[:idx] + chunk + data[idx:])

        audio_cue.embed_cue(src)
        assert b"INAM" in src.read_bytes()
        assert "test" in src.read_bytes().decode("latin-1", "ignore")

    def test_duration_matches_sequence(self, wav_file: Path) -> None:
        cue_dur, _rate = audio_cue.embed_cue(wav_file)
        assert cue_dur == pytest.approx(audio_cue.cue_duration(), rel=0.01)

    def test_rejects_compressed_wav(self, tmp_path: Path) -> None:
        """非 PCM 的 WAV 必须明确拒绝，不得假装完成。"""
        p = tmp_path / "mu.wav"
        p.write_bytes(b"RIFF" + struct.pack("<I", 8) + b"WAVE" + b"\x00" * 4)
        # 伪造一个压缩头
        header = b"WAVEfmt " + struct.pack("<I", 16) + struct.pack("<HHIIHH", 7, 1, 8000, 8000, 1, 8)
        body = header + b"data" + struct.pack("<I", 100) + b"\x00" * 100
        p.write_bytes(b"RIFF" + struct.pack("<I", len(body)) + body)
        with pytest.raises(WriterError, match="合法 WAV"):
            audio_cue.embed_cue(p)

    def test_rejects_non_wav_container(self, tmp_path: Path) -> None:
        """非 WAV 内容必须明确拒绝，不得假装完成。"""
        p = tmp_path / "fake.wav"
        p.write_bytes(b"not a wave file at all")
        with pytest.raises(WriterError, match="合法 WAV"):
            audio_cue.embed_cue(p)


class TestTextNote:
    @pytest.mark.parametrize(
        ("maker", "name", "prefix"),
        [
            (F.make_markdown, "i.md", "**本内容由人工智能（AI）生成**"),
            (F.make_html, "j.html", "<p data-aigc-note"),
            (F.make_txt, "k.txt", "【本内容由人工智能（AI）生成】"),
        ],
    )
    def test_insert_and_read_back(self, tmp_path: Path, maker, name: str, prefix: str) -> None:
        p = maker(tmp_path / name)
        mark = text_note.insert_text_note(p)
        assert mark.rendered
        assert mark.position == "start"
        assert text_note.read_text_note(p)
        content = p.read_text(encoding="utf-8")
        assert content.count("data-aigc-note") + content.count("**本内容由人工智能") \
            + content.count("【本内容由人工智能") >= 1

    def test_markdown_keeps_front_matter(self, tmp_path: Path) -> None:
        p = F.make_markdown(tmp_path / "i.md")
        text_note.insert_text_note(p)
        content = p.read_text(encoding="utf-8")
        assert "title: 一次山野徒步" in content
        # 标识在 front-matter 之后
        fm_end = content.index("---\n", 3) + 4
        assert content[fm_end:].lstrip().startswith("**本内容由人工智能")

    def test_html_inserts_after_body_not_in_head(self, tmp_path: Path) -> None:
        p = F.make_html(tmp_path / "j.html")
        text_note.insert_text_note(p)
        content = p.read_text(encoding="utf-8")
        body_pos = content.index("<body>")
        assert "data-aigc-note" in content[body_pos:]

    def test_idempotent_no_duplicate_note(self, tmp_path: Path) -> None:
        path = tmp_path / "k.txt"
        path.write_text("正文内容。\n", encoding="utf-8")
        text_note.insert_text_note(path)
        text_note.insert_text_note(path)
        text_note.insert_text_note(path)
        content = path.read_text(encoding="utf-8")
        assert content.count("本内容由人工智能（AI）生成") == 1

    def test_returns_explicit_mark_for_rule_engine(self, tmp_path: Path) -> None:
        p = F.make_markdown(tmp_path / "i.md")
        mark = text_note.insert_text_note(p)
        assert mark.kind == "text_note"
        assert mark.text == text_note.DEFAULT_TEXT_NOTE
        assert mark.region == "start"

    def test_unsupported_container_rejected(self, tmp_path: Path) -> None:
        p = tmp_path / "x.rst"
        p.write_text("hello", encoding="utf-8")
        with pytest.raises(WriterError, match="不支持"):
            text_note.insert_text_note(p)

    def test_note_content_has_both_elements(self) -> None:
        text = text_note.DEFAULT_TEXT_NOTE
        assert any(t in text for t in ("人工智能", "AI"))
        assert any(t in text for t in ("生成", "合成"))

