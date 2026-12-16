"""MCP Server：让 Claude Code / Cursor 直接调用 AIGCLabel（方案 §5.3 / F9）。

传输方式：stdio + 换行分隔的 JSON-RPC 2.0（MCP stdio 约定）。
只读发现：initialize / tools/list；执行：tools/call。

暴露 4 个工具：
- aigclabel_stamp   打标（可含显式标识）
- aigclabel_check   合规自检
- aigclabel_inspect 查看已嵌入标识
- aigclabel_rules_list 规则包清单

设计原则：
- 不引入 mcp SDK 依赖——保持「pip install 后离线可跑」的底线，
  协议本身只是换行分隔的 JSON-RPC，stdlib 即可实现。
- 工具返回同时给 text（人读）与 structuredContent（机读）。
- 任何失败都返回 isError=True 并写明原因，绝不静默吞掉。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, TextIO

from .assets import probe_asset
from .models import LabelingResult, Severity
from .pipeline import TOOL_VERSION, StampOptions, check_one, stamp_one
from .rules.pack import Pack, available_packs, load_pack, merge_platform
from .writers import read_label

PROTOCOL_VERSION = "2024-11-05"

TOOLS = [
    {
        "name": "aigclabel_stamp",
        "description": "给 AI 生成内容写入合规标识（GB 45438-2025）：隐式标识必写，"
        "图片可渲染显式标识，WAV 可嵌入节奏提示，文本可插入声明行。",
        "inputSchema": {
            "type": "object",
            "required": ["paths", "producer_code"],
            "properties": {
                "paths": {"type": "array", "items": {"type": "string"}, "description": "文件/目录/通配符"},
                "producer_code": {"type": "string", "description": "生成合成服务提供者名称或编码（允许中文）"},
                "label": {"type": "string", "enum": ["1", "2", "3"], "description": "1=属于 2=可能为 3=疑似为"},
                "explicit": {"type": "boolean", "description": "是否渲染显式标识（默认 true）"},
                "rules": {"type": "string", "description": "规则包名，默认 gb45438-2025"},
                "platform": {"type": "array", "items": {"type": "string"}, "description": "平台扩展：xiaohongshu / wechat"},
                "out_dir": {"type": "string", "description": "输出目录（默认 ./aigclabel-out）"},
            },
        },
    },
    {
        "name": "aigclabel_check",
        "description": "合规自检：校验文件元数据中的隐式标识是否符合规则包。",
        "inputSchema": {
            "type": "object",
            "required": ["paths"],
            "properties": {
                "paths": {"type": "array", "items": {"type": "string"}},
                "rules": {"type": "string"},
                "platform": {"type": "array", "items": {"type": "string"}},
            },
        },
    },
    {
        "name": "aigclabel_inspect",
        "description": "查看文件内已嵌入的隐式标识字段与落盘位置。",
        "inputSchema": {
            "type": "object",
            "required": ["path"],
            "properties": {"path": {"type": "string"}},
        },
    },
    {
        "name": "aigclabel_rules_list",
        "description": "列出内置规则包（国标 + 平台扩展）。",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _resolve_pack(rules: str, platforms: list[str]) -> Pack:
    pack = load_pack(rules)
    for platform in platforms or []:
        pack = merge_platform(pack, platform)
    return pack


def _result_text(results: list[LabelingResult]) -> tuple[str, dict[str, Any]]:
    lines: list[str] = []
    structured: list[dict[str, Any]] = []
    blockers = 0
    unverifiable = 0
    for r in results:
        counts = r.counts()
        blockers += counts["blocker"]
        unverifiable += counts["unverifiable"]
        status = {"compliant": "合规", "partial": "部分合规", "non_compliant": "不合规"}[r.status.value]
        lines.append(f"[{status}] {r.asset.path.name}（{r.asset.kind.value}/{r.asset.container}）")
        if r.explicit.rendered:
            extra = ""
            if r.explicit.kind == "badge" and r.explicit.text_height_ratio is not None:
                extra = f" 字高 {r.explicit.text_height_ratio:.1%}"
            lines.append(f"  显式标识：{r.explicit.kind} 「{r.explicit.text}」{extra}")
        for f in r.findings:
            lines.append(f"  [{f.severity.value}] {f.field}：{f.message}")
            if f.fix_hint:
                lines.append(f"    修复：{f.fix_hint}")
        structured.append(
            {
                "path": str(r.asset.path),
                "kind": r.asset.kind.value,
                "container": r.asset.container,
                "status": r.status.value,
                "produce_id": next((f.value for f in r.fields if f.key == "ProduceID"), ""),
                "explicit": r.explicit.as_dict(),
                "findings": [f.as_dict() for f in r.findings],
            }
        )
    summary = f"共 {len(results)} 个素材：blocker {blockers} 项，无法判定 {unverifiable} 项"
    lines.append(summary)
    return "\n".join(lines), {"summary": summary, "results": structured}


def tool_call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """执行一个工具调用。返回 MCP 的 content/structuredContent 结构。"""
    if name == "aigclabel_stamp":
        from .assets import expand_paths

        paths = expand_paths(arguments["paths"])
        if not paths:
            raise ValueError("没有匹配到任何输入文件")
        pack = _resolve_pack(arguments.get("rules", "gb45438-2025"), arguments.get("platform") or [])
        opts = StampOptions(
            producer_code=str(arguments["producer_code"]),
            produced_at="1970-01-01T00:00:00+00:00",
            label=str(arguments.get("label", "1")),
            explicit=("badge",) if arguments.get("explicit", True) else (),
            out_dir=Path(arguments.get("out_dir", "./aigclabel-out")).expanduser(),
        )
        results = [stamp_one(probe_asset(p), pack, opts) for p in paths]
        text, structured = _result_text(results)
        return {
            "content": [{"type": "text", "text": text}],
            "structuredContent": structured,
            "isError": any(f.severity is Severity.BLOCKER for r in results for f in r.findings),
        }

    if name == "aigclabel_check":
        from .assets import expand_paths

        paths = expand_paths(arguments["paths"])
        if not paths:
            raise ValueError("没有匹配到任何输入文件")
        pack = _resolve_pack(arguments.get("rules", "gb45438-2025"), arguments.get("platform") or [])
        results = [check_one(p, pack) for p in paths]
        text, structured = _result_text(results)
        return {"content": [{"type": "text", "text": text}], "structuredContent": structured}

    if name == "aigclabel_inspect":
        path = Path(str(arguments["path"])).expanduser()
        if not path.is_file():
            raise ValueError(f"文件不存在：{path}")
        asset = probe_asset(path)
        got = read_label(path, asset.kind)
        payload = {
            "path": str(path),
            "kind": asset.kind.value,
            "container": asset.container,
            "found": got.found,
            "container_location": got.container,
            "note": got.note,
            "payload": got.payload_text,
        }
        return {
            "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
            "structuredContent": payload,
        }

    if name == "aigclabel_rules_list":
        packs = available_packs()
        return {
            "content": [{"type": "text", "text": "\n".join(packs)}],
            "structuredContent": {"packs": packs},
        }

    raise ValueError(f"未知工具：{name}")


def handle_message(msg: dict[str, Any]) -> dict[str, Any] | None:
    """处理一条 JSON-RPC 消息，返回响应（通知类返回 None）。"""
    method = msg.get("method", "")
    msg_id = msg.get("id")

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "aigclabel", "version": TOOL_VERSION},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = msg.get("params") or {}
        try:
            result = tool_call(str(params.get("name", "")), dict(params.get("arguments") or {}))
            return {"jsonrpc": "2.0", "id": msg_id, "result": result}
        except Exception as exc:  # noqa: BLE001 - 错误必须返回给客户端，不得静默
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": f"执行失败：{exc}"}],
                    "isError": True,
                },
            }
    if method.startswith("notifications/"):
        return None
    if msg_id is not None:
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32601, "message": f"未知方法：{method}"},
        }
    return None


def serve(stdin: TextIO | None = None, stdout: TextIO | None = None) -> int:
    """stdio 主循环。stdin/stdout 可注入以便测试。"""
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        response = handle_message(msg)
        if response is not None:
            stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            stdout.flush()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="aigclabel-mcp",
        description="AIGCLabel MCP Server（stdio，供 Claude Code / Cursor 调用）",
    )
    parser.add_argument("--version", action="version", version=f"aigclabel {TOOL_VERSION}")
    parser.parse_args(argv)

    # MCP stdio 要求二进制安全：Windows 下按 UTF-8 处理
    if os.name == "nt":  # pragma: no cover
        sys.stdin.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    return serve()


if __name__ == "__main__":
    raise SystemExit(main())
