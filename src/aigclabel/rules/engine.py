"""规则求值引擎。

求值顺序（方案 §3.2）：
加载规则包 → 按 media_kind 过滤 → 逐字段检查存在性/取值/容器 → 显式标识指标 → 汇总排序

三条纪律：
1. 「读不到」不等于「不存在」。若读取本身失败，产出 UNVERIFIABLE，绝不产出 blocker。
2. 判定只依赖入参（字段、实测指标）与规则包，不读时钟、不联网。
3. 每个 blocker 必须给出可执行的 fix_hint，否则等于把问题丢回给用户。
"""

from __future__ import annotations

import re

from ..models import SEVERITY_ORDER, ComplianceFinding, ExplicitMark, MediaKind, Severity
from .pack import ExplicitRule, FieldRule, Pack


def evaluate_fields(
    fields: dict[str, str],
    pack: Pack,
    kind: MediaKind,
    *,
    containers: dict[str, str] | None = None,
) -> list[ComplianceFinding]:
    findings: list[ComplianceFinding] = []
    containers = containers or {}

    for rule in pack.fields_for(kind):
        if rule.source == "platform":
            # 平台流程项由下面的 check_platform_declaration 单独处理
            continue
        value = fields.get(rule.key)
        present = value is not None and value != ""

        if not present:
            if rule.required:
                findings.append(
                    ComplianceFinding(
                        severity=rule.severity,
                        clause=rule.clause,
                        field=rule.key,
                        message=f"缺少必填隐式标识字段 {rule.key}（{rule.description}）",
                        expected=_expectation_text(rule),
                        actual=None,
                        fix_hint=_fix_hint(rule),
                    )
                )
            continue

        findings.extend(_value_findings(rule, value or "", containers.get(rule.key, "")))

    return findings


def _expectation_text(rule: FieldRule) -> str:
    if rule.const is not None:
        return f'固定取值 "{rule.const}"'
    if rule.pattern:
        return f"匹配正则 {rule.pattern}"
    if rule.enum:
        return "取值属于 " + "/".join(rule.enum)
    return "非空字符串"


def _fix_hint(rule: FieldRule) -> str:
    if rule.key == "ContentProducer":
        return "运行 aigclabel stamp --producer-code \"<你的主体名称或编码>\"；中文名称可直接使用，该值不允许由工具编造"
    if rule.key == "Label":
        return '运行 aigclabel stamp（默认写入 Label="1"，表示「属于 AI 生成合成内容」）'
    if rule.key in ("ProduceID", "ProduceTime"):
        return "运行 aigclabel stamp，工具会按内容哈希确定性派生该编号"
    return f"运行 aigclabel stamp 补齐 {rule.key}"


def _value_findings(rule: FieldRule, value: str, container: str) -> list[ComplianceFinding]:
    out: list[ComplianceFinding] = []

    if rule.const is not None and value != rule.const:
        out.append(
            ComplianceFinding(
                severity=rule.severity,
                clause=rule.clause,
                field=rule.key,
                message=f"{rule.key} 取值与规定不符",
                expected=rule.const,
                actual=value,
                fix_hint=f'把 {rule.key} 改为 "{rule.const}"（1=属于AI生成，2=可能为，3=疑似为）',
            )
        )

    if rule.enum and value not in rule.enum:
        out.append(
            ComplianceFinding(
                severity=rule.severity,
                clause=rule.clause,
                field=rule.key,
                message=f"{rule.key} 取值不在允许集合内",
                expected="/".join(rule.enum),
                actual=value,
                fix_hint=f"改为 {rule.enum[0]!r} 之一；创作者自主发布 AI 内容应为 \"1\"",
            )
        )

    if rule.pattern and not re.match(rule.pattern, value):
        out.append(
            ComplianceFinding(
                severity=rule.severity,
                clause=rule.clause,
                field=rule.key,
                message=f"{rule.key} 格式不符合要求",
                expected=rule.pattern,
                actual=value,
                fix_hint=_fix_hint(rule),
            )
        )

    if rule.max_length is not None and len(value) > rule.max_length:
        out.append(
            ComplianceFinding(
                severity=rule.severity,
                clause=rule.clause,
                field=rule.key,
                message=f"{rule.key} 超长（{len(value)} > {rule.max_length}）",
                expected=f"长度 <= {rule.max_length}",
                actual=str(len(value)),
                fix_hint="缩短该字段值，或改用主体编码代替完整名称",
            )
        )

    # 容器检查：字段写在了非约定位置（README 中的「平台不读」问题）
    expected_container = rule.container_map
    if expected_container and container:
        allowed = tuple(expected_container.values())
        if not any(part.split(":")[-1] in container or container in part for part in allowed):
            out.append(
                ComplianceFinding(
                    severity=Severity.WARN,
                    clause="兼容性（工程约定）",
                    field=rule.key,
                    message=f"{rule.key} 落盘位置 {container} 不在推荐容器内，部分平台可能读不到",
                    expected="; ".join(allowed),
                    actual=container,
                    fix_hint="重新运行 aigclabel stamp（工具会写入推荐容器位置）",
                )
            )

    return out


