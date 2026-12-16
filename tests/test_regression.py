"""缺陷回归测试（v0.2.0 代码审查阶段）。

这些用例各自对应一个实锤过的缺陷，目的是防止修复被改回去：

- JPEG marker 前的 0xFF 填充字节导致段解析错位
- MP3 在 ID3v2.3 里写了非法的 UTF-8 编码字节（0x03）
- UTF-16 终止符被字节级切分截断 / BOM 残留破坏逐字节一致性
- HTML meta 属性顺序不兼容导致重复插入
- WebP 简单格式缺 VP8X、以及画布尺寸未减 1
"""

from __future__ import annotations

import struct
from pathlib import Path

import pytest
from PIL import Image

import tests.fixtures as F
from aigclabel.payload import build_payload, dumps
from aigclabel.writers import audio, image, text


@pytest.fixture()
def payload_json() -> str:
    return dumps(build_payload(content_producer="Neova", produce_id="REGRES123456"))


class TestJpegFillBytes:
    def test_marker_fill_bytes_are_skipped(self, tmp_path: Path, payload_json: str) -> None:
        """标准允许 marker 前有任意个 0xFF 填充；不跳过会把填充当成 marker。"""
        p = F.make_jpeg(tmp_path / "a.jpg")
        data = p.read_bytes()
        sos = data.find(b"\xff\xda")
        # 必须紧贴 marker：插进上一段载荷里会破坏该段，也测不到填充字节
        p.write_bytes(data[:sos] + b"\xff\xff" + data[sos:])

        segments = image._jpeg_segments(p.read_bytes())
        markers = [m for m, _s, _e in segments]
        # 段解析必须仍能走到 SOS，而不是被 0xFF 填充带偏
        assert 0xDA in markers, f"填充字节导致解析错位：markers={[hex(m) for m in markers]}"

    def test_write_read_roundtrip_with_fill_bytes(self, tmp_path: Path, payload_json: str) -> None:
        p = F.make_jpeg(tmp_path / "a.jpg")
        data = p.read_bytes()
        sos = data.find(b"\xff\xda")
        p.write_bytes(data[:sos] + b"\xff\xff" + data[sos:])

        image.write_label(p, payload_json)
        got = image.read_label(p)
        assert got.found
        assert got.payload_text == payload_json

    def test_xmp_after_fill_bytes_is_not_dropped(self, tmp_path: Path, payload_json: str) -> None:
        """若已有 XMP 紧跟填充字节，解析错位会把它整个吞掉 → 违反「仅一份」。"""
        p = F.make_jpeg(tmp_path / "a.jpg")
        image.write_label(p, payload_json)
        data = p.read_bytes()
        sos = data.find(b"\xff\xda")
        p.write_bytes(data[:sos] + b"\xff\xff" + data[sos:])
        assert image.read_label(p).found


class TestMp3Id3v23Conformance:
    def test_v23_uses_utf16_not_utf8(self, tmp_path: Path, payload_json: str) -> None:
        """ID3v2.3 只允许编码 0/1/2；写 0x03 是非规范帧，id3lib 会拒绝。"""
        p = F.make_mp3(tmp_path / "e.mp3")
        assert p.read_bytes()[3] == 3  # 夹具是 v2.3
        audio.write_label(p, payload_json)

        out = p.read_bytes()
        assert out[3] == 3, "必须保持原文件的 v2.3 版本，不得擅自升级"
        i = out.find(b"TXXX")
        assert i > 0
        enc = out[i + 10]
        assert enc == 1, f"v2.3 必须用 UTF-16(0x01)，实际 {enc}"

    def test_v24_keeps_utf8(self, tmp_path: Path, payload_json: str) -> None:
        """v2.4 允许 UTF-8，且无标签的裸 MP3 应写 v2.4。"""
        p = tmp_path / "raw.mp3"
        p.write_bytes(b"\xff\xfb\x90\x64" + b"\x00" * 200)
        audio.write_label(p, payload_json)
        out = p.read_bytes()
        assert out[3] == 4
        i = out.find(b"TXXX")
        assert out[i + 10] == 3

    def test_v23_roundtrip_exact(self, tmp_path: Path, payload_json: str) -> None:
        """v2.3 写入必须逐字节回读一致（含中文与特殊字符）。"""
        for payload in (
            dumps(build_payload(content_producer="Neova", produce_id="V23RT1234567")),
            dumps(build_payload(content_producer="内容工作室", produce_id="V23RT1234567")),
        ):
            p = F.make_mp3(tmp_path / "e.mp3")
            audio.write_label(p, payload)
            got = audio.read_label(p)
            assert got.found
            assert got.payload_text == payload, "v2.3 回读与写入值不一致"

    def test_utf16_terminator_not_truncated(self, tmp_path: Path) -> None:
        """UTF-16LE 的 "AIGC" 以 43 00 结尾，加终止符后有 3 个连续 00；
        按字节 b"\\x00\\x00" 切会把描述符截成奇数长度、解码乱码。"""
        desc = "AIGC".encode("utf-16-le")
        body = bytes([1]) + b"\xff\xfe" + desc + b"\x00\x00" + b"\xff\xfe" + "x".encode("utf-16-le")
        parts = audio._split_txxx_body(body)
        assert parts is not None
        assert parts[0] == "AIGC", f"描述符被截断/乱码：{parts[0]!r}"
        assert parts[1] == "x"

    def test_bom_stripped_from_value(self, tmp_path: Path, payload_json: str) -> None:
        """ID3 允许每个字符串自带 BOM；不剥离会让回读多一个 U+FEFF 字符。"""
        p = F.make_mp3(tmp_path / "e.mp3")
        audio.write_label(p, payload_json)
        got = audio.read_label(p)
        assert got.payload_text == payload_json
        assert not got.payload_text.startswith("\ufeff")

    def test_reads_utf16_written_by_other_tools(self, tmp_path: Path, payload_json: str) -> None:
        """其它工具（mutagen）写的 UTF-16 TXXX 也必须能读。"""
        p = F.make_mp3(tmp_path / "e.mp3")
        desc = "AIGC".encode("utf-16-le")
        value = b"\xff\xfe" + payload_json.encode("utf-16-le")
        body = bytes([1]) + b"\xff\xfe" + desc + b"\x00\x00" + value
        frame = b"TXXX" + struct.pack(">I", len(body)) + b"\x00\x00" + body
        data = p.read_bytes()
        # 必须插在既有帧之后、标签末尾之前（ID3 读到 padding/音频数据即停止），
        # 并同步更新头部的标签长度，否则解析器根本读不到这一帧。
        # 夹具布局：header(10) + TIT2 帧(15) → 帧区结束于偏移 25。
        insert_at = 25
        new_size = len(data) + len(frame) - 10  # 头部声明的是**标签体**长度（不含 10 字节头）
        header = bytearray(data[:10])
        header[6:10] = bytes([new_size >> 21 & 0x7F, new_size >> 14 & 0x7F, new_size >> 7 & 0x7F, new_size & 0x7F])
        p.write_bytes(bytes(header) + data[10:insert_at] + frame + data[insert_at:])
        got = audio.read_label(p)
        assert got.found
        assert got.payload_text == payload_json

    def test_keeps_title_frame_after_v23_write(self, tmp_path: Path, payload_json: str) -> None:
        p = F.make_mp3(tmp_path / "e.mp3")
        audio.write_label(p, payload_json)
        assert b"TIT2" in p.read_bytes()


