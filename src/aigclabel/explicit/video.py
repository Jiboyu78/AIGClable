"""Opt-in H.264 rendering. Verify decoded frames before publishing the copy."""

from __future__ import annotations

import io
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image, ImageChops, ImageStat

from ..models import ExplicitMark
from .renderer import RenderSpec, render_badge


def executable() -> str:
    binary = shutil.which("ffmpeg")
    if binary:
        return binary
    try:
        from imageio_ffmpeg import get_ffmpeg_exe
    except ImportError as exc:
        raise ValueError("需要 ffmpeg 或安装可选依赖 aigclabel[video]") from exc
    return str(get_ffmpeg_exe())


def _run(args: list[str]) -> bytes:
    proc = subprocess.run(
        [executable(), "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe", *args],
        capture_output=True,
        timeout=600,
        check=False,
    )
    if proc.returncode:
        raise ValueError(proc.stderr.decode(errors="replace")[-400:])
    return proc.stdout


def _frame(path: Path, second: float) -> Image.Image:
    frame = _run(
        [
            "-ss",
            str(second),
            "-i",
            str(path.resolve()),
            "-map",
            "0:v:0",
            "-frames:v",
            "1",
            "-f",
            "image2pipe",
            "-vcodec",
            "png",
            "pipe:1",
        ]
    )
    if not frame:
        raise ValueError("缺少可解码画面，视频需长于 2 秒")
    with Image.open(io.BytesIO(frame)) as image:
        return image.convert("RGB")


def render_video(path: Path, font_path: str | None) -> ExplicitMark:
    first = _frame(path, 0)
    if min(first.size) < 160 or first.width % 2 or first.height % 2:
        raise ValueError("视频短边至少 160 像素，宽高须为偶数")
    badge, mark, _ = render_badge(
        Image.new("RGB", first.size, "white"),
        RenderSpec(font_path=font_path, redundant_corner=False),
    )
    if mark.bbox is None:
        raise ValueError("角标未生成")
    x, y, _, _ = mark.bbox
    chip = badge.crop(mark.bbox)
    # yuv420p overlays are aligned to the chroma grid. Encode and sample
    # the identical rectangle even when font metrics produce odd offsets.
    x -= x % 2
    y -= y % 2
    box = (x, y, x + chip.width, y + chip.height)
    with TemporaryDirectory(dir=path.parent) as tmp:
        overlay = Path(tmp) / "label.png"
        chip.save(overlay)
        out = Path(tmp) / path.name
        _run(
            [
                "-i",
                str(path.resolve()),
                "-i",
                str(overlay.resolve()),
                "-filter_complex",
                f"[0:v:0][1:v:0]overlay={x}:{y}:eof_action=repeat[marked]",
                "-map",
                "[marked]",
                "-map",
                "0:a?",
                "-map_metadata",
                "0",
                "-c:v",
                "libx264",
                "-crf",
                "18",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "copy",
                "-movflags",
                "+faststart",
                str(out.resolve()),
            ]
        )
        for second in (0, 2):
            decoded = _frame(out, second).crop(box)
            if max(ImageStat.Stat(ImageChops.difference(decoded, chip)).mean) > 18:
                raise ValueError(f"在 {second}s 处未能校验角标")
        out.replace(path)
    return replace(
        mark,
        bbox=box,
        kind="video_text",
        duration_s=2.0,
        start_frame=True,
        note="全程叠加，抽检首帧与第 2 秒",
    )
