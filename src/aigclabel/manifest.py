"""manifest.json 读写：让每一次判定都可回溯到规则版本与输入哈希。"""

from __future__ import annotations

import json
from pathlib import Path

from .assets import probe_asset, sha256_file
from .models import LabelingResult, ManifestEntry
from .writers import read_label
from .writers.text import sidecar_path

MANIFEST_VERSION = "1"


def build_manifest(
    results: list[LabelingResult],
    *,
    pack_id: str,
    pack_version: str,
    platform: str | None,
    tool_version: str,
    producer_code: str,
    generated_at: str,
) -> dict[str, object]:
    entries = []
    for r in results:
        fields = {f.key: f.value for f in r.fields}
        entry = ManifestEntry(
            asset_sha256=r.asset.sha256,
            source_path=str(r.asset.path),
            output_path=str(r.output_path) if r.output_path else None,
            kind=r.asset.kind.value,
            container=r.asset.container,
            fields=fields,
            explicit_kind=r.explicit.kind,
            status=r.status.value,
            findings=[f.as_dict() for f in r.findings],
            produce_id=fields.get("ProduceID", ""),
            duration_ms=r.duration_ms,
        )
        row = entry.as_dict()
        if r.output_path:
            row["output_sha256"] = sha256_file(r.output_path)
            row["payload"] = r.payload
            sidecar = sidecar_path(r.output_path)
            if r.asset.kind.value == "text" and sidecar.is_file():
                row["sidecar_sha256"] = sha256_file(sidecar)
        entries.append(row)

    return {
        "manifest_version": MANIFEST_VERSION,
        "tool_version": tool_version,
        "generated_at": generated_at,
        "rules": {"pack": pack_id, "version": pack_version, "platform": platform},
        "producer_code": producer_code,
        "summary": {
            "total": len(results),
            "compliant": sum(1 for r in results if r.status.value == "compliant"),
            "partial": sum(1 for r in results if r.status.value == "partial"),
            "non_compliant": sum(1 for r in results if r.status.value == "non_compliant"),
        },
        "entries": entries,
    }


def write_manifest(path: Path, data: dict[str, object]) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def read_manifest(path: Path) -> dict[str, object]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or "entries" not in data:
        raise ValueError(f"{path} 不是合法的 aigclabel manifest")
    return data


def find_entry(data: dict[str, object], *, sha256: str | None = None, path: str | None = None) -> dict[str, object] | None:
    entries = data.get("entries") or []
    if not isinstance(entries, list):
        return None
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if sha256 and sha256 in (entry.get("asset_sha256"), entry.get("output_sha256")):
            return entry
        if path and entry.get("source_path") == path:
            return entry
    return None


def verify_bundle(manifest: Path, root: Path) -> list[dict[str, object]]:
    """Use only leaf names under the supplied directory. Never follow symlinks."""
    entries = read_manifest(manifest)["entries"]
    if not isinstance(entries, list) or not entries or not root.is_dir():
        raise ValueError("清单为空或交付目录不存在")
    rows: list[dict[str, object]] = []
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("清单条目格式错误")  # noqa: TRY004
        name = Path(str(entry.get("output_path") or "")).name
        issues: list[str] = []
        target = root / name
        sidecar = sidecar_path(target)
        if not name or name == ".." or name.casefold() in seen:
            issues.append("missing_or_duplicate_output")
        elif not entry.get("output_sha256") or not entry.get("payload"):
            issues.append("no_fingerprint")
        elif target.is_symlink() or sidecar.is_symlink():
            issues.append("unsafe_link")
        elif not target.is_file():
            issues.append("missing")
        else:
            try:
                asset = probe_asset(target)
                if asset.sha256 != entry["output_sha256"]:
                    issues.append("content_changed")
                if entry.get("sidecar_sha256") and (
                    not sidecar.is_file() or sha256_file(sidecar) != entry["sidecar_sha256"]
                ):
                    issues.append("sidecar_changed")
                mark = read_label(target, asset.kind)
                if not mark.found or mark.container.startswith("sidecar"):
                    issues.append("embedded_label_missing")
                elif mark.payload_text != entry["payload"]:
                    issues.append("label_changed")
            except (OSError, ValueError, RuntimeError):
                issues.append("unreadable")
        seen.add(name.casefold())
        rows.append({"file": name, "issues": issues, "ok": not issues})
    return rows