def evaluate_explicit(
    mark: ExplicitMark,
    rule: ExplicitRule,
    kind: MediaKind,
    *,
    required: bool = True,
) -> list[ComplianceFinding]:
    """求值显式标识。未渲染时按 required 决定 severity，绝不静默通过。"""
    if mark.is_none:
        if not required:
            return [
                ComplianceFinding(
                    severity=Severity.INFO,
                    clause=rule.clause or "5.2/5.4",
                    field="ExplicitMark",
                    message="未渲染显式标识（本次运行未启用 --explicit）",
                    fix_hint="如该内容将发布到内容平台，需追加 --explicit badge,textbar",
                )
            ]
        return [
            ComplianceFinding(
                severity=Severity.BLOCKER,
                clause=rule.clause or "5.2/5.4",
                field="ExplicitMark",
                message="缺少显式标识：内容平台发布场景下必须让用户可明显感知",
                expected="画面边角出现含「人工智能/AI」+「生成/合成」的文字提示",
                actual="未检测到任何显式标识",
                fix_hint="运行 aigclabel stamp --explicit badge,textbar",
            )
        ]

    out: list[ComplianceFinding] = []

    # 文本与音频各有独立的国标要求，不能套用图片的「字高/对比度/边距」指标。
    if kind is MediaKind.TEXT:
        return _evaluate_text_explicit(mark, rule)
    if kind is MediaKind.AUDIO:
        return _evaluate_audio_explicit(mark, rule)

    # 文案双要素（5.2 b / 5.4 b）
    for group in rule.text_any_groups:
        if not any(token in mark.text for token in group):
            out.append(
                ComplianceFinding(
                    severity=Severity.BLOCKER,
                    clause="5.2 b) / 5.4 b)",
                    field="ExplicitMark.text",
                    message=f'显式标识文案缺少必备要素，需含 {" 或 ".join(group)}',
                    expected="同时包含人工智能要素与生成合成要素",
                    actual=mark.text,
                    fix_hint='改用默认文案「人工智能生成合成」或「AI 生成」',
                )
            )

    # 文字高度（5.2 e / 5.4 f）
    if mark.text_height_ratio is None:
        out.append(
            ComplianceFinding(
                severity=Severity.UNVERIFIABLE,
                clause="5.2 e)",
                field="ExplicitMark.text_height_ratio",
                message="无法测量显式标识文字高度",
                fix_hint="对该素材人工目视核对文字高度是否达到最短边 5%",
            )
        )
    elif mark.text_height_ratio < rule.min_height_ratio:
        out.append(
            ComplianceFinding(
                severity=Severity.BLOCKER,
                clause="5.2 e) / 5.4 f)",
                field="ExplicitMark.text_height_ratio",
                message="显式标识文字高度不足画面最短边的 5%",
                expected=f">= {rule.min_height_ratio:.1%}",
                actual=f"{mark.text_height_ratio:.2%}",
                fix_hint="放大字号，或减少文案字数；工具会在 --explicit badge 下自动校正字号",
            )
        )

    # 位置（5.2 c / 5.4 d）
    if rule.allowed_regions and mark.region and mark.region not in rule.allowed_regions:
        out.append(
            ComplianceFinding(
                severity=Severity.BLOCKER,
                clause="5.2 c) / 5.4 d)",
                field="ExplicitMark.region",
                message="显式标识不在画面的边或角",
                expected="/".join(rule.allowed_regions),
                actual=mark.region,
                fix_hint="把标识移到画面四角之一（工具默认 bottom-right，并在对角补冗余角标）",
            )
        )

    # 对比度（5.2 d「字型清晰可辨」的可测代理）
    if mark.contrast_ratio is not None and mark.contrast_ratio < rule.contrast_min:
        out.append(
            ComplianceFinding(
                severity=Severity.WARN,
                clause="5.2 d) 字型清晰可辨",
                field="ExplicitMark.contrast_ratio",
                message="显式标识与背景对比度偏低，可能被判为不清晰",
                expected=f">= {rule.contrast_min}:1",
                actual=f"{mark.contrast_ratio:.1f}:1",
                fix_hint="工具会自动加深底色；若已用自定义样式，请提高文字与底色明度差",
            )
        )

    # 安全边距（工程加固项，非国标硬性要求）
    if mark.margin_ratio is not None and 0 < mark.margin_ratio < rule.safe_margin_ratio:
        out.append(
            ComplianceFinding(
                severity=Severity.WARN,
                clause="抗裁切（工程加固）",
                field="ExplicitMark.margin_ratio",
                message="标识距边缘过近，平台居中裁切后可能被裁掉",
                expected=f">= {rule.safe_margin_ratio:.1%} 最短边",
                actual=f"{mark.margin_ratio:.1%}",
                fix_hint="使用默认 margin（6%），并保留 --explicit badge 的对角冗余角标",
            )
        )

    # 视频专有：起始画面 + 持续时长
    if kind is MediaKind.VIDEO:
        if rule.require_start_frame and mark.start_frame is False:
            out.append(
                ComplianceFinding(
                    severity=Severity.BLOCKER,
                    clause="5.4 c)",
                    field="ExplicitMark.start_frame",
                    message="视频显式标识未出现在起始画面",
                    expected="起始画面即出现",
                    actual="仅在非起始画面出现",
                    fix_hint="用 --explicit video 渲染首帧标识",
                )
            )
        if mark.start_frame is None and rule.require_start_frame:
            out.append(
                ComplianceFinding(
                    severity=Severity.UNVERIFIABLE,
                    clause="5.4 c)",
                    field="ExplicitMark.start_frame",
                    message="未能验证视频标识是否位于起始画面",
                    fix_hint="人工检查首帧；本机未安装 ffmpeg 时无法自动抽帧验证",
                )
            )
        if rule.min_duration_s > 0:
            if mark.duration_s is None:
                out.append(
                    ComplianceFinding(
                        severity=Severity.UNVERIFIABLE,
                        clause="5.4 g)",
                        field="ExplicitMark.duration_s",
                        message="未能验证视频标识持续时长",
                        expected=f">= {rule.min_duration_s}s",
                        fix_hint="人工播放首 2 秒确认标识持续可见",
                    )
                )
            elif mark.duration_s < rule.min_duration_s:
                out.append(
                    ComplianceFinding(
                        severity=Severity.BLOCKER,
                        clause="5.4 g)",
                        field="ExplicitMark.duration_s",
                        message="视频显式标识持续时间不足 2 秒",
                        expected=f">= {rule.min_duration_s}s",
                        actual=f"{mark.duration_s}s",
                        fix_hint="延长标识显示时长至 2s 以上",
                    )
                )

    return out


