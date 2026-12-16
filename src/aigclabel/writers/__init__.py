"""写入器调度。"""

from __future__ import annotations

from pathlib import Path
from types import ModuleType

from ..models import MediaKind
from . import audio, image, text, video
from .base import ReadResult, WriterError

_MODULES = {
    MediaKind.IMAGE: image,
    MediaKind.VIDEO: video,
    MediaKind.AUDIO: audio,
    MediaKind.TEXT: text,
}

__all__ = ["ReadResult", "WriterError", "audio", "image", "read_label", "text", "video", "write_label"]


def module_for(kind: MediaKind) -> ModuleType:
    mod = _MODULES.get(kind)
    if mod is None:
        raise WriterError(f"没有适用于 {kind} 的写入器")
    return mod


def read_label(path: Path, kind: MediaKind) -> ReadResult:
    result: ReadResult = module_for(kind).read_label(Path(path))
    return result


def write_label(path: Path, kind: MediaKind, payload_json: str) -> None:
    module_for(kind).write_label(Path(path), payload_json)
