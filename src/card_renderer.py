"""Dark-mode 1200x675 (16:9) GitHub info card renderer using Pillow."""

from __future__ import annotations

import re
from pathlib import Path
from typing import List, Tuple

from PIL import Image, ImageDraw, ImageFont

from src.models import CardContent, RepoCandidate

CARD_WIDTH = 1200
CARD_HEIGHT = 675

BG_COLOR = (10, 14, 26)         # #0A0E1A deep obsidian
PANEL_COLOR = (17, 24, 39)      # #111827 slate card
PANEL_BORDER = (38, 50, 74)     # #26324A crisp border
GRID_COLOR = (20, 27, 45)       # subtle background grid
ACCENT_EMERALD = (16, 185, 129) # #10B981 viral growth green
ACCENT_CYAN = (56, 189, 248)    # #38BDF8 sky highlight
ACCENT_AMBER = (245, 158, 11)   # #F59E0B star gold
TEXT_PRIMARY = (248, 250, 252)  # #F8FAFC
TEXT_MUTED = (148, 163, 184)    # #94A3B8
PILL_BG = (30, 41, 59)          # #1E293B

SANS_BOLD_CANDIDATES = (
    "C:/Windows/Fonts/segoeuib.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
)

SANS_REG_CANDIDATES = (
    "C:/Windows/Fonts/segoeui.ttf",
    "C:/Windows/Fonts/arial.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
)

MONO_CANDIDATES = (
    "C:/Windows/Fonts/consolab.ttf",
    "C:/Windows/Fonts/consola.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
)


def _load_font(candidates: Tuple[str, ...], size: int) -> ImageFont.ImageFont:
    for path in candidates:
        if Path(path).exists():
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def _format_stars(stars: int) -> str:
    if stars >= 1000:
        return f"{stars / 1000:.1f}k"
    return str(stars)


def _slugify_repo(full_name: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]+", "_", full_name.replace("/", "__")).strip("_") or "repo"


def _wrap_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.ImageFont,
    max_width: int,
    max_lines: int = 2,
) -> List[str]:
    words = (text or "").split()
    if not words:
        return []
    lines: List[str] = []
    current = words[0]
    for word in words[1:]:
        candidate = f"{current} {word}"
        bbox = draw.textbbox((0, 0), candidate, font=font)
        if (bbox[2] - bbox[0]) <= max_width:
            current = candidate
        else:
            lines.append(current)
            current = word
            if len(lines) >= max_lines:
                break
    if len(lines) < max_lines:
        lines.append(current)
    if len(lines) == max_lines and len(" ".join(lines).split()) < len(words):
        last = lines[-1]
        while len(last) > 4:
            bbox = draw.textbbox((0, 0), last + "...", font=font)
            if (bbox[2] - bbox[0]) <= max_width:
                lines[-1] = last + "..."
                break
            last = last[:-1].rstrip()
    return lines


def _draw_pill(
    draw: ImageDraw.ImageDraw,
    xy: Tuple[int, int],
    text: str,
    font: ImageFont.ImageFont,
    bg: Tuple[int, int, int],
    fg: Tuple[int, int, int],
    border: Tuple[int, int, int] | None = None,
    pad_x: int = 16,
    pad_y: int = 8,
) -> int:
    """Draw a rounded pill badge and return its right-edge X coordinate."""
    x, y = xy
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    w = tw + pad_x * 2
    h = th + pad_y * 2 + 2
    draw.rounded_rectangle(
        [x, y, x + w, y + h],
        radius=h // 2,
        fill=bg,
        outline=border,
        width=1 if border else 0,
    )
    draw.text((x + pad_x, y + pad_y - 1), text, font=font, fill=fg)
    return x + w


