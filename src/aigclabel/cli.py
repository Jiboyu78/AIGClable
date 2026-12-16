"""aigclabel CLI。

退出码（方案 §5.1，CI 友好）：
  0 全部合规 / 1 存在 blocker / 2 存在 warn / 3 输入或参数错误 / 4 媒体解析失败

实现取舍：使用 argparse 而非 typer，因为默认安装路径要求「无网可跑、依赖最少」，
argparse 属标准库，避免为 CLI 框架引入额外依赖（方案 §2.2 的同一取舍逻辑）。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

from . import compat as compat_mod
from . import manifest as manifest_mod
from .assets import expand_paths
from .models import LabelingResult, Severity
from .pipeline import (
    TOOL_VERSION,
    PipelineError,
    StampOptions,
    check_many,
    probe_compare,
    stamp_many,
)
from .rules.pack import Pack, RulePackError, available_packs, load_pack, merge_platform

EXIT_OK = 0
EXIT_BLOCKER = 1
EXIT_WARN = 2
EXIT_INPUT = 3
EXIT_PARSE = 4

SEV_ICON = {
    Severity.BLOCKER: "BLOCK",
    Severity.WARN: "WARN ",
    Severity.UNVERIFIABLE: "UNVER",
    Severity.INFO: "INFO ",
}


def _now_iso() -> str:
    return datetime.now(UTC).astimezone().isoformat(timespec="seconds")


class InputError(RuntimeError):
    """参数/规则包错误：统一映射为退出码 3，由 main 兜底。"""


def _pack_from_args(args: argparse.Namespace) -> Pack:
    try:
        pack = load_pack(args.rules)
    except RulePackError as exc:
        raise InputError(f"规则包错误：{exc}") from exc
    for platform in getattr(args, "platform", None) or []:
        try:
            pack = merge_platform(pack, platform)
        except RulePackError as exc:
            raise InputError(f"平台规则错误：{exc}") from exc
    return pack


def _exit_for(severities: list[Severity]) -> int:
    if Severity.BLOCKER in severities:
        return EXIT_BLOCKER
    if Severity.WARN in severities:
        return EXIT_WARN
    return EXIT_OK


# ---------------------------------------------------------------- stamp


def _resolve_aspect(args: argparse.Namespace) -> float | None:
    """把 --for-platform 预设或 --fit-aspect 数值解析为浮点宽高比。"""
    from .explicit.renderer import PLATFORM_ASPECTS

    if getattr(args, "fit_aspect", None):
        try:
            value = float(args.fit_aspect)
        except ValueError as exc:
            raise InputError(f"--fit-aspect 不是数字：{args.fit_aspect!r}") from exc
        if value <= 0:
            raise InputError("--fit-aspect 必须为正数（宽/高）")
        return value
    preset = getattr(args, "for_platform_preset", None)
    if preset:
        if preset not in PLATFORM_ASPECTS:
            raise InputError(f"未知投放预设 {preset!r}；可选：{', '.join(PLATFORM_ASPECTS)}")
        return PLATFORM_ASPECTS[preset]
    return None


def cmd_stamp(args: argparse.Namespace) -> int:
    pack = _pack_from_args(args)
    paths = expand_paths(args.paths)
    if not paths:
        print("没有匹配到任何输入文件", file=sys.stderr)
        return EXIT_INPUT
    if not args.in_place and not args.out:
        print("必须指定 --out DIR 或 --in-place（默认不覆盖原文件）", file=sys.stderr)
        return EXIT_INPUT

    opts = StampOptions(
        producer_code=args.producer_code,
        produced_at=args.produced_at or _now_iso(),
        label=args.label,
        explicit=tuple(x.strip() for x in (args.explicit or "").split(",") if x.strip()),
        out_dir=Path(args.out).expanduser() if args.out else None,
        in_place=bool(args.in_place),
        render_style=args.style,
        font_path=args.font,
        redundant_corner=not args.no_redundant_corner,
        fit_aspect=_resolve_aspect(args),
        fit_mode=args.fit_mode,
    )

    if set(opts.explicit)-{"badge","textbar","video","audio_cue","text_note"}:
        raise InputError("无法识别的显式标识类型")
    if "video" in opts.explicit and opts.in_place:
        raise InputError("视频角标涉及重编码，请用 --out 保留原件")
    if opts.in_place and opts.out_dir:
        raise InputError("--out 与 --in-place 不能同时使用")
    if args.manifest:
        from .writers.text import sidecar_path

        manifest = Path(args.manifest).expanduser().resolve()
        for source in paths:
            dest = opts.out_dir / source.name if opts.out_dir else source
            if manifest in {p.resolve() for p in (source, dest, sidecar_path(dest), sidecar_path(source))}:
                raise InputError("清单路径不能与素材或旁路文件相同")
    results = stamp_many(paths, pack, opts)
    _print_results(results, as_json=args.format == "json")

    if args.manifest:
        data = manifest_mod.build_manifest(
            results,
            pack_id=pack.id,
            pack_version=pack.version,
            platform=",".join(args.platform or []) or None,
            tool_version=TOOL_VERSION,
            producer_code=args.producer_code,
            generated_at=_now_iso(),
        )
        path = manifest_mod.write_manifest(Path(args.manifest).expanduser(), data)
        print(f"\nmanifest 已写入：{path}", file=sys.stderr)

    code = _exit_for([f.severity for r in results for f in r.findings])
    if code == EXIT_OK and any(r.output_path is None or (opts.explicit and not r.explicit.rendered) for r in results):
        return EXIT_WARN
    return code


# ---------------------------------------------------------------- check


def cmd_check(args: argparse.Namespace) -> int:
    pack = _pack_from_args(args)
    paths = expand_paths(args.paths)
    if not paths:
        print("没有匹配到任何输入文件", file=sys.stderr)
        return EXIT_INPUT

    results = check_many(paths, pack, require_explicit=not args.no_explicit)
    _print_results(results, as_json=args.format == "json")

    if args.fail_on:
        level = args.fail_on.lower()
        sevs = [f.severity for r in results for f in r.findings]
        if level == "blocker" and Severity.BLOCKER in sevs:
            return EXIT_BLOCKER
        if level == "warn" and (Severity.BLOCKER in sevs or Severity.WARN in sevs):
            return EXIT_BLOCKER
        return EXIT_OK
    return _exit_for([f.severity for r in results for f in r.findings])


# ---------------------------------------------------------------- inspect


def cmd_inspect(args: argparse.Namespace) -> int:
    from .assets import probe_asset
    from .writers import read_label

    path = Path(args.path).expanduser()
    if not path.is_file():
        print(f"文件不存在：{path}", file=sys.stderr)
        return EXIT_INPUT
    asset = probe_asset(path)
    got = read_label(path, asset.kind)

    if args.format == "json":
        payload = {
            "path": str(path),
            "kind": asset.kind.value,
            "container": asset.container,
            "found": got.found,
            "container_location": got.container,
            "note": got.note,
            "payload": got.payload_text,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return EXIT_OK if got.found else EXIT_PARSE

    print(f"文件      : {path}")
    print(f"类型/容器 : {asset.kind.value} / {asset.container}  ({asset.size} bytes)")
    print(f"内容哈希  : {asset.sha256}")
    if not got.found:
        print(f"隐式标识  : 未找到 —— {got.note}")
        return EXIT_PARSE
    print(f"隐式标识  : 已找到 @ {got.container}")
    from .payload import try_parse

    parsed = try_parse(got.payload_text)
    if parsed is None:
        print(f"  原始值  : {got.payload_text[:200]}")
        print("  ⚠ 但不符合附录 E 的 JSON 结构")
        return EXIT_PARSE
    for key, value in parsed.as_fields().items():
        print(f"  {key:<18} = {value}")
    return EXIT_OK


# ---------------------------------------------------------------- rules


def cmd_rules(args: argparse.Namespace) -> int:
    if args.action == "list":
        if args.format == "json":
            print(json.dumps(available_packs(), ensure_ascii=False, indent=2))
            return EXIT_OK
        print("内置规则包：")
        for name in available_packs():
            print(f"  - {name}")
        return EXIT_OK

    if args.action in ("show", "validate"):
        target = args.name or args.rules
        if not target:
            print("需要提供规则包名称或路径", file=sys.stderr)
            return EXIT_INPUT
        try:
            pack = load_pack(target)
        except RulePackError as exc:
            print(f"校验失败：{exc}", file=sys.stderr)
            return EXIT_INPUT
        if args.action == "validate":
            print(f"✓ 规则包 {pack.id} v{pack.version} 校验通过（{len(pack.fields)} 个字段规则）")
            return EXIT_OK
        if args.format == "json":
            print(
                json.dumps(
                    {
                        "id": pack.id,
                        "standard": pack.standard,
                        "version": pack.version,
                        "effective_date": pack.effective_date,
                        "fields": [
                            {
                                "key": f.key,
                                "clause": f.clause,
                                "required": f.required,
                                "severity": f.severity.value,
                                "kinds": [k.value for k in f.kinds],
                                "pattern": f.pattern,
                                "const": f.const,
                                "source": f.source,
                            }
                            for f in pack.fields
                        ],
                        "explicit": {
                            "min_height_ratio": pack.explicit.min_height_ratio,
                            "contrast_min": pack.explicit.contrast_min,
                            "min_duration_s": pack.explicit.min_duration_s,
                            "require_start_frame": pack.explicit.require_start_frame,
                        },
                        "platforms": list(pack.platforms),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return EXIT_OK

        print(f"规则包 : {pack.id}  v{pack.version}")
        print(f"标准   : {pack.standard}  （生效 {pack.effective_date}）")
        print()
        print(f"{'字段':<20}{'条款':<28}{'级别':<10}说明")
        for f in pack.fields:
            kinds = ",".join(k.value for k in f.kinds)
            print(f"{f.key:<20}{f.clause[:26]:<28}{f.severity.value:<10}{f.description[:44]}")
            print(f"{'':<20}{'':<28}{'':<10}适用：{kinds}")
        e = pack.explicit
        print()
        print("显式标识要求：")
        if e.clause:
            print(f"  依据条款：{e.clause}")
        if e.text_any_groups:
            groups = " / ".join("|".join(g) for g in e.text_any_groups)
            print(f"  文案必备要素：{groups}")
        print(f"  文字高度 >= 最短边 {e.min_height_ratio:.0%}；对比度 >= {e.contrast_min}:1")
        print(f"  允许位置：{'/'.join(e.positions) or '边或角'}")
        if e.require_start_frame:
            print(f"  视频：起始画面 + 持续 >= {e.min_duration_s:.0f}s")
        if pack.platforms:
            print()
            print("平台扩展：")
            for pid, ov in pack.platforms.items():
                print(f"  [{pid}] {ov.label} —— 字段 {len(ov.fields)} 项，人工步骤 {len(ov.declaration_steps)} 步")
                for step in ov.declaration_steps:
                    print(f"      · {step}")
        return EXIT_OK

    print(f"未知子命令：{args.action}", file=sys.stderr)
    return EXIT_INPUT


# ---------------------------------------------------------------- probe


def cmd_probe(args: argparse.Namespace) -> int:
    downloaded = Path(args.file).expanduser()
    if not downloaded.is_file():
        print(f"回传文件不存在：{downloaded}", file=sys.stderr)
        return EXIT_INPUT

    expected_payload = ""
    if args.expect:
        data = manifest_mod.read_manifest(Path(args.expect).expanduser())
        from .assets import probe_asset

        asset = probe_asset(downloaded)
        entry = manifest_mod.find_entry(data, sha256=asset.sha256)
        if entry is None:
            # 回传文件哈希必然变化，退化为按文件名匹配
            entry = manifest_mod.find_entry(data, path=str(downloaded)) or _match_by_name(data, downloaded.name)
        if entry is None:
            print(
                "无法在 manifest 中找到对应条目。请用 --expect-payload 直接提供原始标识字符串。",
                file=sys.stderr,
            )
            return EXIT_INPUT
        expected_payload = _payload_from_entry(entry)
    if args.expect_payload:
        expected_payload = args.expect_payload
    if not expected_payload:
        print("需要 --expect <manifest.json> 或 --expect-payload <原始标识>", file=sys.stderr)
        return EXIT_INPUT

    rows, _actual = probe_compare(
        downloaded,
        expected_payload,
        platform=args.platform,
        tool_version=TOOL_VERSION,
        tested_at=args.tested_at or _now_iso()[:10],
    )
    stripped = [r for r in rows if not r.survived]
    print(f"平台     : {args.platform}")
    print(f"回传文件 : {downloaded}  ({downloaded.stat().st_size} bytes)")
    print(f"字段存活 : {len(rows) - len(stripped)}/{len(rows)}")
    for row in rows:
        mark = "✓" if row.survived else "✗"
        print(f"  {mark} {row.field:<20} {row.note}")
    if not rows:
        print("\n结论：manifest 中没有可比对的非空字段，本次未产出任何可用结论。")
    elif stripped:
        names = "、".join(r.field for r in stripped)
        print(f"\n结论：{len(stripped)} 个字段被剥离或改写（{names}）→ 该平台不能只依赖元数据标识")
        print("      对策：必须同时渲染显式标识（平台无法剥离像素内的文字）")
    else:
        print(f"\n结论：{len(rows)} 个字段全部存活，元数据标识在该平台有效")
    if args.record:
        path = compat_mod.record(Path(args.record).expanduser(), rows)
        print(f"\n已记录到兼容性矩阵：{path}")
    return EXIT_OK if not stripped else EXIT_WARN


def _match_by_name(data: dict[str, object], name: str) -> dict[str, object] | None:
    entries = data.get("entries")
    if not isinstance(entries, list):
        return None
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if Path(str(entry.get("source_path", ""))).name == name:
            return entry
    return None


def _payload_from_entry(entry: dict[str, object]) -> str:
    from .payload import build_payload, dumps

    fields = entry.get("fields") or {}
    if isinstance(fields, dict) and fields.get("ProduceID"):
        return dumps(
            build_payload(
                label=str(fields.get("Label", "1")),
                content_producer=str(fields.get("ContentProducer", "")),
                produce_id=str(fields["ProduceID"]),
                content_propagator=str(fields.get("ContentPropagator", "")),
                propagate_id=str(fields.get("PropagateID", "")),
                reserved_code1=str(fields.get("ReservedCode1", "")) or None,
                reserved_code2=str(fields.get("ReservedCode2", "")),
            )
        )
    return ""


# ---------------------------------------------------------------- compat


def cmd_compat(args: argparse.Namespace) -> int:
    path = Path(args.matrix).expanduser()
    if args.action == "export":
        rows = compat_mod.query(path, platform=args.platform)
        if not rows:
            print("矩阵为空（尚未有实测记录）", file=sys.stderr)
            return EXIT_INPUT
        out = Path(args.out).expanduser() if args.out else None
        text = json.dumps(rows, ensure_ascii=False, indent=2) if args.format == "json" else _to_csv(rows)
        if out:
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(text + "\n", encoding="utf-8")
            print(f"已导出 {len(rows)} 行 → {out}")
        else:
            print(text)
        return EXIT_OK

    rows = compat_mod.query(path, platform=args.platform)
    if not rows:
        print("矩阵为空。运行 aigclabel probe --record 记录第一条实测数据。", file=sys.stderr)
        return EXIT_INPUT
    stats = compat_mod.summary(path)
    print(f"{'平台':<16}{'存活':>6}{'剥离':>6}{'合计':>6}")
    for plat, s in sorted(stats.items()):
        print(f"{plat:<16}{s['survived']:>6}{s['stripped']:>6}{s['total']:>6}")
    print()
    print(f"{'平台':<14}{'容器':<10}{'字段':<20}{'存活':<6}备注")
    for row in rows:
        print(
            f"{row['platform']:<14}{row['container']:<10}{row['field']:<20}"
            f"{row['survived']:<6}{row['note']}"
        )
    return EXIT_OK


def _to_csv(rows: list[dict[str, str]]) -> str:
    import csv
    import io

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=compat_mod.FIELDS)
    writer.writeheader()
    writer.writerows(rows)
    return buf.getvalue().rstrip("\n")


# ---------------------------------------------------------------- 输出


def _print_results(results: list[LabelingResult], *, as_json: bool) -> None:
    if as_json:
        print(
            json.dumps(
                [
                    {
                        "path": str(r.asset.path),
                        "kind": r.asset.kind.value,
                        "container": r.asset.container,
                        "output": str(r.output_path) if r.output_path else None,
                        "status": r.status.value,
                        "fields": {f.key: f.value for f in r.fields},
                        "explicit": r.explicit.as_dict(),
                        "findings": [f.as_dict() for f in r.findings],
                        "duration_ms": r.duration_ms,
                    }
                    for r in results
                ],
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    for r in results:
        status = {"compliant": "✓ 合规", "partial": "△ 部分合规", "non_compliant": "✗ 不合规"}[r.status.value]
        print(f"\n{status}  {r.asset.path.name}  [{r.asset.kind.value}/{r.asset.container}]  {r.duration_ms}ms")
        if r.output_path:
            print(f"   输出：{r.output_path}")
        if r.fields:
            print(f"   ProduceID：{next((f.value for f in r.fields if f.key == 'ProduceID'), '-')}")
        if r.explicit.rendered:
            e = r.explicit
            print(
                f"   显式标识：{e.kind} 「{e.text}」 字高 {e.text_height_ratio:.1%}  "
                f"对比度 {e.contrast_ratio:.1f}:1  位置 {e.position}"
                if e.text_height_ratio and e.contrast_ratio
                else f"   显式标识：{e.kind}"
            )
        for f in r.findings:
            print(f"   [{SEV_ICON[f.severity]}] {f.clause} · {f.field}")
            print(f"      {f.message}")
            if f.expected or f.actual:
                print(f"      期望：{f.expected or '-'}   实际：{f.actual or '-'}")
            if f.fix_hint:
                print(f"      修复：{f.fix_hint}")

    total = len(results)
    compliant = sum(1 for r in results if r.status.value == "compliant")
    blockers = sum(1 for r in results for f in r.findings if f.severity is Severity.BLOCKER)
    unver = sum(1 for r in results for f in r.findings if f.severity is Severity.UNVERIFIABLE)
    print(f"\n合计 {total} 个素材：合规 {compliant}，blocker {blockers} 项，无法判定 {unver} 项")


# ---------------------------------------------------------------- parser


def cmd_verify(args: argparse.Namespace) -> int:
    manifest = Path(args.manifest).expanduser()
    root = Path(args.root).expanduser() if args.root else manifest.parent
    rows = manifest_mod.verify_bundle(manifest, root)
    if args.format == "json":
        print(json.dumps(rows, ensure_ascii=False))
    else:
        for row in rows:
            print(row["file"], "OK" if row["ok"] else row["issues"])
    return EXIT_OK if all(row["ok"] for row in rows) else EXIT_BLOCKER


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="aigclabel",
        description="AIGC 内容标识合规工具链（GB 45438-2025 / 《人工智能生成合成内容标识办法》）",
        epilog="只做标识写入与合规自检，不提供任何移除、篡改标识的能力。",
    )
    parser.add_argument("--version", action="version", version=f"aigclabel {TOOL_VERSION}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("verify", help="离线验收交付包中的成品、嵌入标识与文本旁路文件")
    p.add_argument("manifest")
    p.add_argument("--root", help="交付目录，默认取清单所在目录")
    p.add_argument("--format", choices=["text", "json"], default="text")
    p.set_defaults(func=cmd_verify)

    # stamp
    p = sub.add_parser("stamp", help="写入隐式标识（可选渲染显式标识）")
    p.add_argument("paths", nargs="+", help="文件、目录或通配符")
    p.add_argument("--producer-code", required=True, help="生成合成服务提供者名称或编码（不编造）")
    p.add_argument("--label", default="1", choices=["1", "2", "3"], help="1=属于 2=可能为 3=疑似为")
    p.add_argument("--explicit", default="", help="显式标识形式，逗号分隔：badge,textbar,video（视频会重编码）")
    p.add_argument("--style", default="badge", choices=["badge", "textbar"], help="显式标识样式")
    p.add_argument("--font", default=None, help="中文字体路径（缺省会探测系统字体）")
    p.add_argument("--no-redundant-corner", action="store_true", help="关闭对角冗余角标（降低抗裁切存活率）")
    p.add_argument(
        "--for-platform",
        dest="for_platform_preset",
        default=None,
        help="按平台投放比例预设画面：xiaohongshu-3:4 / xiaohongshu-1:1 / wechat-cover / wechat-16:9",
    )
    p.add_argument("--fit-aspect", default=None, help="自定义目标宽高比，如 0.75（宽/高）")
    p.add_argument(
        "--fit-mode",
        default="pad",
        choices=["pad", "crop"],
        help="比例调整方式：pad 保留全部内容（推荐）；crop 居中裁切",
    )
    p.add_argument("--out", default=None, help="输出目录（与 --in-place 二选一）")
    p.add_argument("--in-place", action="store_true", help="就地修改（危险）")
    p.add_argument("--produced-at", default=None, help="内容生成时间（ISO 8601）；默认取当前时钟")
    p.add_argument("--rules", default="gb45438-2025", help="规则包名或 YAML 路径")
    p.add_argument("--platform", action="append", default=[], help="叠加平台规则：xiaohongshu / wechat")
    p.add_argument("--manifest", default=None, help="manifest.json 输出路径")
    p.add_argument("--format", default="text", choices=["text", "json"])
    p.set_defaults(func=cmd_stamp)

    # check
    p = sub.add_parser("check", help="合规自检（只校验元数据，不反推画面标识）")
    p.add_argument("paths", nargs="+")
    p.add_argument("--rules", default="gb45438-2025")
    p.add_argument("--platform", action="append", default=[])
    p.add_argument("--no-explicit", action="store_true", help="不提示显式标识未校验")
    p.add_argument("--fail-on", default=None, choices=["blocker", "warn"], help="CI 用：达到该级别返回非零")
    p.add_argument("--format", default="text", choices=["text", "json"])
    p.set_defaults(func=cmd_check)

    # inspect
    p = sub.add_parser("inspect", help="查看已嵌入的隐式标识")
    p.add_argument("path")
    p.add_argument("--format", default="text", choices=["text", "json"])
    p.set_defaults(func=cmd_inspect)

    # probe
    p = sub.add_parser("probe", help="发布后回传文件的标识存活验证")
    p.add_argument("--platform", required=True, help="目标平台标识，如 xiaohongshu / wechat")
    p.add_argument("--file", required=True, help="平台下载回来的文件")
    p.add_argument("--expect", default=None, help="当初的 manifest.json")
    p.add_argument("--expect-payload", default=None, help="直接提供原始标识字符串")
    p.add_argument("--record", default=None, help="写入兼容性矩阵 CSV（只记录实测）")
    p.add_argument("--tested-at", default=None, help="实测日期 YYYY-MM-DD")
    p.set_defaults(func=cmd_probe)

    # rules
    p = sub.add_parser("rules", help="规则包管理")
    p.add_argument("action", choices=["list", "show", "validate"])
    p.add_argument("name", nargs="?", default=None)
    p.add_argument("--rules", default="gb45438-2025")
    p.add_argument("--format", default="text", choices=["text", "json"])
    p.set_defaults(func=cmd_rules)

    # compat
    p = sub.add_parser("compat", help="平台兼容性矩阵查询与导出")
    p.add_argument("action", choices=["show", "export"])
    p.add_argument("--matrix", default="data/platform-matrix.csv")
    p.add_argument("--platform", default=None)
    p.add_argument("--format", default="text", choices=["text", "json", "csv"])
    p.add_argument("--out", default=None)
    p.set_defaults(func=cmd_compat)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except InputError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_INPUT
    except PipelineError as exc:
        print(f"执行失败：{exc}", file=sys.stderr)
        return EXIT_INPUT
    except (OSError, ValueError) as exc:
        print(f"文件错误：{exc}", file=sys.stderr)
        return EXIT_INPUT
    except KeyboardInterrupt:
        return EXIT_INPUT


if __name__ == "__main__":
    raise SystemExit(main())