class TestHtmlMetaOrder:
    def test_content_before_name_is_matched(self) -> None:
        """属性顺序不固定；按顺序匹配会重复插入两条 meta。"""
        html = '<meta content="x" name="aigc-label">'
        m = text._find_aigc_meta(html)
        assert m is not None

    def test_existing_meta_replaced_not_duplicated(self, tmp_path: Path, payload_json: str) -> None:
        p = tmp_path / "j.html"
        p.write_text(
            '<!doctype html><html><head>'
            '<meta content="old" name="aigc-label">'
            "</head><body>hi</body></html>",
            encoding="utf-8",
        )
        text.write_label(p, payload_json)
        content = p.read_text(encoding="utf-8")
        assert content.count("aigc-label") == 1
        assert "old" not in content
        assert text.read_label(p).payload_text == payload_json

    def test_self_closing_and_single_quotes(self, tmp_path: Path, payload_json: str) -> None:
        p = tmp_path / "j.html"
        p.write_text(
            "<html><head><meta name='aigc-label' content='old'/></head><body>hi</body></html>",
            encoding="utf-8",
        )
        text.write_label(p, payload_json)
        content = p.read_text(encoding="utf-8")
        assert content.count("aigc-label") == 1
        assert text.read_label(p).payload_text == payload_json


class TestWebpExtendedFormat:
    def test_simple_format_upgraded_to_extended(self, tmp_path: Path, payload_json: str) -> None:
        """XMP 只在扩展格式里合法；严格按规范的读取器在简单格式里不会找 XMP。"""
        p = F.make_webp(tmp_path / "c.webp")
        assert b"VP8X" not in p.read_bytes()
        image.write_label(p, payload_json)
        assert b"VP8X" in p.read_bytes()
        assert image.read_label(p).found

    def test_xmp_flag_is_set(self, tmp_path: Path, payload_json: str) -> None:
        p = F.make_webp(tmp_path / "c.webp")
        image.write_label(p, payload_json)
        data = p.read_bytes()
        idx = data.find(b"VP8X")
        assert data[idx + 8] & image.VP8X_FLAG_XMP, "VP8X 缺少 XMP 标志位，规范读取器会找不到 XMP"

    def test_canvas_is_size_minus_one(self, tmp_path: Path, payload_json: str) -> None:
        """VP8X 存的是画布尺寸减 1；直接存尺寸会让解码器拿到错误画布。"""
        p = F.make_webp(tmp_path / "c.webp", (600, 400))
        image.write_label(p, payload_json)
        data = p.read_bytes()
        idx = data.find(b"VP8X")
        width = int.from_bytes(data[idx + 12 : idx + 15], "little") + 1
        height = int.from_bytes(data[idx + 15 : idx + 18], "little") + 1
        assert (width, height) == (600, 400), f"画布尺寸错误：{(width, height)}"

    def test_pillow_still_opens(self, tmp_path: Path, payload_json: str) -> None:
        """升级为扩展格式后，文件必须仍能被正常解码。"""
        for lossless in (False, True):
            p = F.make_webp(tmp_path / f"{'ll' if lossless else 'lossy'}.webp")
            Image.open(p).save(p, lossless=lossless)
            image.write_label(p, payload_json)
            with Image.open(p) as im:
                im.load()
                assert im.size == (600, 600)

    def test_existing_vp8x_flag_updated(self, tmp_path: Path, payload_json: str) -> None:
        """已是扩展格式的 WebP，只补标志位，不再插第二个 VP8X。"""
        p = F.make_webp(tmp_path / "c.webp")
        image.write_label(p, payload_json)
        before = p.read_bytes().count(b"VP8X")
        image.write_label(p, payload_json)  # 幂等重跑
        after = p.read_bytes().count(b"VP8X")
        assert before == after == 1
        assert image.read_label(p).payload_text == payload_json
