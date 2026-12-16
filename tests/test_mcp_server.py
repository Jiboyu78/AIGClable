"""MCP Server 测试：协议握手、工具清单、四工具闭环、错误路径。

用真实子进程走 stdio 批式模式（stdin 一次性投喂，EOF 退出），
既测到「启动脚本」的真实行为，也避免交互式管道的死锁。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image

import aigclabel.mcp_server as mcp

ROOT = Path(__file__).resolve().parents[1]


def serve_batch(messages: list[dict]) -> list[dict]:
    stdin_data = "\n".join(json.dumps(msg, ensure_ascii=False) for msg in messages) + "\n"
    cmd = [sys.executable, "-c", "from aigclabel.mcp_server import serve; serve()"]
    env = {"PYTHONPATH": str(ROOT / "src")}
    result = subprocess.run(cmd, input=stdin_data, capture_output=True, text=True, timeout=60, env=env, check=False)
    return [json.loads(line) for line in result.stdout.strip().splitlines() if line.strip()]


@pytest.fixture()
def sample(tmp_path: Path) -> Path:
    path = tmp_path / "note.jpg"
    Image.new("RGB", (1080, 1440), (240, 236, 230)).save(path)
    return path


class TestProtocol:
    def test_initialize_handshake(self) -> None:
        responses = serve_batch([{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}])
        assert len(responses) == 1
        result = responses[0]["result"]
        assert result["serverInfo"]["name"] == "aigclabel"
        assert result["protocolVersion"] == mcp.PROTOCOL_VERSION

    def test_notification_gets_no_response(self) -> None:
        responses = serve_batch([{"jsonrpc": "2.0", "method": "notifications/initialized"}])
        assert responses == []

    def test_malformed_json_is_skipped(self) -> None:
        cmd = [sys.executable, "-c", "from aigclabel.mcp_server import serve; serve()"]
        result = subprocess.run(cmd, input="{bad json\n{}\n", capture_output=True, text=True, timeout=30,
                                env={"PYTHONPATH": str(ROOT / "src")}, check=False)
        assert result.returncode == 0

    def test_unknown_method_returns_jsonrpc_error(self) -> None:
        responses = serve_batch([{"jsonrpc": "2.0", "id": 9, "method": "nope/x"}])
        assert responses[0]["error"]["code"] == -32601

    def test_tools_list_matches_registry(self) -> None:
        responses = serve_batch([{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}])
        names = [t["name"] for t in responses[0]["result"]["tools"]]
        assert names == [t["name"] for t in mcp.TOOLS]
        # 红线：不得出现任何移除标识的工具
        assert all("strip" not in n and "remove" not in n for n in names)


class TestToolCall:
    def test_rules_list(self) -> None:
        out = mcp.tool_call("aigclabel_rules_list", {})
        packs = out["structuredContent"]["packs"]
        assert "gb45438-2025.yaml" in packs
        assert "platforms/wechat.yaml" in packs
        assert "platforms/xiaohongshu.yaml" in packs

    def test_stamp_check_inspect_roundtrip(self, sample: Path, tmp_path: Path) -> None:
        stamp = mcp.tool_call(
            "aigclabel_stamp",
            {"paths": [str(sample)], "producer_code": "MCP测试工作室", "out_dir": str(tmp_path / "out")},
        )
        assert stamp["isError"] is False
        entry = stamp["structuredContent"]["results"][0]
        assert entry["status"] == "compliant"
        assert entry["explicit"]["kind"] == "badge"
        assert entry["explicit"]["rendered"] is True

        out_file = tmp_path / "out" / "note.jpg"
        inspect = mcp.tool_call("aigclabel_inspect", {"path": str(out_file)})
        assert inspect["structuredContent"]["found"] is True
        assert "Neova" in (inspect["structuredContent"]["payload"] or "") or "MCP测试工作室" in inspect["structuredContent"]["payload"]

        check = mcp.tool_call("aigclabel_check", {"paths": [str(out_file)]})
        findings = check["structuredContent"]["results"][0]["findings"]
        assert not [f for f in findings if f["severity"] == "blocker"]

    def test_stamp_with_platform_clearance(self, sample: Path, tmp_path: Path) -> None:
        out = mcp.tool_call(
            "aigclabel_stamp",
            {
                "paths": [str(sample)],
                "producer_code": "MCP工作室",
                "out_dir": str(tmp_path / "o"),
                "platform": ["xiaohongshu"],
            },
        )
        entry = out["structuredContent"]["results"][0]
        assert any(f["field"] == "PlatformDeclaration" for f in entry["findings"])

    def test_stamp_bad_input_returns_error(self) -> None:
        # 无匹配文件 → 显式 raise，而不是返回空成功
        with pytest.raises(ValueError, match="没有匹配"):
            mcp.tool_call("aigclabel_stamp", {"paths": ["/nonexistent-xyz"], "producer_code": "NE"})

    def test_unknown_tool_raises(self) -> None:
        with pytest.raises(ValueError, match="未知工具"):
            mcp.tool_call("aigclabel_strip_label", {})

    def test_inspect_missing_file_raises(self) -> None:
        with pytest.raises(ValueError, match="不存在"):
            mcp.tool_call("aigclabel_inspect", {"path": "/definitely-not-there.jpg"})

    def test_tools_call_error_wrapped(self) -> None:
        """handle_message 必须把异常转成 isError=True 的结构，而不是抛给客户端。"""
        response = mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "aigclabel_stamp", "arguments": {"paths": ["/none"]}},
            }
        )
        assert response is not None
        result = response["result"]
        assert result["isError"] is True
        assert "执行失败" in result["content"][0]["text"]

    def test_chinese_producer_accepted_via_mcp(self, sample: Path, tmp_path: Path) -> None:
        out = mcp.tool_call(
            "aigclabel_stamp",
            {"paths": [str(sample)], "producer_code": "中文名称工作室", "out_dir": str(tmp_path / "o")},
        )
        entry = out["structuredContent"]["results"][0]
        assert not [f for f in entry["findings"] if f["severity"] == "blocker" and f["field"] == "ContentProducer"]


class TestServeBatch:
    def test_full_flow_over_stdio(self, sample: Path, tmp_path: Path) -> None:
        outdir = str(tmp_path / "out")
        responses = serve_batch(
            [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                    "name": "aigclabel_stamp",
                    "arguments": {"paths": [str(sample)], "producer_code": "协议测试", "out_dir": outdir},
                }},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
                    "name": "aigclabel_inspect", "arguments": {"path": str(Path(outdir) / "note.jpg")},
                }},
            ]
        )
        assert len(responses) == 3
        assert responses[0]["result"]["serverInfo"]["version"] == mcp.TOOL_VERSION
        assert responses[1]["result"]["isError"] is False
        assert responses[2]["result"]["structuredContent"]["found"] is True