def _evaluate_text_explicit(mark: ExplicitMark, rule: ExplicitRule) -> list[ComplianceFinding]:
    """文本显式标识（GB 45438-2025 §5.1）。

    适用：文字/角标形式、双要素、位于起始/末尾/中间。
    不适用：图片的字高、对比度、边距指标——文本没有画面。
    """
    out: list[ComplianceFinding] = []

    # §5.1 b)：文字形式应同时包含「人工智能/AI」+「生成/合成」
    for group in rule.text_any_groups:
        if not any(token in mark.text for token in group):
            out.append(
                ComplianceFinding(
                    severity=Severity.BLOCKER,
                    clause="5.1 b)",
                    field="ExplicitMark.text",
                    message=f'文本显式标识缺少必备要素，需含 {" 或 ".join(group)}',
                    expected="同时包含人工智能要素与生成合成要素",
                    actual=mark.text,
                    fix_hint='改用默认文案「本内容由人工智能（AI）生成」',
                )
            )

    # §5.1 d)：位置应为起始 / 末尾 / 中间
    if mark.position not in ("start", "end", "middle"):
        out.append(
            ComplianceFinding(
                severity=Severity.BLOCKER,
                clause="5.1 d)",
                field="ExplicitMark.position",
                message="文本显式标识不在起始、末尾或中间适当位置",
                expected="start / end / middle",
                actual=mark.position or "未记录",
                fix_hint="工具默认插入在文本起始位置",
            )
        )
    return out


