"""Lossless mobile question cards. Paths are relative to the application, not cwd.

Public interface: render_question(question, position, total, title, selected=None,
                                  review=False) -> PNG bytes.
position is 1-based; selected and question['correct'] are 0-based indexes.
No assets are fetched from the network and no official illustration is redrawn.
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from io import BytesIO
from pathlib import Path
import math
import warnings

from PIL import Image, ImageDraw, ImageFont, ImageOps

ROOT = Path(__file__).resolve().parent
FONTDIR = ROOT / "assets" / "fonts"
W, LEFT, RIGHT = 1080, 60, 1020
BG, INK, SOFT, BLUE = "#F5F5F7", "#19191D", "#575A62", "#0066CC"
WHITE, RULE = "#FFFFFF", "#DCDDE2"
GREEN, RED = "#146342", "#A42C35"
PROJECT_IMAGE_TYPES = {"JPEG", "PNG", "WEBP", "GIF", "BMP"}
MAX_SOURCE_PIXELS = 24_000_000


@lru_cache(maxsize=64)
def _font(size: int, bold: bool = False):
    filename = "Inter_700Bold.ttf" if bold else "Inter_400Regular.ttf"
    return ImageFont.truetype(str(FONTDIR / filename), size)


def _line_height(f):
    ascent, descent = f.getmetrics()
    return int(math.ceil(max((ascent + descent) * 1.02, f.size * 1.23)))


def _wrap(value: str, f, width: int) -> list[str]:
    """Wrap by rendered pixel width; split even unbroken long tokens."""
    out: list[str] = []
    for para in str(value).strip().splitlines() or [""]:
        current = ""
        for word in para.split():
            trial = (current + " " + word) if current else word
            if f.getlength(trial) <= width:
                current = trial
                continue
            if current:
                out.append(current)
            current = ""
            if f.getlength(word) <= width:
                current = word
                continue
            for ch in word:
                if current and f.getlength(current + ch) > width:
                    out.append(current)
                    current = ""
                current += ch
        out.append(current)
    return out


def _draw_lines(draw, x, y, lines, f, fill):
    step = _line_height(f)
    for i, line in enumerate(lines):
        draw.text((x, y + i * step), line, font=f, fill=fill, anchor="la")


def _photo(rel: str) -> Image.Image:
    supplied = Path(rel)
    if supplied.is_absolute():
        raise ValueError("Illustration must be a project-relative path")
    path = (ROOT / supplied).resolve()
    if not path.is_relative_to(ROOT):
        raise ValueError("Illustration path leaves the project")
    if path.stat().st_size > 32_000_000:
        raise ValueError("Illustration file exceeds the input limit")
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(path) as src:
            if src.format not in PROJECT_IMAGE_TYPES:
                raise ValueError("Expected a raster illustration")
            if src.width * src.height > MAX_SOURCE_PIXELS:
                raise ValueError("Illustration dimensions exceed the input limit")
            rgba = ImageOps.exif_transpose(src).convert("RGBA")
            try:
                original = Image.new("RGB", rgba.size, WHITE)
                original.paste(rgba, mask=rgba.getchannel("A"))
            finally:
                rgba.close()
    # Full original bounds are retained, including any labels and attribution.
    k = min(908 / original.width, 740 / original.height)
    target = tuple(max(1, round(d * k)) for d in original.size)
    photo = original.resize(target, Image.Resampling.LANCZOS)
    original.close()
    return photo


@dataclass
class _Choice:
    text: list[str]
    label: str
    height: int
    state: str


@dataclass
class _Layout:
    title_font: object
    qfont: object
    afont: object
    title: list[str]
    qlines: list[str]
    choices: list[_Choice]
    panel_top: int
    panel_bottom: int
    answer_top: int
    height: int


def _layout(q, title, photo, selected, review, scale) -> _Layout:
    tf = _font(max(19, round(28 * scale)), True)
    qf = _font(max(23, round(50 * scale)), True)
    af = _font(max(21, round(37 * scale)))
    titlelines = _wrap(title or "Тренировка", tf, RIGHT - LEFT - 1)
    qlines = _wrap(q["question"], qf, 868)
    panel_top = 150 + len(titlelines) * _line_height(tf) + 22
    panel_bottom = panel_top + 35 + len(qlines) * _line_height(qf) + 32
    if photo is not None:
        panel_bottom += 18 + photo.height + 4
    answer_top = panel_bottom + 84
    choices = []
    for i, answer in enumerate(q["options"]):
        state, label = "default", ""
        if review and i == q["correct"]:
            state = "correct"
            label = "ВАШ ОТВЕТ  ·  ВЕРНО" if selected == i else "ВЕРНЫЙ ОТВЕТ"
        elif review and selected == i:
            state, label = "wrong", "ВАШ ОТВЕТ  ·  ОШИБКА"
        elif not review and selected == i:
            state, label = "marked", "ВЫБРАНО"
        lines = _wrap(answer, af, 792)
        h = max(99, 44 + len(lines) * _line_height(af) + (34 if label else 0))
        choices.append(_Choice(lines, label, h, state))
    height = answer_top + sum(c.height + 14 for c in choices) + 76
    return _Layout(tf, qf, af, titlelines, qlines, choices, panel_top,
                   panel_bottom, answer_top, height)


def render_question(question: dict, position: int, total: int, title: str,
                    selected: int | None = None, review: bool = False) -> bytes:
    """Compose the card. The caller should keep full explanations in message text."""
    if not (isinstance(total, int) and isinstance(position, int) and
            1 <= position <= total):
        raise ValueError("Expected a 1-based position within total")
    options = question["options"]
    if not isinstance(options, (list, tuple)) or not 2 <= len(options) <= 12:
        raise ValueError("Expected 2–12 answer options")
    if not isinstance(question["question"], str) or not question["question"].strip():
        raise ValueError("Question is empty")
    if not all(isinstance(s, str) and s.strip() for s in options):
        raise ValueError("Blank answer option")
    if not (type(question["correct"]) is int and 0 <= question["correct"] < len(options)):
        raise ValueError("Invalid correct answer index")
    if selected is not None and not (type(selected) is int and 0 <= selected < len(options)):
        raise ValueError("Invalid selected answer index")

    photo = _photo(question["image"]) if question.get("image") else None
    try:
        for scale in (1, .92, .84, .74, .63, .53, .47):
            grid = _layout(question, title, photo, selected, review, scale)
            if W + grid.height <= 9990 and max(grid.height, W) <= 20 * min(grid.height, W):
                break
        else:
            raise ValueError("Text cannot fit in a single Telegram photo legibly")
        canvas = Image.new("RGB", (W, grid.height), BG)
        d = ImageDraw.Draw(canvas)

        # Header: a single blue lane marker, one editorial line and a progress strip.
        d.rounded_rectangle((60, 42, 107, 89), radius=13, fill=BLUE)
        d.line((72, 76, 80, 55), fill=WHITE, width=3)
        d.line((94, 76, 86, 55), fill=WHITE, width=3)
        d.line((83, 75, 83, 70), fill=WHITE, width=2)
        d.line((83, 66, 83, 63), fill=WHITE, width=2)
        brand = "ПДД / ПРАКТИКА"
        brand_font = _font(23, True)
        d.text((126, 67), brand, font=brand_font, fill=INK, anchor="lm")
        brand_x = 126 + int(brand_font.getlength(brand)) + 15
        d.text((brand_x, 67), "by loonya", font=_font(22), fill=SOFT, anchor="lm")
        d.text((RIGHT, 67), f"{position:02d} / {total:02d}",
               font=_font(27, True), fill=BLUE, anchor="rm")
        d.rounded_rectangle((LEFT, 112, RIGHT, 119), radius=4, fill="#E0E2E6")
        progress = max(8, round((RIGHT - LEFT) * position / total))
        d.rounded_rectangle((LEFT, 112, LEFT + progress, 119), radius=4, fill=BLUE)
        _draw_lines(d, LEFT, 150, grid.title, grid.title_font, SOFT)

        d.rounded_rectangle((LEFT, grid.panel_top, RIGHT, grid.panel_bottom),
                            radius=35, fill=WHITE, outline=RULE, width=2)
        _draw_lines(d, 104, grid.panel_top + 35, grid.qlines, grid.qfont, INK)
        if photo is not None:
            canvas.paste(photo, ((W - photo.width) // 2, grid.panel_bottom - 36 - photo.height))
        label_y = grid.panel_bottom + 50
        d.text((LEFT + 1, label_y), "ВАРИАНТЫ ОТВЕТА", font=_font(22, True),
               fill=SOFT, anchor="lm")
        d.line((330, label_y + 1, RIGHT, label_y + 1), fill=RULE, width=2)

        y = grid.answer_top
        colors = {
            "default": (WHITE, RULE, "#EDF0F4", INK, SOFT),
            "marked": ("#F2F7FF", BLUE, BLUE, WHITE, BLUE),
            "correct": ("#EFF8F3", "#40956B", GREEN, WHITE, GREEN),
            "wrong": ("#FFF3F3", "#CF7880", RED, WHITE, RED),
        }
        for i, c in enumerate(grid.choices):
            fill, border, badge_fill, n_ink, tag = colors[c.state]
            d.rounded_rectangle((LEFT, y, RIGHT, y + c.height), radius=24,
                                fill=fill, outline=border, width=2 if c.state == "default" else 3)
            mid_y = y + c.height // 2
            d.rounded_rectangle((84, mid_y - 26, 136, mid_y + 26), radius=17, fill=badge_fill)
            d.text((110, mid_y), str(i + 1), font=_font(29, True), fill=n_ink, anchor="mm")
            block = len(c.text) * _line_height(grid.afont) + (34 if c.label else 0)
            ay = y + (c.height - block) // 2
            if c.label:
                d.text((160, ay), c.label, font=_font(20, True), fill=tag, anchor="la")
                ay += 34
            _draw_lines(d, 160, ay, c.text, grid.afont, INK)
            y += c.height + 14
        note = ("Разбор ответа" if review else
                "Ответьте кнопкой под карточкой")
        d.text((LEFT, grid.height - 46), note, font=_font(23), fill=SOFT, anchor="lm")
        d.text((RIGHT, grid.height - 46), "ПДД  /  РФ", font=_font(21, True),
               fill=SOFT, anchor="rm")
        with BytesIO() as buf:
            canvas.save(buf, format="PNG", optimize=False, compress_level=5)
            data = buf.getvalue()
        canvas.close()
        if len(data) >= 10_000_000:
            raise ValueError("Card is too large for sendPhoto")
        return data
    finally:
        if photo is not None:
            photo.close()
