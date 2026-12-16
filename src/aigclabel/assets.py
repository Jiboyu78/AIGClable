"""素材探测：判定媒体类型与容器，计算内容哈希。

原则：不做模糊猜测。无法识别的容器返回 supported=False，并由上层显式标记 skipped。
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from .models import Asset, MediaKind

IMAGE_EXT = {".jpg", ".jpeg", ".jpe", ".png", ".webp"}
VIDEO_EXT = {".mp4", ".mov", ".m4v"}
AUDIO_EXT = {".mp3", ".wav", ".m4a"}
TEXT_EXT = {".md", ".markdown", ".html", ".htm", ".txt"}

CONTAINER_BY_EXT = {
    ".jpg": "jpeg",
    ".jpeg": "jpeg",
    ".jpe": "jpeg",
    ".png": "png",
    ".webp": "webp",
    ".mp4": "mp4",
    ".mov": "mov",
    ".m4v": "mp4",
    ".mp3": "mp3",
    ".wav": "wav",
    ".m4a": "m4a",
    ".md": "markdown",
    ".markdown": "markdown",
    ".html": "html",
    ".htm": "html",
    ".txt": "text",
}

KIND_BY_CONTAINER = {
    "jpeg": MediaKind.IMAGE,
    "png": MediaKind.IMAGE,
    "webp": MediaKind.IMAGE,
    "mp4": MediaKind.VIDEO,
    "mov": MediaKind.VIDEO,
    "mp3": MediaKind.AUDIO,
    "wav": MediaKind.AUDIO,
    "m4a": MediaKind.AUDIO,
    "markdown": MediaKind.TEXT,
    "html": MediaKind.TEXT,
    "text": MediaKind.TEXT,
}

# 通过文件头校正扩展名（扩展名不可信：用户常把 png 存成 .jpg）。
_MAGIC: tuple[tuple[bytes, str], ...] = (
    (b"\xff\xd8\xff", "jpeg"),
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"RIFF", "riff"),  # WEBP / WAV 需再判 subtype
    (b"ID3", "mp3"),
    (b"fLaC", "flac"),
)


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            block = fh.read(chunk)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def detect_container(path: Path) -> str:
    ext = path.suffix.lower()
    by_ext = CONTAINER_BY_EXT.get(ext, "")

    if ext in TEXT_EXT:
        return by_ext

    try:
        with path.open("rb") as fh:
            head = fh.read(16)
    except OSError:
        return by_ext

    for magic, name in _MAGIC:
        if head.startswith(magic):
            if name == "riff":
                subtype = head[8:12]
                if subtype == b"WEBP":
                    return "webp"
                if subtype == b"WAVE":
                    return "wav"
                return by_ext
            return name
    # MP4 family: 4 字节 size + "ftyp" + brand
    if len(head) >= 12 and head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in (b"qt  ",):
            return "mov"
        if brand in (b"M4A ", b"M4B "):
            return "m4a"
        return "mp4"
    if ext == ".mp3":
        # 无 ID3 头的裸 MPEG 帧
        return "mp3"
    return by_ext or "unknown"


def probe_asset(path: Path) -> Asset:
    path = path.expanduser()
    if not path.exists():
        raise FileNotFoundError(f"素材不存在：{path}")
    if not path.is_file():
        raise IsADirectoryError(f"不是文件：{path}")

    container = detect_container(path)
    kind = KIND_BY_CONTAINER.get(container)
    size = path.stat().st_size
    if kind is None:
        return Asset(
            path=path,
            kind=MediaKind.TEXT,
            size=size,
            sha256=sha256_file(path),
            container=container,
            supported=False,
            note=f"无法识别的容器 {container!r}，已跳过（不会当作合规）",
        )
    return Asset(path=path, kind=kind, size=size, sha256=sha256_file(path), container=container)


def expand_paths(patterns: list[str]) -> list[Path]:
    """展开通配符与目录。目录只展开一层，不递归——批量打标时递归容易误伤。"""
    import glob

    out: list[Path] = []
    for pattern in patterns:
        p = Path(pattern).expanduser()
        if p.is_dir():
            for child in sorted(p.iterdir()):
                if child.is_file():
                    out.append(child)
            continue
        matches = sorted(glob.glob(pattern, recursive=False))
        if matches:
            out.extend(Path(m) for m in matches if Path(m).is_file())
        elif p.is_file():
            out.append(p)
    # 去重但保持顺序
    seen: set[str] = set()
    uniq: list[Path] = []
    for path in out:
        key = str(path.resolve())
        if key not in seen:
            seen.add(key)
            uniq.append(path)
    return uniq