def render_repo_card(
    repo: RepoCandidate,
    card: CardContent,
    output_dir: Path = Path("cards"),
) -> Path:
    """Render a 1200x675 dark-mode GitHub info card PNG and return its path."""
    output_dir.mkdir(parents=True, exist_ok=True)
    out_path = output_dir / f"{_slugify_repo(repo.full_name)}.png"

    img = Image.new("RGB", (CARD_WIDTH, CARD_HEIGHT), BG_COLOR)
    draw = ImageDraw.Draw(img)

    # Subtle tech grid background
    for gx in range(0, CARD_WIDTH, 48):
        draw.line([(gx, 0), (gx, CARD_HEIGHT)], fill=GRID_COLOR, width=1)
    for gy in range(0, CARD_HEIGHT, 48):
        draw.line([(0, gy), (CARD_WIDTH, gy)], fill=GRID_COLOR, width=1)

    # Outer card container
    margin = 44
    card_box = [margin, margin, CARD_WIDTH - margin, CARD_HEIGHT - margin]
    draw.rounded_rectangle(
        card_box,
        radius=24,
        fill=PANEL_COLOR,
        outline=PANEL_BORDER,
        width=2,
    )

    # Top accent stripe inside card
    draw.rounded_rectangle(
        [margin + 24, margin + 2, CARD_WIDTH - margin - 24, margin + 7],
        radius=3,
        fill=ACCENT_EMERALD,
    )

    # Load fonts
    f_pill = _load_font(MONO_CANDIDATES, 18)
    f_repo = _load_font(MONO_CANDIDATES, 32)
    f_headline = _load_font(SANS_BOLD_CANDIDATES, 40)
    f_bullet = _load_font(SANS_REG_CANDIDATES, 26)
    f_footer = _load_font(MONO_CANDIDATES, 20)

    inner_x = margin + 44
    inner_right = CARD_WIDTH - margin - 44
    inner_w = inner_right - inner_x

    # Header row: brand pill + star metrics + language pill
    y = margin + 32
    next_x = _draw_pill(
        draw,
        (inner_x, y),
        "GITHUB VIRAL AI",
        f_pill,
        bg=(16, 48, 40),
        fg=ACCENT_EMERALD,
        border=ACCENT_EMERALD,
    )
    next_x = _draw_pill(
        draw,
        (next_x + 14, y),
        f"* {_format_stars(repo.stars)} STARS",
        f_pill,
        bg=(45, 35, 16),
        fg=ACCENT_AMBER,
        border=ACCENT_AMBER,
    )
    if repo.stars_today > 0:
        next_x = _draw_pill(
            draw,
            (next_x + 14, y),
            f"+{repo.stars_today:,} TODAY",
            f_pill,
            bg=(15, 42, 60),
            fg=ACCENT_CYAN,
            border=ACCENT_CYAN,
        )
    if repo.language:
        _draw_pill(
            draw,
            (next_x + 14, y),
            repo.language.upper(),
            f_pill,
            bg=PILL_BG,
            fg=TEXT_PRIMARY,
            border=PANEL_BORDER,
        )

    # Repo full_name + pain-point / replacement badge
    y += 66
    draw.text((inner_x, y), repo.full_name, font=f_repo, fill=ACCENT_CYAN)

    y += 50
    _draw_pill(
        draw,
        (inner_x, y),
        card.badge or "OPEN SOURCE PICK",
        f_pill,
        bg=(25, 35, 55),
        fg=TEXT_PRIMARY,
        border=ACCENT_CYAN,
        pad_x=14,
        pad_y=6,
    )

    # Bold headline (1-2 lines)
    y += 54
    headline_lines = _wrap_text(draw, card.headline, f_headline, inner_w, max_lines=2)
    for line in headline_lines:
        draw.text((inner_x, y), line, font=f_headline, fill=TEXT_PRIMARY)
        y += 50

    # Divider line
    y += 14
    draw.line([(inner_x, y), (inner_right, y)], fill=PANEL_BORDER, width=1)
    y += 24

    # 3 crisp bullet highlights
    for bullet in card.bullets[:3]:
        draw.ellipse([inner_x + 2, y + 10, inner_x + 14, y + 22], fill=ACCENT_EMERALD)
        bullet_lines = _wrap_text(draw, bullet, f_bullet, inner_w - 30, max_lines=1)
        if bullet_lines:
            draw.text((inner_x + 28, y), bullet_lines[0], font=f_bullet, fill=TEXT_MUTED)
        y += 44

    # Footer: clean URL on left, curated tag on right
    footer_y = CARD_HEIGHT - margin - 48
    short_url = repo.url.replace("https://", "")
    draw.text((inner_x, footer_y), short_url, font=f_footer, fill=ACCENT_EMERALD)

    right_label = "DAILY OPEN-SOURCE RADAR"
    rbbox = draw.textbbox((0, 0), right_label, font=f_footer)
    rw = rbbox[2] - rbbox[0]
    draw.text((inner_right - rw, footer_y), right_label, font=f_footer, fill=TEXT_MUTED)

    img.save(out_path, format="PNG", optimize=True)
    card.image_path = str(out_path)
    return out_path