def _evaluate_audio_explicit(mark: ExplicitMark, rule: ExplicitRule) -> list[ComplianceFinding]:
    """音频显式标识（GB 45438-2025 §5.3）。

    两种形式：语音标识（需含双要素）或节奏标识（「短长 短短」= AI 摩斯码）。
    本工具实现的是节奏标识，无 TTS 依赖。
    """
    out: list[ComplianceFinding] = []

    if mark.kind == "audio_cue":
        # §5.3 b)：节奏必须为「短长 短短」。节奏由工具构造，但必须把依据写进 note，
        # 否则无法区分「按国标生成的节奏」和「随手加的一段音」。
        if "短长" not in mark.note or "短短" not in mark.note:
            out.append(
                ComplianceFinding(
                    severity=Severity.UNVERIFIABLE,
                    clause="5.3 b)",
                    field="ExplicitMark.note",
                    message="节奏标识未记录节奏模式，无法核验是否符合「短长 短短」",
                    fix_hint="使用工具内置的 audio_cue 生成器",
                )
            )
        # §5.3 c)/d)：位于起始 / 末尾 / 中间适当位置
        if mark.position not in ("start", "end", "middle"):
            out.append(
                ComplianceFinding(
                    severity=Severity.BLOCKER,
                    clause="5.3 d)",
                    field="ExplicitMark.position",
                    message="音频显式标识不在起始、末尾或中间适当位置",
                    expected="start / end / middle",
                    actual=mark.position or "未记录",
                    fix_hint="工具默认把节奏提示嵌入起始位置",
                )
            )
        # 提示时长必须可测量；测不到就如实说无法判定
        if mark.duration_s is None:
            out.append(
                ComplianceFinding(
                    severity=Severity.UNVERIFIABLE,
                    clause="5.3",
                    field="ExplicitMark.duration_s",
                    message="未能测量节奏提示时长",
                    fix_hint="人工播放确认提示可辨",
                )
            )
        return out

    # 语音标识（外部 TTS 生成）：按文字要素核验
    for group in rule.text_any_groups:
        if not any(token in mark.text for token in group):
            out.append(
                ComplianceFinding(
                    severity=Severity.UNVERIFIABLE,
                    clause="5.3 b)",
                    field="ExplicitMark.text",
                    message=f"语音提示文案缺少必备要素（需含 {' 或 '.join(group)}），且无法从音频反推语音内容",
                    expected="语音提示同时包含人工智能要素与生成合成要素",
                    actual=mark.text or "未记录",
                    fix_hint="用任意 TTS 生成「本音频由人工智能生成合成」并拼接在起始位置",
                )
            )
    return out


def check_platform_declaration(pack: Pack, platform_fields: list[FieldRule]) -> list[ComplianceFinding]:
    """平台「主动声明」类要求：工具不能代办，只能产出待人工确认项。

    这类项如果不输出，用户会误以为「文件打好标就万事大吉」——
    这正是小红书/微信场景下最常见的失败方式。
    """
    out: list[ComplianceFinding] = []

    for rule in platform_fields:
        out.append(
            ComplianceFinding(
                severity=rule.severity,
                clause=rule.clause,
                field=rule.key,
                message=rule.description.strip().splitlines()[0],
                expected="发布时在平台内完成主动声明",
                actual="无法由文件元数据自动完成（需人工操作）",
                fix_hint=f"运行 aigclabel rules show {pack.id}，末尾会列出该平台的人工核对清单",
            )
        )
    return out


def sort_findings(findings: list[ComplianceFinding]) -> list[ComplianceFinding]:
    return sorted(findings, key=lambda f: (SEVERITY_ORDER[f.severity], f.clause, f.field))
