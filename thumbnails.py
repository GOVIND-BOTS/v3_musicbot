"""Dynamic V3 Music player-card thumbnail renderer."""
import asyncio
import logging
import math
import re
import uuid
from io import BytesIO
from pathlib import Path

import aiohttp
from PIL import Image, ImageDraw, ImageFont, ImageOps, ImageFilter

LOGGER = logging.getLogger(__name__)
WIDTH, HEIGHT = 1280, 720
CACHE_DIR = Path("cache")
OUTPUT_PREFIX = "v3thumb_"


def _font(size=28):
    for path in (
        "assets/font.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ):
        try:
            if Path(path).is_file():
                return ImageFont.truetype(path, size)
        except OSError:
            pass
    return ImageFont.load_default()


def _open_image(raw):
    if not raw:
        return None
    try:
        if isinstance(raw, (str, Path)) and Path(raw).is_file():
            return Image.open(raw).convert("RGBA")
        return Image.open(BytesIO(raw)).convert("RGBA")
    except Exception:
        LOGGER.warning("Invalid thumbnail image input", exc_info=True)
        return None


async def _download_video_art(videoid):
    videoid = str(videoid or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{6,20}", videoid):
        return None
    timeout = aiohttp.ClientTimeout(total=18, connect=7)
    headers = {"User-Agent": "Mozilla/5.0"}
    urls = (
        f"https://i.ytimg.com/vi/{videoid}/maxresdefault.jpg",
        f"https://i.ytimg.com/vi/{videoid}/sddefault.jpg",
        f"https://i.ytimg.com/vi/{videoid}/hqdefault.jpg",
        f"https://i.ytimg.com/vi/{videoid}/mqdefault.jpg",
        f"https://i.ytimg.com/vi/{videoid}/default.jpg",
    )
    try:
        async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
            for url in urls:
                try:
                    async with session.get(url) as response:
                        if response.status != 200:
                            continue
                        raw = await response.read()
                        if len(raw) < 2500:
                            continue
                        with Image.open(BytesIO(raw)) as probe:
                            probe.verify()
                        return raw
                except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError):
                    continue
    except Exception:
        LOGGER.warning("Could not download YouTube artwork", exc_info=True)
    return None


def _fit_text(draw, text, font, max_width):
    text = str(text or "Unknown Track").strip()
    while text and draw.textbbox((0, 0), text, font=font)[2] > max_width:
        text = text[:-2].rstrip() + "…"
    return text or "Unknown Track"


def _background():
    image = Image.new("RGB", (WIDTH, HEIGHT))
    pixels = image.load()
    for y in range(HEIGHT):
        for x in range(WIDTH):
            glow = max(0.0, 1 - math.sqrt(((x - 330) / 850) ** 2 + ((y - 120) / 650) ** 2))
            pixels[x, y] = (
                int(22 + 10 * glow),
                int(76 + 55 * glow),
                int(82 + 62 * glow),
            )
    image = image.convert("RGBA")
    bubbles = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    bd = ImageDraw.Draw(bubbles)
    for cx, cy, radius in (
        (290, 125, 115), (415, 180, 95), (570, 110, 75),
        (830, 200, 90), (1040, 160, 165), (1150, 420, 95),
        (180, 500, 110), (340, 620, 125), (730, 610, 85),
    ):
        bd.ellipse((cx-radius, cy-radius, cx+radius, cy+radius),
                   fill=(205, 245, 244, 38), outline=(230, 255, 255, 28), width=3)
    bubbles = bubbles.filter(ImageFilter.GaussianBlur(3))
    image.alpha_composite(bubbles)
    return image


def _rounded_crop(source, size, radius=24, fallback=False):
    width, height = size
    if source is None:
        source = Image.new("RGBA", size, (20, 145, 165, 255))
        d = ImageDraw.Draw(source)
        d.text((width // 2, height // 2), "♪", font=_font(90),
               fill="white", anchor="mm")
    source = ImageOps.fit(source.convert("RGBA"), size,
                          method=Image.Resampling.LANCZOS, centering=(0.5, 0.5))
    mask = Image.new("L", size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, width-1, height-1),
                                            radius=radius, fill=255)
    out = Image.new("RGBA", size, (0, 0, 0, 0))
    out.paste(source, (0, 0), mask)
    return out


def _circle_crop(source, size):
    if source is None:
        source = Image.new("RGBA", (size, size), (15, 30, 45, 255))
        ImageDraw.Draw(source).text((size//2, size//2), "👤",
                                    font=_font(44), fill="white", anchor="mm")
    source = ImageOps.fit(source.convert("RGBA"), (size, size),
                          method=Image.Resampling.LANCZOS)
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size-1, size-1), fill=255)
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    out.paste(source, (0, 0), mask)
    return out


