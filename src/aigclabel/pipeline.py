"""stamp / check / probe 三条流水线编排。

设计要点：
- 所有降级都必须显式记录（skipped / unverifiable），禁止静默通过。
- 内容哈希在写入**之前**计算，保证 manifest 记录的是「原始内容」身份。
- 视频与音视频显式标识依赖 ffmpeg；未安装时产出 unverifiable 并提示人工，不假装完成。
"""

from __future__ import annotations

import shutil
import tempfile
import time
from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path

from . import compat as compat_mod
from .assets import probe_asset
from .explicit import RenderSpec, audio_cue, render_for_kind, text_note
from .models import (
    Asset,
    ComplianceFinding,
    ExplicitMark,
    LabelField,
    LabelingResult,
    MediaKind,
    PlatformCompatibility,
    Severity,
)
from .payload import build_payload, derive_produce_id, dumps
from .rules import engine
from .rules.pack import Pack
from .writers import read_label, write_label

TOOL_VERSION = "0.3.0"


class PipelineError(RuntimeError):
    pass


@dataclass
class StampOptions:
    producer_code: str
    produced_at: str
    label: str = "1"
    explicit: tuple[str, ...] = ()
    out_dir: Path | None = None
    in_place: bool = False
    render_style: str = "badge"
    font_path: str | None = None
    redundant_corner: bool = True
    fit_aspect: float | None = None
    fit_mode: str = "pad"


def _target_path(asset: Asset, opts: StampOptions) -> Path:
    if opts.in_place:
        return asset.path
    if opts.out_dir is None:
        raise PipelineError("必须指定 --out 或 --in-place")
    rel_name = asset.path.name
    return opts.out_dir / rel_name


def _build_fields(asset: Asset, opts: StampOptions) -> tuple[list[LabelField], str]:
    produce_id = derive_produce_id(asset.sha256, opts.producer_code, opts.produced_at)
    payload = build_payload(
        label=opts.label,
        content_producer=opts.producer_code,
        produce_id=produce_id,
    )
    payload_json = dumps(payload)
    fields = [
        LabelField("Label", opts.label, "user", "AIGC.Label", "6.1 a) 1)"),
        LabelField("ContentProducer", opts.producer_code, "user", "AIGC.ContentProducer", "6.1 a) 2)"),
        LabelField("ProduceID", produce_id, "derived", "AIGC.ProduceID", "6.1 a) 3)"),
        LabelField("ContentPropagator", opts.producer_code, "derived", "AIGC.ContentPropagator", "6.1 a) 4)"),
        LabelField("PropagateID", produce_id, "derived", "AIGC.PropagateID", "6.1 a) 5)"),
    ]
    return fields, payload_json


def _read_existing(asset: Asset, container_note: str) -> dict[str, str]:
    """回读已落盘字段，用于容器位置与实现一致性核验。"""
    try:
        got = read_label(asset.path, asset.kind)
    except Exception:  # noqa: BLE001
        return {}
    if not got.found:
        return {}
    from .payload import try_parse

    parsed = try_parse(got.payload_text)
    return parsed.as_fields() if parsed else {}



def _explicit_note(kind: MediaKind, container: str) -> ComplianceFinding | None:
    """无法自动渲染的媒体类型：显式产出 unverifiable，不静默跳过。

    已支持（不再产出提示）：图片（badge/textbar）、WAV（节奏标识）、
    Markdown/HTML/TXT（起始文字提示）。
    """
    if kind is MediaKind.VIDEO:
        return ComplianceFinding(
            severity=Severity.UNVERIFIABLE,
            clause="5.4",
            field="ExplicitMark",
            message="视频显式标识未自动渲染：请使用 --explicit video 并安装 ffmpeg",
            expected="起始画面边角出现含「人工智能」+「生成」的文字，持续 ≥2s",
            actual="未处理",
            fix_hint="请按 docs/platform-notes.md 的人工步骤在剪辑软件中叠加首帧文字",
        )
    if kind is MediaKind.AUDIO and container != "wav":
        return ComplianceFinding(
            severity=Severity.UNVERIFIABLE,
            clause="5.3",
            field="ExplicitMark",
            message=f"音频节奏标识仅支持 WAV（16-bit PCM）；{container} 需要先转码或重编码",
            expected="音频起始位置出现「短长 短短」节奏提示（GB 45438-2025 §5.3 b）",
            actual=f"{container} 未处理",
            fix_hint="先转换为 WAV 后重跑 stamp；或人工在剪辑软件中拼接提示音",
        )
    return None


