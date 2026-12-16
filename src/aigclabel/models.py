"""AIGCLabel 核心数据模型。

设计约束（来自方案 §3.1 / §4.4）：
- 全部判定只依赖输入字节与规则包，不依赖网络与时钟（时间必须由调用方显式传入）。
- 任何「查不到」都必须显式表达为 unverifiable，禁止静默当作「不存在」。
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from pathlib import Path


class MediaKind(str, enum.Enum):
    IMAGE = "image"
    VIDEO = "video"
    AUDIO = "audio"
    TEXT = "text"


class Severity(str, enum.Enum):
    BLOCKER = "blocker"
    WARN = "warn"
    INFO = "info"
    # 显式表达「无法判定」，绝不与「通过」混淆。
    UNVERIFIABLE = "unverifiable"


class Status(str, enum.Enum):
    COMPLIANT = "compliant"
    NON_COMPLIANT = "non_compliant"
    PARTIAL = "partial"


SEVERITY_ORDER = {
    Severity.BLOCKER: 0,
    Severity.WARN: 1,
    Severity.UNVERIFIABLE: 2,
    Severity.INFO: 3,
}


@dataclass(frozen=True)
class LabelField:
    """单个隐式标识字段。

    key 使用国标附录 E 的标准化字段名（Label / ContentProducer / ...）。
    container 记录实际落盘位置，便于跨平台排查「字段写对了但平台不读」。
    """

    key: str
    value: str
    source: str  # "user" | "derived" | "platform"
    container: str
    clause: str | None = None

    def as_dict(self) -> dict[str, str]:
        out = {"key": self.key, "value": self.value, "source": self.source, "container": self.container}
        if self.clause:
            out["clause"] = self.clause
        return out


@dataclass(frozen=True)
class ExplicitMark:
    kind: str  # "badge" | "textbar" | "audio_cue" | "video_text" | "none"
    rendered: bool
    text: str = ""
    bbox: tuple[int, int, int, int] | None = None
    # 渲染指标的实测值，用于规则求值（不是配置值）。
    text_height_ratio: float | None = None  # 文字墨迹高度 / 画面最短边
    contrast_ratio: float | None = None
    margin_ratio: float | None = None
    position: str = ""  # bottom-right / bottom-left / top-right / top-left / bottom-center
    region: str = ""  # "edge_corner" | "center" | "unknown"
    duration_s: float | None = None
    start_frame: bool | None = None  # None = 未验证
    note: str = ""

    @property
    def is_none(self) -> bool:
        return self.kind == "none" or not self.rendered

    def as_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "rendered": self.rendered,
            "text": self.text,
            "bbox": list(self.bbox) if self.bbox else None,
            "text_height_ratio": self.text_height_ratio,
            "contrast_ratio": self.contrast_ratio,
            "margin_ratio": self.margin_ratio,
            "position": self.position,
            "region": self.region,
            "duration_s": self.duration_s,
            "start_frame": self.start_frame,
            "note": self.note,
        }


@dataclass(frozen=True)
class Asset:
    path: Path
    kind: MediaKind
    size: int
    sha256: str
    container: str
    # 是否为本工具支持的容器；不支持时后续步骤必须显式 skipped，不得当作通过。
    supported: bool = True
    note: str = ""


@dataclass
class ComplianceFinding:
    severity: Severity
    clause: str
    field: str
    message: str
    expected: str | None = None
    actual: str | None = None
    fix_hint: str | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "severity": self.severity.value,
            "clause": self.clause,
            "field": self.field,
            "message": self.message,
            "expected": self.expected,
            "actual": self.actual,
            "fix_hint": self.fix_hint,
        }


@dataclass
class LabelingResult:
    asset: Asset
    fields: list[LabelField] = field(default_factory=list)
    explicit: ExplicitMark = field(default_factory=lambda: ExplicitMark(kind="none", rendered=False))
    findings: list[ComplianceFinding] = field(default_factory=list)
    output_path: Path | None = None
    duration_ms: int = 0
    payload: str = ""

    @property
    def status(self) -> Status:
        if any(f.severity is Severity.BLOCKER for f in self.findings):
            return Status.NON_COMPLIANT
        if any(f.severity in (Severity.WARN, Severity.UNVERIFIABLE) for f in self.findings):
            return Status.PARTIAL
        return Status.COMPLIANT

    def counts(self) -> dict[str, int]:
        out = {s.value: 0 for s in Severity}
        for f in self.findings:
            out[f.severity.value] += 1
        return out


@dataclass
class ManifestEntry:
    asset_sha256: str
    source_path: str
    output_path: str | None
    kind: str
    container: str
    fields: dict[str, str]
    explicit_kind: str
    status: str
    findings: list[dict[str, object]] = field(default_factory=list)
    produce_id: str = ""
    duration_ms: int = 0

    def as_dict(self) -> dict[str, object]:
        return {
            "asset_sha256": self.asset_sha256,
            "source_path": self.source_path,
            "output_path": self.output_path,
            "kind": self.kind,
            "container": self.container,
            "fields": self.fields,
            "explicit_kind": self.explicit_kind,
            "status": self.status,
            "findings": self.findings,
            "produce_id": self.produce_id,
            "duration_ms": self.duration_ms,
        }


@dataclass
class PlatformCompatibility:
    """平台兼容性矩阵的一行 —— 项目核心资产，只允许写入实测结果。"""

    platform: str
    media_kind: str
    container: str
    tool_version: str
    field: str
    survived: bool
    note: str = ""
    tested_at: str = ""

    def as_row(self) -> dict[str, str]:
        return {
            "platform": self.platform,
            "media_kind": self.media_kind,
            "container": self.container,
            "tool_version": self.tool_version,
            "field": self.field,
            "survived": "true" if self.survived else "false",
            "note": self.note,
            "tested_at": self.tested_at,
        }
