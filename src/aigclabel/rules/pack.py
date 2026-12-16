"""规则包数据模型与加载。

规则包是项目的核心可扩展资产：法务/合规岗改 YAML 即可改变判定，不需要写代码。
因此这里的字段刻意做成「声明式条件」，不引入通用规则引擎。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Any

import yaml

from ..models import MediaKind, Severity

KIND_ALIASES: dict[str, MediaKind] = {
    "image": MediaKind.IMAGE,
    "video": MediaKind.VIDEO,
    "audio": MediaKind.AUDIO,
    "text": MediaKind.TEXT,
}

VALID_SEVERITIES = {s.value for s in Severity}


class RulePackError(ValueError):
    pass


@dataclass(frozen=True)
class FieldRule:
    key: str
    clause: str
    required: bool
    severity: Severity
    kinds: tuple[MediaKind, ...]
    description: str = ""
    const: str | None = None
    pattern: str | None = None
    enum: tuple[str, ...] = ()
    max_length: int | None = None
    source: str = "derived"
    container_map: dict[str, str] = field(default_factory=dict)

    def applies_to(self, kind: MediaKind) -> bool:
        return kind in self.kinds


@dataclass(frozen=True)
class ExplicitRule:
    min_height_ratio: float = 0.05
    min_visibility_ratio: float = 0.0
    contrast_min: float = 4.5
    safe_margin_ratio: float = 0.05
    allowed_regions: tuple[str, ...] = ("edge_corner", "edge")
    require_start_frame: bool = False
    min_duration_s: float = 0.0
    text_any_groups: tuple[tuple[str, ...], ...] = ()
    positions: tuple[str, ...] = ()
    clause: str = ""


@dataclass(frozen=True)
class PlatformOverride:
    platform: str
    label: str
    fields: tuple[FieldRule, ...] = ()
    explicit: ExplicitRule | None = None
    declaration_steps: tuple[str, ...] = ()
    notes: str = ""
    sources: tuple[str, ...] = ()


@dataclass(frozen=True)
class Pack:
    id: str
    standard: str
    version: str
    effective_date: str
    fields: tuple[FieldRule, ...]
    explicit: ExplicitRule
    platforms: dict[str, PlatformOverride] = field(default_factory=dict)
    notes: str = ""
    sources: tuple[str, ...] = ()

    def fields_for(self, kind: MediaKind) -> list[FieldRule]:
        return [f for f in self.fields if f.applies_to(kind)]


def _as_severity(value: object, where: str) -> Severity:
    text = str(value or "warn").lower()
    if text not in VALID_SEVERITIES:
        raise RulePackError(f"{where}: 非法 severity {value!r}，可选 {sorted(VALID_SEVERITIES)}")
    return Severity(text)


def _parse_kinds(raw: object, where: str) -> tuple[MediaKind, ...]:
    if raw is None:
        return tuple(KIND_ALIASES.values())
    items = raw if isinstance(raw, list) else str(raw).split(",")
    out = []
    for item in items:
        key = str(item).strip().lower()
        if key not in KIND_ALIASES:
            raise RulePackError(f"{where}: 未知媒体类型 {item!r}")
        out.append(KIND_ALIASES[key])
    return tuple(out)


def _parse_field(raw: dict[str, Any], where: str) -> FieldRule:
    key = str(raw.get("key", "")).strip()
    if not key:
        raise RulePackError(f"{where}: 字段缺少 key")
    pattern = raw.get("pattern")
    if pattern:
        try:
            re.compile(str(pattern))
        except re.error as exc:
            raise RulePackError(f"{where}.{key}: pattern 非法（{exc}）") from exc
    enum_raw = raw.get("enum") or ()
    return FieldRule(
        key=key,
        clause=str(raw.get("clause", "")),
        required=bool(raw.get("required", True)),
        severity=_as_severity(raw.get("severity", "warn"), f"{where}.{key}"),
        kinds=_parse_kinds(raw.get("kind"), f"{where}.{key}"),
        description=str(raw.get("description", "")),
        const=None if raw.get("const") is None else str(raw["const"]),
        pattern=None if pattern is None else str(pattern),
        enum=tuple(str(x) for x in enum_raw),
        max_length=None if raw.get("max_length") is None else int(raw["max_length"]),
        source=str(raw.get("source", "derived")),
        container_map={str(k): str(v) for k, v in (raw.get("container_map") or {}).items()},
    )


def _parse_explicit(raw: dict[str, Any] | None, where: str) -> ExplicitRule:
    raw = raw or {}
    groups = raw.get("text_any_groups") or []
    parsed_groups: list[tuple[str, ...]] = []
    for grp in groups:
        if isinstance(grp, str):
            parsed_groups.append((grp,))
        elif isinstance(grp, list):
            parsed_groups.append(tuple(str(x) for x in grp))
        else:
            raise RulePackError(f"{where}.text_any_groups: 每项应为字符串或字符串数组")
    return ExplicitRule(
        min_height_ratio=float(raw.get("min_height_ratio", 0.05)),
        min_visibility_ratio=float(raw.get("min_visibility_ratio", 0.0)),
        contrast_min=float(raw.get("contrast_min", 4.5)),
        safe_margin_ratio=float(raw.get("safe_margin_ratio", 0.05)),
        allowed_regions=tuple(str(x) for x in (raw.get("allowed_regions") or ["edge_corner", "edge"])),
        require_start_frame=bool(raw.get("require_start_frame", False)),
        min_duration_s=float(raw.get("min_duration_s", 0.0)),
        text_any_groups=tuple(parsed_groups),
        positions=tuple(str(x) for x in (raw.get("positions") or [])),
        clause=str(raw.get("clause", "")),
    )


def parse_pack(data: dict[str, Any], *, pack_id: str = "") -> Pack:
    if not isinstance(data, dict):
        raise RulePackError("规则包顶层必须是映射")
    where = pack_id or str(data.get("standard", "pack"))
    fields = tuple(_parse_field(item, where) for item in (data.get("fields") or []))
    explicit = _parse_explicit(data.get("explicit_requirements"), where)

    platforms: dict[str, PlatformOverride] = {}
    for pid, praw in (data.get("platform_overrides") or {}).items():
        praw = praw or {}
        pf_fields = tuple(
            _parse_field(item, f"{where}.platform_overrides.{pid}") for item in (praw.get("fields") or [])
        )
        platforms[str(pid)] = PlatformOverride(
            platform=str(pid),
            label=str(praw.get("label", pid)),
            fields=pf_fields,
            explicit=_parse_explicit(praw["explicit"], f"{where}.{pid}") if praw.get("explicit") else None,
            declaration_steps=tuple(str(x) for x in (praw.get("declaration_steps") or [])),
            notes=str(praw.get("notes", "")),
            sources=tuple(str(x) for x in (praw.get("sources") or [])),
        )
    return Pack(
        id=pack_id or str(data.get("id", "gb45438-2025")),
        standard=str(data.get("standard", "")),
        version=str(data.get("version", "0")),
        effective_date=str(data.get("effective_date", "")),
        fields=fields,
        explicit=explicit,
        platforms=platforms,
        notes=str(data.get("notes", "")),
        sources=tuple(str(x) for x in (data.get("sources") or [])),
    )


BUILTIN_DIR = ("rules", "builtin")


def _builtin_root() -> Traversable:
    return resources.files("aigclabel").joinpath(*BUILTIN_DIR)


def available_packs() -> list[str]:
    root = _builtin_root()
    names = sorted(p.name for p in root.iterdir() if p.name.endswith(".yaml"))
    plat_dir = root.joinpath("platforms")
    if plat_dir.is_dir():
        names += sorted(f"platforms/{p.name}" for p in plat_dir.iterdir() if p.name.endswith(".yaml"))
    return names


def _load_platform_file(path: Traversable) -> PlatformOverride:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise RulePackError(f"{path.name}: 平台规则文件顶层必须是映射")
    pid = str(data.get("platform") or Path(path.name).stem)
    where = f"平台包 {pid}"
    fields = tuple(_parse_field(item, where) for item in (data.get("fields") or []))
    # 平台包里未显式声明 source=platform 的字段，默认视为平台流程项
    fields = tuple(
        f if f.source == "platform" else FieldRule(**{**f.__dict__, "source": "platform"}) for f in fields
    )
    return PlatformOverride(
        platform=pid,
        label=str(data.get("label", pid)),
        fields=fields,
        explicit=_parse_explicit(data.get("explicit"), where) if data.get("explicit") else None,
        declaration_steps=tuple(str(x) for x in (data.get("declaration_steps") or [])),
        notes=str(data.get("notes", "")),
        sources=tuple(str(x) for x in (data.get("sources") or [])),
    )


def attach_platform_packs(pack: Pack) -> Pack:
    """把 builtin/platforms/*.yaml 挂载为 pack.platforms，使 --platform 可用。"""
    plat_dir = _builtin_root().joinpath("platforms")
    if not plat_dir.is_dir():
        return pack
    platforms = dict(pack.platforms)
    entries = sorted(plat_dir.iterdir(), key=lambda t: t.name)
    for entry in entries:
        if not entry.name.endswith((".yaml", ".yml")):
            continue
        ov = _load_platform_file(entry)
        platforms.setdefault(ov.platform, ov)
    if not platforms:
        return pack
    return Pack(
        id=pack.id,
        standard=pack.standard,
        version=pack.version,
        effective_date=pack.effective_date,
        fields=pack.fields,
        explicit=pack.explicit,
        platforms=platforms,
        notes=pack.notes,
        sources=pack.sources,
    )


def load_pack(name_or_path: str) -> Pack:
    """按名称加载内置规则包，或按路径加载自定义规则包，并自动挂载内置平台扩展。"""
    candidate = Path(name_or_path).expanduser()
    if candidate.suffix in (".yaml", ".yml") and candidate.is_file():
        text = candidate.read_text(encoding="utf-8")
        return attach_platform_packs(parse_pack(yaml.safe_load(text) or {}, pack_id=candidate.stem))

    key = name_or_path.strip()
    if key.endswith(".yaml"):
        target = _builtin_root().joinpath(key)
        if not target.is_file():
            raise RulePackError(f"内置规则包不存在：{key}")
    elif "/" in key:
        target = _builtin_root().joinpath(key + ".yaml")
    else:
        target = _builtin_root().joinpath(key + ".yaml")
    if not target.is_file():
        raise RulePackError(f"未知规则包：{key}（可用：{', '.join(available_packs())}）")
    data = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    return attach_platform_packs(parse_pack(data, pack_id=Path(key).stem))


def merge_platform(pack: Pack, platform: str) -> Pack:
    """把平台扩展叠加到国标包上，返回新的 Pack。"""
    if platform not in pack.platforms:
        raise RulePackError(f"规则包 {pack.id} 未定义平台 {platform}（可用：{', '.join(pack.platforms)}）")
    override = pack.platforms[platform]
    fields = list(pack.fields)
    existing = {f.key for f in fields}
    for extra in override.fields:
        if extra.key in existing:
            fields = [extra if f.key == extra.key else f for f in fields]
        else:
            fields.append(extra)
    explicit = override.explicit or pack.explicit
    return Pack(
        id=pack.id,
        standard=pack.standard,
        version=pack.version,
        effective_date=pack.effective_date,
        fields=tuple(fields),
        explicit=explicit,
        platforms=pack.platforms,
        notes=pack.notes,
        sources=pack.sources,
    )