def stamp_one(asset: Asset, pack: Pack, opts: StampOptions, *, evaluate: bool = True) -> LabelingResult:
    """Only publish a staged copy after metadata readback succeeds."""
    from .writers.text import sidecar_path

    if not asset.supported:
        return _stamp_copy(asset, pack, opts, evaluate=evaluate)
    target = _target_path(asset, opts)
    if target.is_symlink() or (not opts.in_place and target.resolve() == asset.path.resolve()):
        raise PipelineError(f"输出与输入冲突或为符号链接：{target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as folder:
        staged = replace(opts, in_place=False, out_dir=Path(folder))
        result = _stamp_copy(asset, pack, staged, evaluate=evaluate)
        copy = result.output_path
        if copy is None or any(f.severity is Severity.BLOCKER for f in result.findings):
            result.output_path = None
            return result
        copy.chmod(asset.path.stat().st_mode & 0o777)
        copy.replace(target)
        if asset.kind is MediaKind.TEXT and sidecar_path(copy).exists():
            sidecar_path(copy).replace(sidecar_path(target))
        result.output_path = target
        return result


def _stamp_copy(asset: Asset, pack: Pack, opts: StampOptions, *, evaluate: bool) -> LabelingResult:
    """写入顺序至关重要：**先渲染像素，再写元数据**。

    反面教材（本实现第一版踩过的坑）：先写 XMP/tEXt，再用 Pillow 保存显式标识，
    Pillow 重新编码会整体丢弃原有元数据容器 → 标识写入「成功」但回读为空。
    这正是方案 §7 R4 描述的失效模式，因此顺序被固定下来并由回归测试守护。
    """
    started = time.perf_counter()
    findings: list[ComplianceFinding] = []

    if not asset.supported:
        findings.append(
            ComplianceFinding(
                severity=Severity.UNVERIFIABLE,
                clause="输入",
                field="container",
                message=asset.note or "不支持的容器",
                fix_hint="转换为受支持容器后重试：jpeg/png/webp/mp4/mp3/wav/md/html/txt",
            )
        )
        return LabelingResult(asset=asset, findings=findings, duration_ms=0)

    fields, payload_json = _build_fields(asset, opts)
    target = _target_path(asset, opts)

    if not opts.in_place:
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.resolve() != asset.path.resolve():
            shutil.copy2(asset.path, target)
            # 源文件自带的 sidecar 也要带过去，否则 check 会误判
            from .writers.text import sidecar_path

            src_sc = sidecar_path(asset.path)
            if src_sc.exists():
                shutil.copy2(src_sc, sidecar_path(target))

    # ---------- 第 1 步：显式标识（会重编码像素，必须先做） ----------
    explicit = ExplicitMark(kind="none", rendered=False)
    if opts.explicit and asset.kind is MediaKind.IMAGE:
        spec = RenderSpec(
            font_path=opts.font_path,
            positions=("bottom-right", "bottom-left", "top-right", "top-left"),
            redundant_corner=opts.redundant_corner,
            fit_aspect=opts.fit_aspect,
            fit_mode=opts.fit_mode,
        )
        try:
            style = "textbar" if ("textbar" in opts.explicit and "badge" not in opts.explicit) else opts.render_style
            _p, explicit, warns = render_for_kind(target, spec, style=style)
            for w in warns:
                findings.append(
                    ComplianceFinding(
                        severity=Severity.WARN if w.severity == "warn" else Severity.INFO,
                        clause="渲染环境",
                        field="ExplicitMark",
                        message=w.message,
                        fix_hint=w.fix_hint,
                    )
                )
        except Exception as exc:  # noqa: BLE001
            findings.append(
                ComplianceFinding(
                    severity=Severity.UNVERIFIABLE,
                    clause="5.2",
                    field="ExplicitMark",
                    message=f"显式标识渲染失败：{exc}",
                    fix_hint="检查该图片是否为有效位图；隐式标识仍会继续写入",
                )
            )
    elif "video" in opts.explicit and asset.kind is MediaKind.VIDEO:
        import subprocess

        from .explicit.video import render_video
        try:
            explicit=render_video(target,opts.font_path)
        except (ValueError,RuntimeError,OSError,subprocess.SubprocessError) as exc:
            raise PipelineError(f"视频角标渲染失败，未发布成品：{exc}") from exc
    elif opts.explicit and asset.kind is MediaKind.AUDIO and asset.container == "wav":
        # WAV：GB 45438-2025 §5.3 b) 节奏标识（「短长 短短」= AI 摩斯码）
        try:
            cue_seconds, _rate = audio_cue.embed_cue(target)
            explicit = ExplicitMark(
                kind="audio_cue",
                rendered=True,
                text="",
                position="start",
                duration_s=round(cue_seconds, 2),
                note=audio_cue.CUE_NOTE,
            )
        except Exception as exc:  # noqa: BLE001
            findings.append(
                ComplianceFinding(
                    severity=Severity.UNVERIFIABLE,
                    clause="5.3",
                    field="ExplicitMark",
                    message=f"音频节奏标识嵌入失败：{exc}",
                    fix_hint="仅支持 16-bit PCM WAV；隐式标识已写入，不受影响",
                )
            )
    elif opts.explicit and asset.kind is MediaKind.TEXT:
        # 文本：GB 45438-2025 §5.1 d) 起始位置文字提示
        try:
            explicit = text_note.insert_text_note(target)
            if not text_note.read_text_note(target):
                findings.append(
                    ComplianceFinding(
                        severity=Severity.UNVERIFIABLE,
                        clause="5.1",
                        field="ExplicitMark",
                        message="文本显式标识写入后回读失败",
                        fix_hint="检查文件是否为 UTF-8 可读文本",
                    )
                )
        except Exception as exc:  # noqa: BLE001
            findings.append(
                ComplianceFinding(
                    severity=Severity.UNVERIFIABLE,
                    clause="5.1",
                    field="ExplicitMark",
                    message=f"文本显式标识插入失败：{exc}",
                    fix_hint="仅支持 markdown/html/txt；隐式标识已写入，不受影响",
                )
            )
    elif opts.explicit:
        note = _explicit_note(asset.kind, asset.container)
        if note:
            findings.append(note)
    elif asset.kind is MediaKind.IMAGE:
        findings.append(
            ComplianceFinding(
                severity=Severity.INFO,
                clause="5.2",
                field="ExplicitMark",
                message="未启用显式标识（--explicit 未指定）",
                fix_hint="面向小红书 / 公众号发布时，需追加 --explicit badge,textbar",
            )
        )

    # ---------- 第 2 步：隐式标识（必须在重编码之后） ----------
    try:
        write_label(target, asset.kind, payload_json)
    except Exception as exc:  # noqa: BLE001 - 必须把失败变成可见 finding
        findings.append(
            ComplianceFinding(
                severity=Severity.BLOCKER,
                clause="6.1",
                field="AIGC",
                message=f"隐式标识写入失败：{exc}",
                fix_hint="该文件保持原样未修改（原子写入已回滚）；请检查文件是否为有效容器",
            )
        )
        return LabelingResult(
            asset=asset,
            fields=fields,
            explicit=explicit,
            findings=findings,
            duration_ms=int((time.perf_counter() - started) * 1000),
        )

    # ---------- 第 3 步：回读验证 ----------
    readback = read_label(target, asset.kind)
    if not readback.found:
        findings.append(
            ComplianceFinding(
                severity=Severity.BLOCKER,
                clause="6.1 b)",
                field="AIGC",
                message=f"写入后回读失败：{readback.note}",
                fix_hint="该容器可能被上游工具立即重写；请检查容器完整性，或改用 sidecar 兜底",
            )
        )
    elif readback.payload_text != payload_json:
        findings.append(
            ComplianceFinding(
                severity=Severity.BLOCKER,
                clause="6.1 b)",
                field="AIGC",
                message="回读的标识与写入值不一致",
                expected=payload_json[:120],
                actual=readback.payload_text[:120],
                fix_hint="报告为 bug：请附上素材类型与工具版本",
            )
        )

    # ---------- 第 4 步：规则求值 ----------
    if evaluate:
        values = {f.key: f.value for f in fields}
        findings.extend(engine.evaluate_fields(values, pack, asset.kind))
        # 图片/音频/文本的显式标识工具可以自动完成并实测；
        explicit_required = bool(opts.explicit) and (asset.kind is not MediaKind.VIDEO or "video" in opts.explicit)
        findings.extend(
            engine.evaluate_explicit(explicit, pack.explicit, asset.kind, required=explicit_required)
        )
        platform_rules = [f for f in pack.fields if f.source == "platform"]
        if platform_rules:
            findings.extend(engine.check_platform_declaration(pack, platform_rules))

    findings = engine.sort_findings(findings)
    return LabelingResult(
        asset=asset,
        fields=fields,
        explicit=explicit,
        findings=findings,
        output_path=target,
        duration_ms=int((time.perf_counter() - started) * 1000),
        payload=payload_json,
    )


def stamp_many(paths: Iterable[Path], pack: Pack, opts: StampOptions) -> list[LabelingResult]:
    paths = list(paths)
    if not opts.in_place and opts.out_dir:
        names = {path.name.casefold() for path in paths}
        if len(names) != len(paths):
            raise PipelineError("不同输入文件同名，无法写到同一目录，请分批指定 --out")
        if any(path.parent.resolve() == opts.out_dir.resolve() for path in paths):
            raise PipelineError("输出目录包含输入文件，请使用独立目录")
    results: list[LabelingResult] = []
    for path in paths:
        asset = probe_asset(path)
        results.append(stamp_one(asset, pack, opts))
    return results


def check_one(path: Path, pack: Pack, *, require_explicit: bool = True) -> LabelingResult:
    started = time.perf_counter()
    asset = probe_asset(path)
    findings: list[ComplianceFinding] = []

    if not asset.supported:
        findings.append(
            ComplianceFinding(
                severity=Severity.UNVERIFIABLE,
                clause="输入",
                field="container",
                message=asset.note or "不支持的容器",
                fix_hint="转换为受支持容器后重试",
            )
        )
        return LabelingResult(asset=asset, findings=findings)

    readback = read_label(path, asset.kind)
    fields: list[LabelField] = []
    values: dict[str, str] = {}

    if not readback.found:
        findings.append(
            ComplianceFinding(
                severity=Severity.BLOCKER,
                clause="6.1",
                field="AIGC",
                message=f"未读取到隐式标识：{readback.note}",
                expected="文件元数据中存在含 AIGC 的扩展字段",
                actual="不存在",
                fix_hint="运行 aigclabel stamp --producer-code <主体码> 写入标识",
            )
        )
    else:
        from .payload import try_parse

        parsed = try_parse(readback.payload_text)
        if parsed is None:
            findings.append(
                ComplianceFinding(
                    severity=Severity.BLOCKER,
                    clause="附录 E b)",
                    field="AIGC",
                    message="隐式标识存在但不是合法 JSON 结构",
                    actual=readback.payload_text[:120],
                    fix_hint="重新运行 aigclabel stamp 覆盖为合规格式",
                )
            )
        else:
            values = parsed.as_fields()
            fields = [
                LabelField(k, v, "existing", readback.container)
                for k, v in values.items()
            ]

    findings.extend(engine.evaluate_fields(values, pack, asset.kind))

    # 显式标识：check 阶段无法从像素可靠反推，只能声明 unverifiable 并说明原因
    findings.append(
        ComplianceFinding(
            severity=Severity.UNVERIFIABLE,
            clause="5.2 / 5.4",
            field="ExplicitMark",
            message="check 只校验文件元数据，不反推画面中的显式标识是否存在",
            fix_hint="显式标识请用 aigclabel stamp --explicit 生成，并在发布页人工确认可见"
            if require_explicit
            else None,
        )
    )
    platform_rules = [f for f in pack.fields if f.source == "platform"]
    if platform_rules:
        findings.extend(engine.check_platform_declaration(pack, platform_rules))

    findings = engine.sort_findings(findings)
    return LabelingResult(
        asset=asset,
        fields=fields,
        findings=findings,
        duration_ms=int((time.perf_counter() - started) * 1000),
    )


def check_many(paths: Iterable[Path], pack: Pack, *, require_explicit: bool = True) -> list[LabelingResult]:
    return [check_one(p, pack, require_explicit=require_explicit) for p in paths]


def probe_compare(
    downloaded: Path,
    expected_payload: str,
    *,
    platform: str,
    tool_version: str = TOOL_VERSION,
    tested_at: str = "",
) -> tuple[list[PlatformCompatibility], dict[str, str]]:
    """比对回传文件与期望值，产出兼容性矩阵行。

    若回传文件中完全读不到标识，所有字段记为 survived=False，并明确注释为「整体剥离」。
    """
    asset = probe_asset(downloaded)
    readback = read_label(downloaded, asset.kind)
    from .payload import try_parse

    expected = try_parse(expected_payload)
    if expected is None:
        raise PipelineError("期望值不是合法的 AIGC 标识，请检查 manifest")

    actual = {}
    if readback.found:
        parsed = try_parse(readback.payload_text)
        if parsed is not None:
            actual = parsed.as_fields()

    absent_note = "" if readback.found else f"回传文件未读取到任何标识（{readback.note}）"
    rows = compat_mod.survival_verdict(
        expected=expected.as_fields(),
        actual=actual or {"__absent__": ""},
        platform=platform,
        container=asset.container,
        tool_version=tool_version,
        tested_at=tested_at,
        absent_note=absent_note,
    )
    return rows, actual
