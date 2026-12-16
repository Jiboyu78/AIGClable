"""显式标识渲染测试：字高、对比度、位置避让、抗裁切。

这些指标直接对应国标 §5.2 / §5.4 的可测条件，必须有回归保护。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image

import tests.fixtures as F
from aigclabel.explicit import (
    PLATFORM_ASPECTS,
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


@pytest.fixture()
def photo(tmp_path: Path) -> Path:
    return F.make_jpeg(tmp_path / "p.jpg", (1080, 1350))


class TestTextMetrics:
    def test_height_meets_five_percent(self, photo: Path) -> None:
        im = Image.open(photo)
        _out, mark, _w = render_badge(im, RenderSpec())
        assert mark.text_height_ratio is not None
        assert mark.text_height_ratio >= 0.05, f"字高仅 {mark.text_height_ratio:.2%}，未达 5%"

    def test_height_scales_with_image(self, tmp_path: Path) -> None:
        """不同尺寸下都应达到 5%，说明是按比例而非固定字号。"""
        for size in [(400, 400), (1080, 1920), (2400, 1600)]:
            p = F.make_png(tmp_path / f"x{size[0]}x{size[1]}.png", size)
            im = Image.open(p)
            _o, mark, _w = render_badge(im, RenderSpec())
            assert mark.text_height_ratio and mark.text_height_ratio >= 0.05, f"{size} 未达标"

    def test_contrast_meets_wcag(self, photo: Path) -> None:
        im = Image.open(photo)
        _out, mark, _w = render_badge(im, RenderSpec())
        assert mark.contrast_ratio is not None
        assert mark.contrast_ratio >= 4.5

    def test_contrast_on_dark_and_light_background(self, tmp_path: Path) -> None:
        """深色底用白字、浅色底用深字，两种情况都必须达标。"""
        for color, name in [((10, 10, 10), "dark.png"), ((245, 245, 245), "light.png")]:
            p = tmp_path / name
            Image.new("RGB", (600, 600), color).save(p)
            im = Image.open(p)
            _o, mark, _w = render_badge(im, RenderSpec())
            assert mark.contrast_ratio and mark.contrast_ratio >= 4.5, f"{name} 对比度不足"


class TestPlacement:
    def test_position_is_edge_corner(self, photo: Path) -> None:
        im = Image.open(photo)
        _out, mark, _w = render_badge(im, RenderSpec())
        assert mark.region == "edge_corner"

    def test_avoids_busy_subject(self, photo: Path) -> None:
        """夹具的中央是深色主体，角标不应落在中央。"""
        im = Image.open(photo)
        _out, mark, _w = render_badge(im, RenderSpec())
        assert mark.bbox is not None
        x0, y0, x1, y1 = mark.bbox
        w, h = im.size
        center = (w // 4 < (x0 + x1) // 2 < w * 3 // 4) and (h // 4 < (y0 + y1) // 2 < h * 3 // 4)
        assert not center, "标识不应落在中央主体区域"

    def test_margin_at_least_five_percent(self, photo: Path) -> None:
        im = Image.open(photo)
        _out, mark, _w = render_badge(im, RenderSpec())
        assert mark.margin_ratio is not None
        assert mark.margin_ratio >= 0.05

    def test_explicit_position_respected(self, photo: Path) -> None:
        im = Image.open(photo)
        _out, mark, _w = render_badge(im, RenderSpec(), position="top-left")
        assert mark.position == "top-left"

    def test_textbar_spans_bottom(self, photo: Path) -> None:
        im = Image.open(photo)
        _out, mark, _w = render_textbar(im, RenderSpec())
        assert mark.kind == "textbar"
        assert mark.bbox is not None
        assert mark.bbox[0] == 0 and mark.bbox[2] == im.width
        assert mark.bbox[3] == im.height

    def test_redundant_corner_adds_second_mark(self, photo: Path) -> None:
        im = Image.open(photo)
        _out, mark, _w = render_badge(im, RenderSpec(redundant_corner=True))
        assert "额外角标" in mark.note


class TestCopy:
    def test_default_text_has_both_elements(self) -> None:
        text = RenderSpec().text
        assert any(t in text for t in ("人工智能", "AI"))
        assert any(t in text for t in ("生成", "合成"))

    def test_narrow_image_falls_back_to_short_copy(self, tmp_path: Path) -> None:
        """极窄图无法容纳长文案时，退化为「AI生成」而不是画出界。"""
        p = tmp_path / "narrow.png"
        Image.new("RGB", (200, 1200), (200, 200, 200)).save(p)
        im = Image.open(p)
        _o, mark, _warns = render_badge(im, RenderSpec())
        assert mark.text
        assert mark.bbox is not None
        assert mark.bbox[2] <= im.width


class TestAspectFit:
    def test_pad_keeps_all_content(self, tmp_path: Path) -> None:
        p = F.make_png(tmp_path / "sq.png", (600, 600))
        im = Image.open(p)
        out = fit_to_aspect(im, 3 / 4, mode="pad")
        assert out.width == 600
        assert out.height == 800

    def test_crop_centers(self, tmp_path: Path) -> None:
        p = F.make_png(tmp_path / "sq.png", (800, 800))
        im = Image.open(p)
        out = fit_to_aspect(im, 16 / 9, mode="crop")
        assert out.width > out.height
        assert abs(out.width / out.height - 16 / 9) < 0.01

    def test_noop_when_already_matching(self, tmp_path: Path) -> None:
        p = F.make_png(tmp_path / "r.png", (600, 800))
        im = Image.open(p)
        out = fit_to_aspect(im, 3 / 4)
        assert out.size == im.size

    def test_presets_are_sane(self) -> None:
        for name, ratio in PLATFORM_ASPECTS.items():
            assert 0 < ratio < 5, f"{name} 比例异常"


class TestCropSurvival:
    def test_reports_physical_limit_honestly(self, photo: Path) -> None:
        """角落标识在激进居中裁切下必然被裁——这是结构性冲突，必须如实报告。"""
        im = Image.open(photo)
        _o, mark, _w = render_badge(im, RenderSpec())
        assert mark.bbox is not None
        results, best = survival_report(mark.bbox, *im.size)
        assert results[0.9] is True, "轻度裁切应存活"
        assert results[0.56] is False, "激进裁切下角落标识会被裁掉（物理限制）"
        assert best == 0.9

    def test_survives_crop_partial_overlap(self) -> None:
        assert survives_crop((10, 10, 50, 50), (0, 0, 100, 100), full_inside=True)
        assert not survives_crop((10, 10, 50, 50), (30, 30, 100, 100), full_inside=True)
        assert survives_crop((10, 10, 50, 50), (30, 30, 100, 100), full_inside=False)

    def test_simulate_crops_is_centered(self) -> None:
        crops = simulate_crops(1000, 1000, (0.8,))
        _ratio, (x0, y0, x1, y1) = crops[0]
        assert (x0, y0) == (100, 100)
        assert (x1, y1) == (900, 900)


class TestContrastMath:
    def test_black_on_white_is_max(self) -> None:
        assert contrast_ratio((0, 0, 0), (255, 255, 255)) == pytest.approx(21.0, abs=0.05)

    def test_same_color_is_one(self) -> None:
        assert contrast_ratio((128, 128, 128), (128, 128, 128)) == pytest.approx(1.0, abs=0.01)


class TestRenderForKind:
    def test_png_text_chunks_preserved(self, tmp_path: Path) -> None:
        """渲染显式标识会重编码，原有文本块必须显式搬运过来（不静默丢失）。"""
        p = F.make_png_with_text_chunks(tmp_path / "d.png")
        assert b"keep-me-please" in p.read_bytes()
        render_for_kind(p, RenderSpec())
        assert b"keep-me-please" in p.read_bytes()

    def test_warns_about_reencoding(self, tmp_path: Path) -> None:
        p = F.make_jpeg(tmp_path / "a.jpg")
        _path, _mark, notes = render_for_kind(p, RenderSpec())
        assert any("重编码" in n.message for n in notes)

    def test_info_notes_are_not_warnings(self, tmp_path: Path) -> None:
        """「已保留元数据」这类信息不能算风险，否则合规素材会被误报为 warn。"""
        p = F.make_jpeg(tmp_path / "a.jpg")
        _path, _mark, notes = render_for_kind(p, RenderSpec())
        info_notes = [n for n in notes if n.severity == "info"]
        assert info_notes
        assert all(n.severity in ("info", "warn") for n in notes)

    def test_fit_aspect_applied(self, tmp_path: Path) -> None:
        p = F.make_png(tmp_path / "sq.png", (600, 600))
        render_for_kind(p, RenderSpec(fit_aspect=3 / 4, fit_mode="pad"))
        im = Image.open(p)
        assert im.height == 800
