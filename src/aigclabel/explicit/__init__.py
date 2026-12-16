"""显式标识渲染子包。"""

from .audio_cue import CUE_NOTE, cue_duration, cue_sequence, embed_cue, read_cue_info
from .renderer import (
    DEFAULT_TEXT,
    PLATFORM_ASPECTS,
    RenderNote,
    RenderSpec,
    contrast_ratio,
    fit_to_aspect,
    render_badge,
    render_for_kind,
    render_textbar,
    simulate_crops,
    survival_report,
    survives_crop,
)
from .text_note import DEFAULT_TEXT_NOTE, insert_text_note, read_text_note

__all__ = [
    "CUE_NOTE",
    "DEFAULT_TEXT",
    "DEFAULT_TEXT_NOTE",
    "PLATFORM_ASPECTS",
    "RenderNote",
    "RenderSpec",
    "contrast_ratio",
    "cue_duration",
    "cue_sequence",
    "embed_cue",
    "fit_to_aspect",
    "insert_text_note",
    "read_cue_info",
    "read_text_note",
    "render_badge",
    "render_for_kind",
    "render_textbar",
    "simulate_crops",
    "survival_report",
    "survives_crop",
]
