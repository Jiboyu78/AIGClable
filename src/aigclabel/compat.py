"""平台兼容性矩阵：存储 / 查询 / 导出。

这张表是项目最有壁垒的资产（方案 §4.3），因此有三条硬规则：

1. **只记录实测结果**。任何一行都必须来自 probe 真实回读，不允许预填推测值。
2. 未实测的组合不出现在矩阵里，而不是出现为 survived=false。
3. 每行带 tool_version 与 tested_at —— 平台行为会变，矩阵必须可失效。
"""

from __future__ import annotations

import csv
import json
from pathlib import Path

from .models import PlatformCompatibility

FIELDS = ["platform", "media_kind", "container", "tool_version", "field", "survived", "note", "tested_at"]


class MatrixError(ValueError):
    pass


def record(path: Path, rows: list[PlatformCompatibility]) -> Path:
    """追加写入矩阵；同 (platform, container, field, tool_version) 视为更新。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = query(path) if path.exists() else []
    def _key(row: dict[str, str]) -> tuple[str, ...]:
        return (row["platform"], row["container"], row["field"], row["tool_version"])

    merged: dict[tuple[str, ...], dict[str, str]] = {_key(row): row for row in existing}
    for row in rows:
        d = row.as_row()
        merged[_key(d)] = d
    ordered = sorted(merged.values(), key=lambda r: (r["platform"], r["container"], r["field"]))
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(ordered)
    return path


def query(path: Path, *, platform: str | None = None, container: str | None = None) -> list[dict[str, str]]:
    path = Path(path)
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    out = []
    for row in rows:
        if platform and row.get("platform") != platform:
            continue
        if container and row.get("container") != container:
            continue
        out.append({k: (row.get(k) or "") for k in FIELDS})
    return out


def summary(path: Path) -> dict[str, dict[str, int]]:
    """按平台汇总：存活/剥离/总数字段数。"""
    out: dict[str, dict[str, int]] = {}
    for row in query(path):
        plat = row["platform"]
        bucket = out.setdefault(plat, {"survived": 0, "stripped": 0, "total": 0})
        bucket["total"] += 1
        if row["survived"].lower() == "true":
            bucket["survived"] += 1
        else:
            bucket["stripped"] += 1
    return out


def to_json(path: Path) -> str:
    return json.dumps(query(path), ensure_ascii=False, indent=2)


def survival_verdict(
    *,
    expected: dict[str, str],
    actual: dict[str, str],
    platform: str,
    container: str,
    tool_version: str,
    tested_at: str,
    absent_note: str = "",
) -> list[PlatformCompatibility]:
    """比对期望值与回读值，产出矩阵行。

    ``actual`` 缺少某字段 = 该字段被剥离（不是「未测试」）。
    调用方必须保证 actual 来自真实回传文件的解析。

    ``absent_note``：当回传文件整体读不到标识时给出原因，并把这些行标为未存活。
    """
    if not actual:
        raise MatrixError("actual 为空：没有真实回读结果时不得写入兼容性矩阵")
    absent = bool(absent_note)
    rows = []
    for field, expected_value in expected.items():
        if expected_value == "":
            # 期望值本身为空（如 ReservedCode2），任何回读结果都无法据此判断存活。
            # 既然「测不了」，就不写进矩阵——假阳性（算存活）和假阴性（算剥离）都是错。
            continue
        if absent:
            rows.append(
                PlatformCompatibility(
                    platform=platform,
                    media_kind="",
                    container=container,
                    tool_version=tool_version,
                    field=field,
                    survived=False,
                    note=absent_note,
                    tested_at=tested_at,
                )
            )
            continue
        survived = actual.get(field, "") == expected_value
        note = "未剥离" if survived else ("字段被平台剥离或改写" if field not in actual else "值被平台改写")
        rows.append(
            PlatformCompatibility(
                platform=platform,
                media_kind="",
                container=container,
                tool_version=tool_version,
                field=field,
                survived=survived,
                note=note,
                tested_at=tested_at,
            )
        )
    return rows
