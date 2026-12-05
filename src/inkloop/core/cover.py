"""封面：米色底 + 思源宋体大字短语 + 地点小字。尺寸为公众号头条封面 2.35:1。"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

log = logging.getLogger(__name__)

SIZE = (900, 383)
BG = (243, 237, 226)
INK = (43, 38, 33)
ACCENT = (163, 62, 45)
TITLE_SIZE, TITLE_MIN_SIZE, TITLE_STEP = 96, 40, 4

# 默认封面字体必须是思源宋体（Source Han Serif CN）。绝不回退到 SimSun/STSong/Noto，
# 否则即使本机装了思源宋体也可能因为候选顺序选错字体。
SOURCE_HAN_SERIF_CANDIDATES = [
    # Windows（常规字重优先；如有 Bold/Light 也可作候选，但 family 仍是思源宋体）
    "C:/Windows/Fonts/SourceHanSerifCN-Regular.otf",
    "C:/Windows/Fonts/SourceHanSerifCN-Regular.ttc",
    "C:/Windows/Fonts/SourceHanSerifCN-Bold.otf",
    # macOS
    "/System/Library/Fonts/Supplemental/SourceHanSerifCN-Regular.otf",
    "/Library/Fonts/SourceHanSerifCN-Regular.otf",
    # Linux 常见安装路径
    "/usr/share/fonts/opentype/source-han-serif/SourceHanSerifCN-Regular.otf",
    "/usr/share/fonts/truetype/source-han-serif/SourceHanSerifCN-Regular.otf",
    "/usr/local/share/fonts/source-han-serif/SourceHanSerifCN-Regular.otf",
]


def find_songti() -> Path | None:
    for c in SOURCE_HAN_SERIF_CANDIDATES:
        p = Path(c)
        if p.is_file():
            return p
    return None


class CoverError(RuntimeError):
    pass


def _font(path: Path, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(path), size=size)


def is_valid_jpeg(path: Path) -> bool:
    try:
        with Image.open(path) as im:
            if im.format != "JPEG":
                return False
            im.load()
            return True
    except (OSError, SyntaxError):
        return False


def make_cover(phrase: str, place: str, out: Path, font_path: Path | None = None) -> Path:
    """生成封面。找不到中文字体就报错：默认字体没有汉字字形，画出来是方框。"""
    font_path = font_path or find_songti()
    if font_path is None:
        raise CoverError(
            f"没有找到思源宋体（Source Han Serif CN）（{sys.platform}），请安装思源宋体 CN"
        )
    img = Image.new("RGB", SIZE, BG)
    draw = ImageDraw.Draw(img)

    # 主短语：按宽度自适应字号
    size = TITLE_SIZE
    big = _font(font_path, size)
    while size > TITLE_MIN_SIZE and draw.textlength(phrase, font=big) > SIZE[0] * 0.8:
        size -= TITLE_STEP
        big = _font(font_path, size)
    w = draw.textlength(phrase, font=big)
    y = SIZE[1] * 0.36
    draw.text(((SIZE[0] - w) / 2, y - size / 2), phrase, font=big, fill=INK)

    # 细线 + 地点
    line_y = y + size * 0.75
    draw.line([(SIZE[0] / 2 - 30, line_y), (SIZE[0] / 2 + 30, line_y)], fill=ACCENT, width=2)
    if place:
        small = _font(font_path, 26)
        sw = draw.textlength(place, font=small)
        draw.text(((SIZE[0] - sw) / 2, line_y + 18), place, font=small, fill=ACCENT)

    # 先写临时文件再原子替换：中途被杀不会留下截断的 cover.jpg 被当成已完成
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".tmp")
    img.save(tmp, "JPEG", quality=92)
    if not is_valid_jpeg(tmp):
        raise CoverError("封面写入后校验失败")
    tmp.replace(out)
    return out
