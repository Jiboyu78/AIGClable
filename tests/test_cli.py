"""CLI 契约测试（方案 §8.1 A7）：退出码语义必须与文档一致，否则 CI 集成会静默失效。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import tests.fixtures as F
from aigclabel.cli import main

PRODUCER = "NeomaStudio"


def run(args: list[str]) -> int:
    return main(args)


class TestStamp:
    def test_stamp_to_out_dir(self, tmp_path: Path, capsys) -> None:
        src = F.make_jpeg(tmp_path / "a.jpg")
        out = tmp_path / "out"
        code = run(["stamp", str(src), "--producer-code", PRODUCER, "--out", str(out)])
        assert code == 0
        assert (out / "a.jpg").exists()
        # 原文件必须保持不变
        assert src.exists()

    def test_stamp_requires_out_or_in_place(self, tmp_path: Path) -> None:
        src = F.make_jpeg(tmp_path / "a.jpg")
        assert run(["stamp", str(src), "--producer-code", PRODUCER]) == 3

    def test_stamp_no_matching_files(self, tmp_path: Path) -> None:
        code = run(["stamp", str(tmp_path / "none.jpg"), "--producer-code", PRODUCER, "--out", str(tmp_path / "o")])
        assert code == 3

    def test_stamp_writes_manifest(self, tmp_path: Path) -> None:
        src = F.make_png(tmp_path / "b.png")
        manifest_path = tmp_path / "m.json"
        code = run(
            [
                "stamp",
                str(src),
                "--producer-code",
                PRODUCER,
                "--out",
                str(tmp_path / "out"),
                "--manifest",
                str(manifest_path),
                "--produced-at",
                "2026-10-22T12:00:00+08:00",
            ]
        )
        assert code == 0
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert data["rules"]["pack"] == "gb45438-2025"
        assert data["producer_code"] == PRODUCER
        entry = data["entries"][0]
        assert entry["fields"]["ProduceID"]
        assert entry["fields"]["Label"] == "1"
        # 同一输入重复跑必须得到同一 ProduceID（可复现）
        first = entry["fields"]["ProduceID"]
        run(
            [
                "stamp",
                str(src),
                "--producer-code",
                PRODUCER,
                "--out",
                str(tmp_path / "out2"),
                "--manifest",
                str(manifest_path),
                "--produced-at",
                "2026-10-22T12:00:00+08:00",
            ]
        )
        again = json.loads(manifest_path.read_text(encoding="utf-8"))["entries"][0]["fields"]["ProduceID"]
        assert first == again

    def test_platform_blocker_changes_exit_code(self, tmp_path: Path) -> None:
        """微信包把「主动声明」判 blocker，因此未声明时退出码必须为 1。"""
        src = F.make_png(tmp_path / "b.png")
        code = run(
            [
                "stamp",
                str(src),
                "--producer-code",
                PRODUCER,
                "--out",
                str(tmp_path / "out"),
                "--platform",
                "wechat",
            ]
        )
        assert code == 1

    def test_xiaohongshu_platform_only_warns(self, tmp_path: Path) -> None:
        src = F.make_png(tmp_path / "b.png")
        code = run(
            [
                "stamp",
                str(src),
                "--producer-code",
                PRODUCER,
                "--explicit",
                "badge",
                "--out",
                str(tmp_path / "out"),
                "--platform",
                "xiaohongshu",
                "--for-platform",
                "xiaohongshu-3:4",
            ]
        )
        assert code == 2  # 仅 warn（平台声明待人工确认）

    def test_json_output_is_valid(self, tmp_path: Path, capsys) -> None:
        src = F.make_png(tmp_path / "b.png")
        run(["stamp", str(src), "--producer-code", PRODUCER, "--out", str(tmp_path / "out"), "--format", "json"])
        payload = json.loads(capsys.readouterr().out)
        assert payload[0]["status"] in {"compliant", "partial", "non_compliant"}
        assert payload[0]["fields"]["ContentProducer"] == PRODUCER

    def test_unknown_platform_rejected(self, tmp_path: Path) -> None:
        src = F.make_png(tmp_path / "b.png")
        code = run(["stamp", str(src), "--producer-code", PRODUCER, "--out", str(tmp_path / "o"), "--platform", "douyin"])
        assert code == 3


class TestCheck:
    def test_check_unstamped_is_blocker(self, tmp_path: Path) -> None:
        src = F.make_png(tmp_path / "b.png")
        assert run(["check", str(src)]) == 1

    def test_check_after_stamp_has_no_blocker(self, tmp_path: Path) -> None:
        src = F.make_png(tmp_path / "b.png")
        out = tmp_path / "out"
        run(["stamp", str(src), "--producer-code", PRODUCER, "--out", str(out)])
        code = run(["check", str(out / "b.png")])
        # check 会给出显式标识 unverifiable，因此不是 0，但不应是 1
        assert code != 1

    def test_fail_on_blocker_returns_expected(self, tmp_path: Path) -> None:
        src = F.make_png(tmp_path / "b.png")
        assert run(["check", str(src), "--fail-on", "blocker"]) == 1

    def test_check_json_shape(self, tmp_path: Path, capsys) -> None:
        src = F.make_png(tmp_path / "b.png")
        run(["check", str(src), "--format", "json"])
        payload = json.loads(capsys.readouterr().out)
        assert "findings" in payload[0]
        assert any(f["clause"] for f in payload[0]["findings"])


class TestInspect:
    def test_inspect_after_stamp(self, tmp_path: Path, capsys) -> None:
        src = F.make_mp4(tmp_path / "v.mp4", faststart=True)
        out = tmp_path / "out"
        run(["stamp", str(src), "--producer-code", PRODUCER, "--out", str(out)])
        code = run(["inspect", str(out / "v.mp4")])
        assert code == 0
        printed = capsys.readouterr().out
        assert "ContentProducer" in printed
        assert PRODUCER in printed

    def test_inspect_unstamped_returns_parse_error(self, tmp_path: Path) -> None:
        src = F.make_png(tmp_path / "b.png")
        assert run(["inspect", str(src)]) == 4

    def test_inspect_missing_file(self, tmp_path: Path) -> None:
        assert run(["inspect", str(tmp_path / "nope.png")]) == 3


class TestRules:
    def test_rules_list(self, capsys) -> None:
        assert run(["rules", "list"]) == 0
        assert "gb45438-2025.yaml" in capsys.readouterr().out

    def test_rules_show_mentions_clauses(self, capsys) -> None:
        assert run(["rules", "show", "gb45438-2025"]) == 0
        out = capsys.readouterr().out
        assert "6.1" in out
        assert "5.2" in out

    def test_rules_show_platform_steps(self, capsys) -> None:
        assert run(["rules", "show", "gb45438-2025"]) == 0
        out = capsys.readouterr().out
        assert "小红书" in out or "微信" in out

    def test_rules_validate(self, capsys) -> None:
        assert run(["rules", "validate", "gb45438-2025"]) == 0
        assert "校验通过" in capsys.readouterr().out

    def test_rules_validate_missing(self) -> None:
        assert run(["rules", "validate", "nope"]) == 3


class TestProbe:
    def test_probe_detects_survival(self, tmp_path: Path, capsys) -> None:
        """模拟「平台未剥离」：把打标后的文件当回传文件。"""
        src = F.make_png(tmp_path / "b.png")
        out = tmp_path / "out"
        run(
            [
                "stamp",
                str(src),
                "--producer-code",
                PRODUCER,
                "--out",
                str(out),
                "--manifest",
                str(tmp_path / "m.json"),
                "--produced-at",
                "2026-10-22T12:00:00+08:00",
            ]
        )
        matrix = tmp_path / "matrix.csv"
        code = run(
            [
                "probe",
                "--platform",
                "xiaohongshu",
                "--file",
                str(out / "b.png"),
                "--expect",
                str(tmp_path / "m.json"),
                "--record",
                str(matrix),
                "--tested-at",
                "2026-10-26",
            ]
        )
        assert code == 0
        assert "字段存活" in capsys.readouterr().out
        content = matrix.read_text(encoding="utf-8")
        assert "xiaohongshu" in content
        assert "true" in content

    def test_probe_detects_stripping(self, tmp_path: Path, capsys) -> None:
        """模拟「平台剥离」：用未打标的原始文件当回传文件。"""
        src = F.make_png(tmp_path / "b.png")
        out = tmp_path / "out"
        run(
            [
                "stamp",
                str(src),
                "--producer-code",
                PRODUCER,
                "--out",
                str(out),
                "--manifest",
                str(tmp_path / "m.json"),
                "--produced-at",
                "2026-10-22T12:00:00+08:00",
            ]
        )
        stripped = F.make_png(tmp_path / "stripped.png")  # 同尺寸、无标识
        code = run(
            [
                "probe",
                "--platform",
                "wechat",
                "--file",
                str(stripped),
                "--expect",
                str(tmp_path / "m.json"),
            ]
        )
        assert code == 2
        assert "剥离" in capsys.readouterr().out

    def test_probe_requires_expectation(self, tmp_path: Path) -> None:
        src = F.make_png(tmp_path / "b.png")
        assert run(["probe", "--platform", "wechat", "--file", str(src)]) == 3


class TestCompat:
    def test_compat_empty_matrix(self, tmp_path: Path) -> None:
        assert run(["compat", "show", "--matrix", str(tmp_path / "none.csv")]) == 3

    def test_compat_export_csv(self, tmp_path: Path, capsys) -> None:
        matrix = tmp_path / "m.csv"
        matrix.write_text(
            "platform,media_kind,container,tool_version,field,survived,note,tested_at\n"
            "xiaohongshu,image,jpeg,0.1.0,ProduceID,true,未剥离,2026-10-26\n",
            encoding="utf-8",
        )
        out = tmp_path / "export.csv"
        assert run(["compat", "export", "--matrix", str(matrix), "--out", str(out)]) == 0
        assert "xiaohongshu" in out.read_text(encoding="utf-8")


class TestCliSurface:
    def test_help_lists_all_commands(self, capsys) -> None:
        with pytest.raises(SystemExit):
            run(["--help"])
        out = capsys.readouterr().out
        for cmd in ("stamp", "check", "inspect", "probe", "rules", "compat"):
            assert cmd in out

    def test_no_removal_command(self, capsys) -> None:
        """方案 §4.5 红线：绝不能提供任何移除/擦除标识的命令。"""
        with pytest.raises(SystemExit):
            run(["--help"])
        out = capsys.readouterr().out.lower()
        for banned in ("strip", "remove", "erase", "unlabel"):
            assert banned not in out
