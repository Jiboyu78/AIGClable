"""AIGCLabel —— AIGC 内容标识合规工具链。

默认路径完全离线、无 LLM、确定性可复现。

公开 SDK：

    from aigclabel import stamp, check, load_pack

    result = stamp("cover.jpg", producer_code="某某工作室", explicit=["badge"], out_dir="./labeled")
    report = check("labeled/cover.jpg")
"""

from __future__ import annotations

from pathlib import Path

from .models import (
    Asset,
    ComplianceFinding,
    ExplicitMark,
    LabelField,
    LabelingResult,
    ManifestEntry,
    MediaKind,
    Severity,
    Status,
)
from .payload import build_payload, derive_produce_id, dumps, parse
from .pipeline import TOOL_VERSION, StampOptions, check_one, stamp_one
from .rules.pack import Pack, load_pack, merge_platform

__version__ = TOOL_VERSION

__all__ = [
    "TOOL_VERSION",
    "Asset",
    "ComplianceFinding",
    "ExplicitMark",
    "LabelField",
    "LabelingResult",
    "ManifestEntry",
    "MediaKind",
    "Pack",
    "Severity",
    "StampOptions",
    "Status",
    "__version__",
    "build_payload",
    "check",
    "derive_produce_id",
    "dumps",
    "load_pack",
    "merge_platform",
    "parse",
    "stamp",
]


def stamp(
    path: str | Path,
    *,
    producer_code: str,
    label: str = "1",
    explicit: list[str] | None = None,
    style: str = "badge",
    out_dir: str | Path | None = None,
    in_place: bool = False,
    produced_at: str | None = None,
    font: str | None = None,
    rules: str = "gb45438-2025",
    platform: list[str] | None = None,
) -> LabelingResult:
    """为单个素材写入标识并返回判定结果（同步 API）。"""
    pack = load_pack(rules)
    for item in platform or []:
        pack = merge_platform(pack, item)
    from .assets import probe_asset

    opts = StampOptions(
        producer_code=producer_code,
        produced_at=produced_at or "1970-01-01T00:00:00+00:00",
        label=label,
        explicit=tuple(explicit or ()),
        out_dir=Path(out_dir).expanduser() if out_dir else None,
        in_place=in_place,
        render_style=style,
        font_path=font,
    )
    return stamp_one(probe_asset(Path(path)), pack, opts)


def check(
    path: str | Path,
    *,
    rules: str = "gb45438-2025",
    platform: list[str] | None = None,
) -> LabelingResult:
    """合规自检单个素材。"""
    pack = load_pack(rules)
    for item in platform or []:
        pack = merge_platform(pack, item)
    return check_one(Path(path), pack)
