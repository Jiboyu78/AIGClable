"""音频节奏标识：GB 45438-2025 §5.3 b)。

国标原文：音频节奏标识应为「短长 短短」的节奏——正是 "AI" 的摩斯码
（A = 短长，I = 短短）。§5.3 c) 允许放在起始 / 末尾 / 中间适当位置，
本实现固定放在**起始位置**（§5.3 注 2：起始位置位于生成内容开始之前）。

设计约束（方案 §2.2）：
- 不强制 TTS：v1 不引入语音合成依赖，改用节奏标识（国标两种形式之一）
- 无 ffmpeg 依赖：纯 Python 生成 PCM 并直接嵌入 WAV
- 仅支持 16-bit PCM WAV；其它格式必须显式产出 unverifiable，不得假装完成
"""

from __future__ import annotations

import math
import struct
import wave
from pathlib import Path

from ..writers.base import WriterError, safe_write

# 节奏参数（摩斯码：A = 短长，I = 短短）
DOT_SECONDS = 0.18
DASH_SECONDS = 0.54  # 3 个短
INTRA_GAP = 0.18  # A 内部：短与长之间
CHAR_GAP = 0.54  # A 与 I 之间
TONE_HZ = 880.0
AMPLITUDE = 0.55

CUE_NOTE = "短长 短短（AI 摩斯节奏，GB 45438-2025 §5.3 b）"


def cue_sequence() -> list[tuple[str, float]]:
    """返回节奏序列 [(类型, 时长)]：A=短长，I=短短。"""
    return [
        ("短", DOT_SECONDS),
        ("间隔", INTRA_GAP),
        ("长", DASH_SECONDS),
        ("间隔", CHAR_GAP),
        ("短", DOT_SECONDS),
        ("间隔", INTRA_GAP),
        ("短", DOT_SECONDS),
    ]


def cue_duration() -> float:
    return sum(d for _t, d in cue_sequence())


def _samples(sample_rate: int, channels: int) -> list[int]:
    """生成 16-bit 单帧序列（多声道每帧复制同一采样）。"""
    total = 0.0
    out: list[int] = []
    for kind, duration in cue_sequence():
        # round(x) 不带 ndigits 时已返回 int，无需再包一层
        frames = round(duration * sample_rate)
        for i in range(frames):
            if kind == "间隔":
                out.append(0)
                continue
            value = math.sin(2 * math.pi * TONE_HZ * total / sample_rate)
            # 首尾 5ms 淡入淡出，避免爆音
            fade = min(1.0, (total / sample_rate) / 0.005, (cue_duration() - total / sample_rate) / 0.005)
            sample = int(AMPLITUDE * fade * value * 32767)
            out.extend([sample] * channels)
        total += frames
    return out


def verify_supported(path: Path) -> tuple[int, int, int]:
    """检查 WAV 是否为 16-bit PCM。返回 (声道, 采样率, 位深)。

    wave 模块对非 PCM / 截断文件抛出 wave.Error / EOFError，
    统一包装成 WriterError，保持本工具所有写入器错误类型一致。
    """
    try:
        with wave.Wave_read(str(path)) as wav:
            if wav.getcomptype() != "NONE":
                raise WriterError(f"不支持的压缩格式：{wav.getcomptype()}（仅支持 16-bit PCM）")
            if wav.getsampwidth() != 2:
                raise WriterError(f"不支持 {wav.getsampwidth() * 8}-bit 采样（仅支持 16-bit）")
            return wav.getnchannels(), wav.getframerate(), wav.getsampwidth() * 8
    except wave.Error as exc:
        raise WriterError(f"不是合法 WAV（{exc}）") from exc
    except EOFError as exc:
        raise WriterError("WAV 头被截断或格式不完整") from exc


def embed_cue(path: Path) -> tuple[float, int]:
    """把节奏提示嵌入 WAV 起始位置。

    做法：解析 RIFF 分块 → 在 data 载荷前拼接提示采样 → 重算分块与 RIFF 长度。
    走 safe_write 原子替换，嵌入后回读比对前 N 个采样，失败自动回滚。

    返回 (提示时长秒, 采样率)。
    """
    channels, sample_rate, _bits = verify_supported(path)
    cue = _samples(sample_rate, channels)

    from ..writers.audio import _wav_build, _wav_parse

    data = path.read_bytes()
    chunks = _wav_parse(data)
    rebuilt: list[tuple[bytes, bytes]] = []
    embedded = False
    for cid, payload in chunks:
        if cid == b"data" and not embedded:
            payload = struct.pack("<" + "h" * len(cue), *cue) + payload
            embedded = True
        rebuilt.append((cid, payload))
    if not embedded:
        raise WriterError("WAV 缺少 data 分块，无法嵌入节奏提示")

    def _mutate(tmp: Path) -> None:
        tmp.write_bytes(_wav_build(rebuilt))

    def _verify(tmp: Path) -> None:
        with wave.Wave_read(str(tmp)) as wav:
            head = wav.readframes(min(len(cue) // max(1, channels), 4096))
        expected = struct.pack("<" + "h" * min(len(cue), 4096 * max(1, channels)), *cue[: 4096 * max(1, channels)])
        if not head.startswith(expected[: len(head)]):
            raise WriterError("嵌入后回读的采样与预期不一致")

    safe_write(path, _mutate, _verify)
    return cue_duration(), sample_rate


def read_cue_info(path: Path) -> tuple[bool, float]:
    """读取 WAV 是否以我们的节奏提示开头。返回 (是否嵌入, 提示时长)。"""
    channels, sample_rate, _bits = verify_supported(path)
    cue = _samples(sample_rate, channels)
    with wave.Wave_read(str(path)) as wav:
        head = wav.readframes(min(len(cue) // max(1, channels), 4096))
    if not head:
        return False, cue_duration()
    expected = struct.pack("<" + "h" * min(len(cue), 4096 * max(1, channels)), *cue[: 4096 * max(1, channels)])
    return head.startswith(expected[: len(head)]), cue_duration()
