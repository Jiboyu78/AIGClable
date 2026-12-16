"""测试素材生成器：全部现场构造，不依赖仓库里的大二进制文件。

MP4 用手工拼 box 的方式构造，包含 moov/mdat/stco，
用于验证「moov 在 mdat 之前」时 chunk offset 修正是否正确。
"""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

from PIL import Image


def _box(btype: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", len(payload) + 8) + btype + payload


def make_image(path: Path, size: tuple[int, int] = (1080, 1440)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", size, (238, 236, 232))
    # 画一块深色「主体」，用于验证角标避让
    for x in range(size[0] // 4, size[0] * 3 // 4):
        for y in range(size[1] // 4, size[1] * 3 // 4):
            img.putpixel((x, y), (60, 62, 70))
    img.save(path)
    return path


def make_png(path: Path, size: tuple[int, int] = (800, 800)) -> Path:
    return make_image(path, size)


def make_jpeg(path: Path, size: tuple[int, int] = (1080, 1350)) -> Path:
    return make_image(path, size)


def make_webp(path: Path, size: tuple[int, int] = (600, 600)) -> Path:
    return make_image(path, size)


def make_png_with_text_chunks(path: Path) -> Path:
    """带 tEXt chunk 的 PNG，用于验证「其余元数据不被破坏」。"""
    base = make_image(path, (400, 400))
    data = base.read_bytes()
    body = b"Comment\x00keep-me-please"
    chunk = struct.pack(">I", len(body)) + b"tEXt" + body + struct.pack(
        ">I", zlib.crc32(b"tEXt" + body) & 0xFFFFFFFF
    )
    idx = data.find(b"IEND") - 4
    base.write_bytes(data[:idx] + chunk + data[idx:])
    return path


def make_mp3(path: Path) -> Path:
    """带 ID3v2.3 标签的最小 MP3（几帧静音）。"""
    # 一个 MPEG-1 Layer III 帧头 + 填充
    frame = b"\xff\xfb\x90\x64" + b"\x00" * 413
    frames = frame * 4
    id3_body = b"TIT2" + struct.pack(">I", len(b"\x00Test") ) + b"\x00\x00" + b"\x00Test"
    header = b"ID3" + bytes([3, 0, 0]) + bytes([0, 0, 0, len(id3_body)])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(header + id3_body + frames)
    return path


def _riff_chunk(cid: bytes, payload: bytes) -> bytes:
    pad = b"\x00" if len(payload) & 1 else b""
    return cid + struct.pack("<I", len(payload)) + payload + pad


def make_wav(path: Path) -> Path:
    sample_rate = 8000
    n_samples = 800
    data = b"\x00\x00" * n_samples
    fmt = struct.pack("<HHIIHH", 1, 1, sample_rate, sample_rate * 2, 2, 16)
    # RIFF 的 chunk 长度字段是小端
    body = b"WAVE" + _riff_chunk(b"fmt ", fmt) + _riff_chunk(b"data", data)
    blob = b"RIFF" + struct.pack("<I", len(body)) + body
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(blob)
    return path


def make_mp4(path: Path, *, faststart: bool = False, num_chunks: int = 3) -> Path:
    """手工构造 MP4。

    faststart=True  → moov 在 mdat 之前（写入标识会移动 mdat，必须修正 stco）
    faststart=False → moov 在 mdat 之后（最坏情况需特殊处理）
    """
    ftyp = _box(b"ftyp", b"isom" + struct.pack(">I", 512) + b"isomiso2mp41")

    chunk_payload = b"\x00\x00\x00\x08free" + b"\xAA" * 64
    mdat_payload = chunk_payload * num_chunks
    mdat = _box(b"mdat", mdat_payload)

    # chunk offset 需按最终布局计算
    moov_size_guess = 512  # 先占位，稍后重算
    if faststart:
        mdat_start = len(ftyp) + moov_size_guess + 8
    else:
        mdat_start = len(ftyp) + 8

    offsets = []
    for i in range(num_chunks):
        offsets.append(mdat_start + i * len(chunk_payload))

    def build_moov(offsets: list[int]) -> bytes:
        stco_entries = b"".join(struct.pack(">I", o) for o in offsets)
        stco = _box(b"stco", b"\x00\x00\x00\x00" + struct.pack(">I", len(offsets)) + stco_entries)
        stsz = _box(
            b"stsz",
            b"\x00\x00\x00\x00"
            + struct.pack(">I", len(chunk_payload))
            + struct.pack(">I", num_chunks),
        )
        stsc = _box(b"stsc", b"\x00\x00\x00\x00" + struct.pack(">I", 0))
        stbl = _box(b"stbl", stco + stsz + stsc)
        minf = _box(b"minf", stbl)
        mdia = _box(b"mdia", minf)
        hdlr = _box(b"hdlr", b"\x00" * 4 + b"vide" + b"\x00" * 12 + b"\x00")
        trak = _box(b"trak", _box(b"tkhd", b"\x00" * 84) + _box(b"mdia", mdia) if False else mdia)
        mvhd = _box(b"mvhd", b"\x00" * 100)
        return _box(b"moov", mvhd + trak + hdlr)

    # 迭代两次使布局自洽
    moov = build_moov(offsets)
    if faststart:
        mdat_start = len(ftyp) + len(moov) + 8
        offsets = [mdat_start + i * len(chunk_payload) for i in range(num_chunks)]
        moov = build_moov(offsets)
        blob = ftyp + moov + mdat
    else:
        blob = ftyp + mdat + moov

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(blob)
    return path


def make_markdown(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "---\ntitle: 一次山野徒步\n---\n\n# 山野笔记\n\n正文内容。\n",
        encoding="utf-8",
    )
    return path


def make_html(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "<!doctype html>\n<html><head><title>t</title></head><body><p>正文</p></body></html>\n",
        encoding="utf-8",
    )
    return path


def make_txt(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("一段纯文本内容。\n", encoding="utf-8")
    return path
