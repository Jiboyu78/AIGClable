"""隐式标识载荷（GB 45438-2025 附录 E）。

附录 E（规范性）要求：
a) 文件元数据中应添加隐式标识扩展字段，字段名称或关键词中**应包含 “AIGC”**；
b) 字段值应为以下格式的 JSON 字符串：
   {"AIGC":{"Label":"value1","ContentProducer":"value2","ProduceID":"value3",
            "ReservedCode1":"value4","ContentPropagator":"value5",
            "PropagateID":"value6","ReservedCode2":"value7"}}
c) Label 取值：1=属于，2=可能为，3=疑似为。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass

PAYLOAD_KEY = "AIGC"
FIELD_ORDER = (
    "Label",
    "ContentProducer",
    "ProduceID",
    "ReservedCode1",
    "ContentPropagator",
    "PropagateID",
    "ReservedCode2",
)

# 主体标识编码：2 位格式定义码("00") + 1 位主体类型 + 1 位证件类型指示 + 18 位统一社会信用代码，
# 可选再拼接 5 位扩展（23 位服务类型 + 24-27 位服务/模型编号）。
PRODUCER_PATTERN = re.compile(r"^[0-9A-Za-z]{2,40}$")
ALLOWED_LABELS = {"1", "2", "3"}


class PayloadError(ValueError):
    """载荷构造或解析失败。调用方必须显式处理，不得静默降级。"""


@dataclass(frozen=True)
class ParsedPayload:
    label: str
    content_producer: str
    produce_id: str
    reserved_code1: str = ""
    content_propagator: str = ""
    propagate_id: str = ""
    reserved_code2: str = ""

    def as_fields(self) -> dict[str, str]:
        return {
            "Label": self.label,
            "ContentProducer": self.content_producer,
            "ProduceID": self.produce_id,
            "ReservedCode1": self.reserved_code1,
            "ContentPropagator": self.content_propagator,
            "PropagateID": self.propagate_id,
            "ReservedCode2": self.reserved_code2,
        }


def derive_produce_id(content_sha256: str, content_producer: str, produced_at: str) -> str:
    """确定性派生内容制作编号。

    同输入必得同输出（方案 §4.4 一致性保证）。不含随机数与当前时钟。
    """
    seed = f"{content_sha256}|{content_producer}|{produced_at}".encode()
    digest = hashlib.sha256(seed).digest()
    # 24 位 Base32 字母表（去掉易混淆字符），长度 26，满足「唯一编号」的可读与低碰撞要求。
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    value = int.from_bytes(digest[:20], "big")
    out: list[str] = []
    while value and len(out) < 26:
        value, rem = divmod(value, len(alphabet))
        out.append(alphabet[rem])
    return "".join(out).rjust(26, "0")


def derive_reserved_code(content_producer: str, produce_id: str) -> str:
    """预留字段 1：用于保护内容与标识完整性的自校验值（方案 §4.4 / 阿里云实践一致）。"""
    return hashlib.sha256(f"{content_producer}|{produce_id}".encode()).hexdigest()


def build_payload(
    *,
    label: str = "1",
    content_producer: str,
    produce_id: str,
    content_propagator: str = "",
    propagate_id: str = "",
    reserved_code1: str | None = None,
    reserved_code2: str = "",
) -> dict[str, dict[str, str]]:
    if label not in ALLOWED_LABELS:
        raise PayloadError(f"Label 取值必须是 1/2/3，收到 {label!r}（GB 45438-2025 附录 E c）")
    if not content_producer:
        raise PayloadError("ContentProducer 不能为空")
    if not produce_id:
        raise PayloadError("ProduceID 不能为空")

    # 报告 6.1 注 1：首次写入时，传播方要素应与生成方要素一致。
    propagator = content_propagator or content_producer
    prop_id = propagate_id or produce_id
    rc1 = derive_reserved_code(content_producer, produce_id) if reserved_code1 is None else reserved_code1

    inner = {
        "Label": str(label),
        "ContentProducer": content_producer,
        "ProduceID": produce_id,
        "ReservedCode1": rc1,
        "ContentPropagator": propagator,
        "PropagateID": prop_id,
        "ReservedCode2": reserved_code2,
    }
    return {PAYLOAD_KEY: {k: inner[k] for k in FIELD_ORDER}}


def dumps(payload: dict[str, dict[str, str]]) -> str:
    """紧凑 JSON，保证字段顺序稳定（便于跨工具字节级比对）。"""
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def parse(text: str) -> ParsedPayload:
    """解析隐式标识字符串；兼容带 ``AIGC=`` 前缀的键值写法。"""
    raw = text.strip().removeprefix("AIGC=")
    # 允许整体被 Base64 包裹（部分平台按 base64 存储）
    if not raw.startswith("{"):
        import base64
        import binascii

        try:
            decoded = base64.b64decode(raw, validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError) as exc:
            raise PayloadError(f"无法解析隐式标识：既不是 JSON 也不是 Base64（{exc}）") from exc
        raw = decoded.strip().removeprefix("AIGC=")
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise PayloadError(f"隐式标识不是合法 JSON：{exc}") from exc
    if not isinstance(obj, dict) or PAYLOAD_KEY not in obj:
        raise PayloadError("隐式标识缺少顶层 AIGC 对象（附录 E b）")
    inner = obj[PAYLOAD_KEY]
    if not isinstance(inner, dict):
        raise PayloadError("AIGC 字段必须是对象")
    return ParsedPayload(
        label=str(inner.get("Label", "")),
        content_producer=str(inner.get("ContentProducer", "")),
        produce_id=str(inner.get("ProduceID", "")),
        reserved_code1=str(inner.get("ReservedCode1", "")),
        content_propagator=str(inner.get("ContentPropagator", "")),
        propagate_id=str(inner.get("PropagateID", "")),
        reserved_code2=str(inner.get("ReservedCode2", "")),
    )


def try_parse(text: str) -> ParsedPayload | None:
    try:
        return parse(text)
    except PayloadError:
        return None


# 字段名 → ParsedPayload 属性名（显式映射，避免 ProduceID 这类连续大写被错误转写）
_FIELD_ATTRS = {
    "Label": "label",
    "ContentProducer": "content_producer",
    "ProduceID": "produce_id",
    "ReservedCode1": "reserved_code1",
    "ContentPropagator": "content_propagator",
    "PropagateID": "propagate_id",
    "ReservedCode2": "reserved_code2",
}
REQUIRED_NON_EMPTY = ("Label", "ContentProducer", "ProduceID")


def validate_payload_json(text: str) -> ParsedPayload:
    """写入前强校验：不合法就拒绝写盘，绝不把垃圾写进用户的文件。

    这是「无静默失败」在写入侧的落点：宁可报错，不可写入一个
    平台读不懂、监管核不上、用户还以为已经合规的字段。
    """
    parsed = parse(text)
    if parsed.label not in ALLOWED_LABELS:
        raise PayloadError(f"Label 取值必须是 1/2/3，收到 {parsed.label!r}")
    for key in REQUIRED_NON_EMPTY:
        if not getattr(parsed, _FIELD_ATTRS[key]):
            raise PayloadError(f"{key} 不能为空（GB 45438-2025 附录 E）")
    if parsed.reserved_code2 and len(parsed.reserved_code2) > 256:
        raise PayloadError("ReservedCode2 超长（>256）")
    return parsed


def find_payload_in_blob(blob: bytes) -> str | None:
    """在二进制块中定位形如 {"AIGC":{...}} 的片段。

    返回可直接交给 ``parse`` 的 JSON 字符串；找不到返回 None。
    兼容三种真实落盘形态：
      1. ``{"AIGC":{...}}``            —— 标准形态
      2. ``AIGC={"AIGC":{...}}``       —— 带前缀的键值形态
      3. ``"AIGC":{...}``              —— 只存了键值片段（缺少外层大括号）
    第 3 种需要合成外层对象，否则解析器会拿到一个不含 AIGC 的片段。
    """
    outer = blob.find(b'{"AIGC"')
    if outer >= 0:
        found = _match_object(blob, outer)
        if found:
            return found

    key = blob.find(b'"AIGC"')
    if key < 0:
        return None
    brace = blob.find(b"{", key + 6)
    if brace < 0:
        return None
    inner = _match_object(blob, brace)
    if inner is None:
        return None
    return '{"AIGC":' + inner + "}"


def _match_object(blob: bytes, start: int) -> str | None:
    """从 start 处的大括号开始，配对出完整 JSON 对象文本。"""
    if blob[start : start + 1] != b"{":
        return None
    depth = 0
    in_str = False
    esc = False
    limit = min(len(blob), start + 65536)
    for idx in range(start, limit):
        ch = blob[idx : idx + 1]
        if in_str:
            if esc:
                esc = False
            elif ch == b"\\":
                esc = True
            elif ch == b'"':
                in_str = False
            continue
        if ch == b'"':
            in_str = True
        elif ch == b"{":
            depth += 1
        elif ch == b"}":
            depth -= 1
            if depth == 0:
                try:
                    return blob[start : idx + 1].decode("utf-8")
                except UnicodeDecodeError:
                    return None
    return None