def _render(video_art, requester_avatar, title, duration, views, channel):
    image = _background()
    shadow = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    sd = ImageDraw.Draw(shadow)
    sd.rounded_rectangle((292, 248, 1128, 610), radius=28, fill=(0, 0, 0, 155))
    image.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(18)))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((298, 238, 1120, 600), radius=27,
                           fill=(15, 15, 18, 255), outline=(190, 205, 210, 235), width=5)
    draw.rounded_rectangle((304, 244, 1114, 594), radius=23,
                           outline=(75, 88, 95, 255), width=2)

    # Album artwork on the left.
    art = _rounded_crop(video_art, (262, 262), radius=22)
    image.alpha_composite(art, (338, 282))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((334, 278, 604, 548), radius=25,
                           outline=(150, 230, 238, 210), width=3)

    # Now-playing metal badge.
    draw.rounded_rectangle((618, 216, 802, 258), radius=22,
                           fill=(160, 164, 172, 255), outline=(230, 235, 240, 255), width=3)
    draw.rounded_rectangle((623, 220, 797, 254), radius=18,
                           outline=(90, 95, 105, 255), width=2)
    draw.text((710, 237), "NOW PLAYING", font=_font(20),
              fill=(25, 28, 34, 255), anchor="mm")

    title_font = _font(31)
    safe_title = _fit_text(draw, title, title_font, 475)
    draw.text((650, 292), safe_title, font=title_font, fill=(245, 245, 245, 255))
    draw.line((650, 334, 900, 334), fill=(220, 225, 230, 255), width=3)

    small = _font(19)
    draw.text((650, 355), f"Duration: {duration or 'Unknown'}",
              font=small, fill=(210, 215, 220, 255))
    draw.text((650, 389), f"Views: {views or '—'}",
              font=small, fill=(210, 215, 220, 255))
    if channel:
        channel_text = _fit_text(draw, f"Source: {channel}", _font(16), 330)
        draw.text((650, 423), channel_text, font=_font(16),
                  fill=(160, 190, 195, 255))

    # Metallic progress rail and elapsed/total labels.
    draw.rounded_rectangle((650, 465, 1072, 477), radius=6,
                           fill=(110, 115, 125, 255), outline=(210, 215, 220, 255), width=2)
    draw.ellipse((842, 458, 866, 484), fill=(205, 210, 218, 255),
                 outline=(245, 245, 250, 255), width=2)
    draw.text((650, 490), "00:00", font=_font(15), fill=(190, 195, 200, 255))
    draw.text((1072, 490), str(duration or "00:00"), font=_font(15),
              fill=(190, 195, 200, 255), anchor="ra")

    # Simple metallic playback symbols.
    draw.polygon([(690, 535), (714, 516), (714, 554)], fill=(95, 100, 110, 255),
                 outline=(165, 170, 180, 255))
    draw.rounded_rectangle((760, 516, 770, 554), radius=3,
                           fill=(130, 135, 145, 255), outline=(190, 195, 205, 255))
    draw.rounded_rectangle((778, 516, 788, 554), radius=3,
                           fill=(130, 135, 145, 255), outline=(190, 195, 205, 255))
    draw.polygon([(855, 516), (879, 535), (855, 554)], fill=(95, 100, 110, 255),
                 outline=(165, 170, 180, 255))

    # Requester's actual Telegram profile photo in the glowing circular frame.
    avatar = _circle_crop(requester_avatar, 104)
    image.alpha_composite(avatar, (965, 462))
    draw = ImageDraw.Draw(image)
    draw.ellipse((958, 455, 1076, 573), outline=(95, 220, 245, 255), width=5)
    draw.ellipse((954, 451, 1080, 577), outline=(210, 235, 245, 210), width=2)

    draw.text((338, 568), "V3 MUSIC PLAYER", font=_font(16),
              fill=(185, 195, 200, 255))
    draw.text((1110, 665), "Powered by V3MUSIC GOVIND BOTS",
              font=_font(19), fill=(245, 248, 250, 255), anchor="ra")
    return image.convert("RGB")


def save_requester_avatar(raw, user_id):
    if not raw or not user_id:
        return None
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        target = CACHE_DIR / f"requester_{int(user_id)}.jpg"
        avatar = _open_image(raw)
        if avatar is None:
            return None
        avatar.convert("RGB").save(target, format="JPEG", quality=92, optimize=True)
        return str(target)
    except Exception:
        LOGGER.warning("Could not cache requester avatar", exc_info=True)
        return None


async def get_thumb(
    videoid, title, duration="Unknown", views=0, channel="YouTube",
    bot_name="V3MUSIC", requested_by="Group member",
    requester_avatar=None, design_index=None,
):
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    video_art = _open_image(await _download_video_art(videoid))
    avatar = _open_image(requester_avatar)
    try:
        rendered = _render(video_art, avatar, title, duration, views, channel)
    except Exception:
        LOGGER.exception("V3 Music thumbnail render failed")
        rendered = Image.new("RGB", (WIDTH, HEIGHT), (8, 30, 35))
    output = CACHE_DIR / f"{OUTPUT_PREFIX}{uuid.uuid4().hex}.jpg"
    rendered.save(output, format="JPEG", quality=94, optimize=True)
    _cleanup_cache()
    return str(output)


def _cleanup_cache():
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        files = sorted(CACHE_DIR.glob(OUTPUT_PREFIX + "*.jpg"),
                       key=lambda item: item.stat().st_mtime, reverse=True)
        for old in files[100:]:
            try:
                old.unlink()
            except OSError:
                pass
    except OSError:
        LOGGER.warning("Thumbnail cache cleanup failed", exc_info=True)
