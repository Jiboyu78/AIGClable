"""显式标识渲染（图片 / 视频首帧 / 音频提示文本）。

国标 GB 45438-2025 §5.2 / §5.4 把「用户可明显感知」拆成可测量条件：
- 文字必须同时含「人工智能/AI」+「生成/合成」双要素
- 位于画面的**边或角**
- 文字高度 ≥ 画面最短边长度的 **5%**（按相邻像素相邻行度量，故用墨迹高度而非字号）
- 视频还需在**起始画面**呈现且持续 ≥ 2s

本模块的设计原则：**渲染完立即实测**，把实测值写回 ExplicitMark，
让规则引擎去判定，而不是自己声明「已合规」。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from ..models import ExplicitMark

DEFAULT_TEXT = "人工智能生成合成"


@dataclass(frozen=True)
class RenderNote:
    """渲染过程中的提示。必须带级别，否则「已保留元数据」这类信息会被误报为风险。"""

    message: str
    severity: str = "warn"  # "warn" | "info"
    fix_hint: str | None = None

# 候选位置：四角 + 底部中央（都不遮挡画面中心主体）
CANDIDATE_POSITIONS = ("bottom-right", "bottom-left", "top-right", "top-left", "bottom-center")

# 冗余角标必须落在**真正对角**的位置：同一个角落的上下翻转并不能抗左右对称的居中裁切。
_DIAGONAL = {
    "bottom-right": "top-left",
    "top-left": "bottom-right",
    "bottom-left": "top-right",
    "top-right": "bottom-left",
}

_FONT_CANDIDATES = (
    # macOS
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/System/Library/Fonts/Supplemental/Songti.ttc",
    # Linux
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    # Windows
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/simhei.ttf",
)


@dataclass(frozen=True)
class RenderSpec:
    text: str = DEFAULT_TEXT
    positions: tuple[str, ...] = ("bottom-right",)
    margin_ratio: float = 0.06  # 距边缘下限；实际边距会按 target_crop_ratio 反推放大
    # 目标抗裁切比例：0.9 表示「平台居中裁掉 10% 后标识仍完整」。
    # 需要的边距不是一个常数，而由画面长宽比决定（见 _safe_margin）。
    target_crop_ratio: float = 0.9
    font_path: str | None = None
    min_height_ratio: float = 0.05
    # 抗裁切：额外在另一角补一枚小角标（冗余保证存活）
    redundant_corner: bool = True
    # 抗裁切的根本解法：先把素材调整到平台投放比例，平台侧就不会再裁
    fit_aspect: float | None = None
    fit_mode: str = "pad"  # "pad" 保留全部内容；"crop" 居中裁切


def find_font(explicit: str | None = None) -> tuple[str | None, str]:
    """返回 (path, note)。找不到时返回 (None, note)，由上层给出 warning。"""
    if explicit:
        p = Path(explicit).expanduser()
        if p.is_file():
            return str(p), ""
        return None, f"指定的字体不存在：{explicit}"
    for cand in _FONT_CANDIDATES:
        if Path(cand).is_file():
            return cand, ""
    return None, "未找到中文字体，请安装 fonts-noto-cjk 或用 --font 指定字体"


def _load_font(path: str | None, size: int) -> tuple[ImageFont.FreeTypeFont | ImageFont.ImageFont, bool]:
    if path:
        try:
            return ImageFont.truetype(path, size), True
        except OSError:
            pass
    raise ValueError("无法加载中文字体，请安装 fonts-noto-cjk 或用 --font 指定有效字体")


def _ink_bbox(img: Image.Image, box: tuple[int, int, int, int]) -> tuple[int, int, int, int] | None:
    """测量区域内非背景墨迹的包围盒（相对图片坐标）。"""
    crop = img.crop(box).convert("L")
    # 与区域主色差异大的像素视为墨迹
    hist = crop.histogram()
    dominant = hist.index(max(hist))
    mask = crop.point(lambda v: 255 if abs(v - dominant) > 40 else 0)
    bbox = mask.getbbox()
    if bbox is None:
        return None
    return (box[0] + bbox[0], box[1] + bbox[1], box[0] + bbox[2], box[1] + bbox[3])


def _luminance(rgb: tuple[int, int, int]) -> float:
    def channel(c: int) -> float:
        s = c / 255
        return s / 12.92 if s <= 0.04045 else ((s + 0.055) / 1.055) ** 2.4

    r, g, b = rgb
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def contrast_ratio(fg: tuple[int, int, int], bg: tuple[int, int, int]) -> float:
    l1, l2 = _luminance(fg), _luminance(bg)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def _region_brightness(img: Image.Image, box: tuple[int, int, int, int]) -> tuple[int, int, int]:
    """区域平均亮度。用像素访问而非 getdata()，避免 Pillow 14 的弃用告警。"""
    crop = img.crop(box).convert("RGB").resize((16, 16))
    px = crop.load()
    if px is None:  # Pillow 的 load() 类型标注可为 None，实际不会
        return (128, 128, 128)
    total_r = total_g = total_b = 0
    for y in range(16):
        for x in range(16):
            pixel = px[x, y]
            if not isinstance(pixel, tuple):
                continue
            total_r += pixel[0]
            total_g += pixel[1]
            total_b += pixel[2]
    n = 16 * 16
    return (total_r // n, total_g // n, total_b // n)


def _region_busyness(img: Image.Image, box: tuple[int, int, int, int]) -> float:
    """区域边缘密度，作为「主体占位」的轻量启发式（不引入 CV 依赖）。"""
    crop = img.crop(box).convert("L").resize((48, 48))
    px = crop.load()
    if px is None:
        return 0.0
    total = 0.0
    count = 0
    for y in range(1, 47):
        for x in range(1, 47):
            gx = abs(int(px[x + 1, y]) - int(px[x - 1, y]))  # type: ignore[arg-type]
            gy = abs(int(px[x, y + 1]) - int(px[x, y - 1]))  # type: ignore[arg-type]
            total += math.hypot(gx, gy)
            count += 1
    return (total / count / 255.0) if count else 0.0


def required_margin(width: int, height: int, crop_ratio: float) -> int:
    """反推「在 crop_ratio 居中裁切后仍完整可见」所需的最小边距（像素）。

    居中裁切 r 时，四边各内缩 width*(1-r)/2 与 height*(1-r)/2。
    标识若贴边，被内缩量更大的那一边吃掉 → 边距必须 ≥ max 内缩量。
    这解释了为什么固定 6% 在 3:4 竖图上不够：竖图纵向内缩更大。
    """
    if not (0 < crop_ratio <= 1):
        raise ValueError("crop_ratio 必须在 (0, 1] 区间")
    inset = max(width, height) * (1 - crop_ratio) / 2
    return math.ceil(inset)


def _safe_margin(width: int, height: int, spec: RenderSpec, short_side: int) -> tuple[int, float]:
    """返回 (像素边距, 实际边距占最短边比例)。取「规范下限」与「抗裁切所需」的较大者。"""
    floor_px = round(short_side * spec.margin_ratio)
    need_px = required_margin(width, height, spec.target_crop_ratio)
    margin = max(floor_px, need_px + 2)  # +2px 缓冲，避免恰好等于边界时被判为出界
    if margin * 2 >= min(width, height):
        # 极端长宽比会让边距反噬画面，退回到规范下限并如实提示
        margin = floor_px
    return margin, margin / short_side


def _place(w: int, h: int, bw: int, bh: int, position: str, margin: int) -> tuple[int, int]:
    if position == "bottom-right":
        return w - bw - margin, h - bh - margin
    if position == "bottom-left":
        return margin, h - bh - margin
    if position == "top-right":
        return w - bw - margin, margin
    if position == "top-left":
        return margin, margin
    return (w - bw) // 2, h - bh - margin  # bottom-center


def _suggest_fill(img: Image.Image, box: tuple[int, int, int, int]) -> tuple[tuple[int, int, int], tuple[int, int, int]]:
    """按背景亮度选前景/底色，保证对比度 ≥ 4.5。"""
    bg = _region_brightness(img, box)
    if _luminance(bg) < 0.5:
        fg, chip = (255, 255, 255), (0, 0, 0)
    else:
        fg, chip = (17, 17, 17), (255, 255, 255)
    return fg, chip


def render_badge(
    src: Image.Image,
    spec: RenderSpec,
    *,
    position: str | None = None,
    auto_avoid: bool = True,
) -> tuple[Image.Image, ExplicitMark, list[RenderNote]]:
    """在图片上渲染显式标识，返回 (新图, 实测标记, 警告列表)。

    不修改入参对象。任何指标不达标都只记录在警告里，最终由规则引擎判定。
    """
    warnings: list[RenderNote] = []
    img = src.convert("RGB").copy()
    w, h = img.size
    short_side = min(w, h)

    font_path, font_note = find_font(spec.font_path)
    if font_note:
        raise ValueError(font_note)

    # 目标字号：按 5% 短边起步，用实际墨迹高度反推校正
    target_ink = math.ceil(short_side * spec.min_height_ratio)
    size = max(8, int(target_ink * 1.34))
    font, is_ttf = _load_font(font_path, size)
    if not is_ttf:
        warnings.append(RenderNote("使用内置位图字体，无法保证字高达标", "warn", "用 --font 指定支持中文的字体路径"))

    margin, margin_ratio = _safe_margin(w, h, spec, short_side)

    def measure(text: str, fnt: ImageFont.FreeTypeFont | ImageFont.ImageFont) -> tuple[int, int]:
        """返回文字墨迹的 (宽, 高)，单位像素。textbbox 返回浮点，必须显式取整。

        用固定小画布测量而不是全尺寸图：全尺寸 RGB 画布在 4000px 图上
        每次循环要分配几十 MB，且墨迹尺寸与画布大小无关。
        """
        probe_w = max(64, chip_guess[0])
        probe_h = max(64, chip_guess[1])
        tmp = Image.new("RGB", (probe_w, probe_h), (0, 0, 0))
        bbox = ImageDraw.Draw(tmp).textbbox((0, 0), text, font=fnt)
        return round(bbox[2] - bbox[0]), round(bbox[3] - bbox[1])

    # 预估画布：按 5% 短边起步的字高，再放宽 4 倍给长文案
    chip_guess = (max(64, int(short_side * 0.05 * 4 * len(spec.text))), max(64, short_side // 4))
    tw, th = measure(spec.text, font)
    # 校正：让墨迹高度 ≥ 目标值
    for _ in range(6):
        if th >= target_ink:
            break
        size = int(size * 1.12) + 1
        font, is_ttf = _load_font(font_path, size)
        tw, th = measure(spec.text, font)
    if tw > w * 0.9:
        # 文字过宽，改为只保留「AI生成」短文案，保合规优于保完整
        warnings.append(
            RenderNote("标识文案过宽，已退化为短文案「AI生成」以保证尺寸合规", "info")
        )
        short = "AI生成"
        tw, th = measure(short, font)
        text = short
    else:
        text = spec.text

    pad = max(4, round(short_side * 0.012))
    chip_w, chip_h = tw + pad * 2, th + pad * 2

    chosen = position or spec.positions[0]
    if auto_avoid and position is None:
        scored: list[tuple[float, str]] = []
        for cand in spec.positions:
            x, y = _place(w, h, chip_w, chip_h, cand, margin)
            busy = _region_busyness(img, (x, y, x + chip_w, y + chip_h))
            scored.append((busy, cand))
        scored.sort()
        chosen = scored[0][1]

    x, y = _place(w, h, chip_w, chip_h, chosen, margin)
    fg, chip = _suggest_fill(img, (x, y, x + chip_w, y + chip_h))
    cr = contrast_ratio(fg, chip)
    if cr < 4.5:
        # 强制拉满对比：纯黑底纯白字
        chip, fg = (0, 0, 0), (255, 255, 255)
        cr = contrast_ratio(fg, chip)

    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    od.rounded_rectangle(
        (x, y, x + chip_w, y + chip_h), radius=max(2, pad // 2), fill=(*chip, 214)
    )
    img = Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB")
    draw = ImageDraw.Draw(img)
    left, top, _, _ = draw.textbbox((0, 0), text, font=font)
    text_origin = (x + pad - left, y + pad - top)
    draw.text(text_origin, text, font=font, fill=fg)

    ink = _ink_bbox(img, (x, y, x + chip_w, y + chip_h))
    ink_h = (ink[3] - ink[1]) if ink else th
    height_ratio = ink_h / short_side

    # 抗裁切：在**对角**再补一枚。
    # 注意：必须是真正对角（bottom-right ↔ top-left），不能只翻转上下。
    # 若两枚都落在同一侧（如都靠左），任何左右对称的居中裁切都会同时裁掉它们，
    # 冗余就完全失效——这是肉眼核对渲染结果时发现的真实缺陷。
    second: str | None = None
    if spec.redundant_corner and chosen in _DIAGONAL:
        second = _DIAGONAL[chosen]
        if w >= 320 and h >= 320:
            sx, sy = _place(w, h, chip_w, chip_h, second, margin)
            overlay2 = Image.new("RGBA", img.size, (0, 0, 0, 0))
            od2 = ImageDraw.Draw(overlay2)
            od2.rounded_rectangle(
                (sx, sy, sx + chip_w, sy + chip_h), radius=max(2, pad // 2), fill=(*chip, 190)
            )
            img = Image.alpha_composite(img.convert("RGBA"), overlay2).convert("RGB")
            ImageDraw.Draw(img).text((sx + pad - left, sy + pad - top), text, font=font, fill=fg)

    region = "edge_corner" if chosen != "bottom-center" else "edge"
    mark = ExplicitMark(
        kind="badge",
        rendered=True,
        text=text,
        bbox=(x, y, x + chip_w, y + chip_h),
        text_height_ratio=round(height_ratio, 4),
        contrast_ratio=round(cr, 2),
        margin_ratio=round(margin_ratio, 4),
        position=chosen,
        region=region,
        note=("额外角标：" + second) if second else "",
    )
    return img, mark, warnings


def render_textbar(src: Image.Image, spec: RenderSpec) -> tuple[Image.Image, ExplicitMark, list[RenderNote]]:
    """底部整幅文字条：主体避让失败时的兜底方案（牺牲美观保合规）。"""
    warnings: list[RenderNote] = []
    img = src.convert("RGB").copy()
    w, h = img.size
    short_side = min(w, h)
    font_path, font_note = find_font(spec.font_path)
    if font_note:
        raise ValueError(font_note)

    target_ink = math.ceil(short_side * spec.min_height_ratio)
    size = max(8, int(target_ink * 1.34))
    font, is_ttf = _load_font(font_path, size)
    if not is_ttf:
        warnings.append(RenderNote("使用内置位图字体，无法保证字高达标", "warn", "用 --font 指定支持中文的字体路径"))

    tmp = Image.new("RGB", (w, h), (0, 0, 0))

    def _text_size(fnt: ImageFont.FreeTypeFont | ImageFont.ImageFont) -> tuple[int, int]:
        bb = ImageDraw.Draw(tmp).textbbox((0, 0), spec.text, font=fnt)
        return round(bb[2] - bb[0]), round(bb[3] - bb[1])

    tw, th = _text_size(font)
    for _ in range(6):
        if th >= target_ink:
            break
        size = int(size * 1.12) + 1
        font, is_ttf = _load_font(font_path, size)
        tw, th = _text_size(font)

    band_h = th + max(6, int(short_side * 0.03))
    overlay = Image.new("RGBA", (w, band_h), (0, 0, 0, 200))
    img_rgba = img.convert("RGBA")
    img_rgba.paste(overlay, (0, h - band_h), overlay)
    img = img_rgba.convert("RGB")
    left, top, _, _ = ImageDraw.Draw(img).textbbox((0, 0), spec.text, font=font)
    ImageDraw.Draw(img).text(((w - tw) // 2 - left, h - band_h + (band_h - th) // 2 - top), spec.text, font=font, fill=(255, 255, 255))

    ink = _ink_bbox(img, (0, h - band_h, w, h))
    ink_h = (ink[3] - ink[1]) if ink else th
    mark = ExplicitMark(
        kind="textbar",
        rendered=True,
        text=spec.text,
        bbox=(0, h - band_h, w, h),
        text_height_ratio=round(ink_h / short_side, 4),
        contrast_ratio=round(contrast_ratio((255, 255, 255), (0, 0, 0)), 2),
        margin_ratio=0.0,
        position="bottom-bar",
        region="edge",
        note="整幅文字条，紧贴下边缘",
    )
    return img, mark, warnings


def _preserved_metadata(im: Image.Image) -> dict[str, object]:
    """在重编码前抓取原有元数据，避免渲染显式标识时静默丢失。

    这是方案 §7 R4 的直接防线：图片编辑动作（叠字）会重编码，
    若不显式搬运元数据，原有 EXIF/ICC/文本块会在用户不知情时消失。
    """
    meta: dict[str, object] = {}
    info = getattr(im, "info", {}) or {}
    exif = info.get("exif")
    if exif:
        meta["exif"] = exif
    icc = info.get("icc_profile")
    if icc:
        meta["icc_profile"] = icc
    dpi = info.get("dpi")
    if dpi:
        meta["dpi"] = dpi
    return meta


def _collect_png_text(im: Image.Image) -> list[tuple[str, str]]:
    """从 PNG 原始信息中读取文本块内容（Pillow 会把 tEXt 键直接放进 im.info）。"""
    info = getattr(im, "info", {}) or {}
    skip = {
        "exif", "icc_profile", "dpi", "transparency", "gamma", "aspect",
        "interlace", "compression", "srgb", "chromaticity", "jfif",
        "jfif_version", "jfif_unit", "jfif_density", "progressive",
        "progression", "loop", "duration", "background",
    }
    out: list[tuple[str, str]] = []
    for key, value in info.items():
        if key in skip or not isinstance(value, str):
            continue
        out.append((key, value))
    return out


def render_for_kind(
    path: Path, spec: RenderSpec, *, style: str = "badge", out_path: Path | None = None
) -> tuple[Path, ExplicitMark, list[RenderNote]]:
    """按样式渲染图片；写回原路径或指定输出路径。

    **会重编码像素**（叠字无法避免），因此显式搬运原有元数据，并在警告中说明。
    """
    with Image.open(path) as src:
        src.load()
        im: Image.Image = src
        if spec.fit_aspect:
            im = fit_to_aspect(im, spec.fit_aspect, mode=spec.fit_mode)
        meta = _preserved_metadata(im)
        png_texts = _collect_png_text(im) if path.suffix.lower() == ".png" else []
        if style == "textbar":
            out, mark, warns = render_textbar(im, spec)
        else:
            out, mark, warns = render_badge(im, spec)
    warns = list(warns)

    target = out_path or path
    suffix = target.suffix.lower()
    save_kwargs: dict[str, object] = dict(meta)

    if suffix in (".jpg", ".jpeg", ".jpe"):
        save_kwargs.update({"quality": 95, "subsampling": 0})
        if "exif" not in save_kwargs:
            warns.append(RenderNote("原图无 EXIF，输出不包含 EXIF（不影响像素内容）", "info"))
    elif suffix == ".png":
        from PIL import PngImagePlugin

        pnginfo = PngImagePlugin.PngInfo()
        for key, value in png_texts:
            pnginfo.add_text(key, value)
        if png_texts:
            save_kwargs["pnginfo"] = pnginfo
    elif suffix == ".webp":
        save_kwargs.update({"quality": 95, "method": 4})

    # EXIF 只对 JPEG/WebP/TIFF 有效，PNG 会被忽略而不报错
    if suffix == ".png":
        save_kwargs.pop("exif", None)

    if spec.fit_aspect:
        warns.append(
            RenderNote(
                f"已把画面调整为 {spec.fit_aspect:.3f}:1（{spec.fit_mode}），"
                "使其符合平台投放比例，平台侧将不再二次裁切",
                "info",
            )
        )
    out.save(target, **save_kwargs)  # type: ignore[arg-type]
    if png_texts:
        warns.append(
            RenderNote(f"已保留原 PNG 文本块 {len(png_texts)} 项：{', '.join(k for k, _ in png_texts)}", "info")
        )
    warns.append(
        RenderNote("显式标识需重编码像素（JPEG quality 95）；隐式标识在重编码之后写入，不受影响", "info")
    )
    return target, mark, warns


def simulate_crops(width: int, height: int, ratios: tuple[float, ...] = (0.9, 0.8, 0.75, 0.67, 0.56)) -> list[tuple[float, tuple[int, int, int, int]]]:
    """模拟平台居中裁切，返回 [(比例, 保留区域)]，用于抗裁切存活测试。"""
    out = []
    for ratio in ratios:
        cw, ch = int(width * ratio), int(height * ratio)
        x0, y0 = (width - cw) // 2, (height - ch) // 2
        out.append((ratio, (x0, y0, x0 + cw, y0 + ch)))
    return out


def survives_crop(
    bbox: tuple[int, int, int, int], crop: tuple[int, int, int, int], *, full_inside: bool = True
) -> bool:
    """标识是否仍在裁切后的画面内。full_inside=True 要求整块完整保留。"""
    x0, y0, x1, y1 = bbox
    cx0, cy0, cx1, cy1 = crop
    if full_inside:
        return x0 >= cx0 and y0 >= cy0 and x1 <= cx1 and y1 <= cy1
    return not (x1 <= cx0 or x0 >= cx1 or y1 <= cy0 or y0 >= cy1)

def survival_report(
    bbox: tuple[int, int, int, int], width: int, height: int, *, ratios: tuple[float, ...] | None = None
) -> tuple[dict[float, bool], float | None]:
    """返回 ({裁切比例: 是否完整存活}, 能存活的最激进比例)。

    诚实记录物理限制：位于画面角落的标识，在「居中裁切掉 44% 面积」时必然被裁掉。
    国标要求标识在「边或角」，平台又会居中裁切——这两者存在结构性冲突，
    任何工具都无法同时满足「贴角」与「抗 0.56 裁切」。因此这里只如实测量，
    不为了让指标好看而挪动标识位置。
    """
    crops = simulate_crops(width, height, ratios) if ratios else simulate_crops(width, height)
    results = {ratio: survives_crop(bbox, crop, full_inside=True) for ratio, crop in crops}
    survived = [r for r, ok in results.items() if ok]
    return results, (min(survived) if survived else None)


def fit_to_aspect(
    im: Image.Image, aspect: float, *, mode: str = "crop", fill: tuple[int, int, int] = (255, 255, 255)
) -> Image.Image:
    """把图片调整到目标宽高比（aspect = 宽/高）。

    mode="crop"：居中裁切（保持像素原始，不重采样，信息有损但无插值模糊）
    mode="pad" ：补边（保留全部内容，平台不会再裁，但会出现留白）

    **这是「抗裁切」的正确解法**：若素材本身已是平台的投放比例，
    平台侧就不会再裁切，贴在角落的标识自然存活。
    """
    w, h = im.size
    target_w_over_h = aspect
    current = w / h
    if abs(current - target_w_over_h) < 1e-4:
        return im

    if mode == "crop":
        if current > target_w_over_h:
            new_w = round(h * target_w_over_h)
            x0 = (w - new_w) // 2
            return im.crop((x0, 0, x0 + new_w, h))
        new_h = round(w / target_w_over_h)
        y0 = (h - new_h) // 2
        return im.crop((0, y0, w, y0 + new_h))

    # pad
    if current > target_w_over_h:
        new_h = round(w / target_w_over_h)
        canvas = Image.new("RGB", (w, new_h), fill)
        canvas.paste(im.convert("RGB"), (0, (new_h - h) // 2))
        return canvas
    new_w = round(h * target_w_over_h)
    canvas = Image.new("RGB", (new_w, h), fill)
    canvas.paste(im.convert("RGB"), ((new_w - w) // 2, 0))
    return canvas


PLATFORM_ASPECTS: dict[str, float] = {
    # 小红书常见投放比例
    "xiaohongshu-3:4": 3 / 4,
    "xiaohongshu-1:1": 1.0,
    # 公众号图文：封面 2.35:1、正文图 16:9
    "wechat-cover": 2.35,
    "wechat-16:9": 16 / 9,
    "wechat-1:1": 1.0,
}
