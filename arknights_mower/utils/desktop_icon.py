"""按实例给桌面/托盘图标叠加数字角标，并在 macOS 运行时替换 Dock 图标。

多开时两个 Mower 用同一张 logo，Dock 与菜单栏里难以分辨。这里以右下角圆形
数字角标区分实例（1、2、3…），角标变体在运行时由现有 logo 即时生成，不新增
资源文件。非 macOS 或缺少 pyobjc 时相关操作安全降级为空操作。
"""

from __future__ import annotations

# 角标底色（红）与描边/文字（白）：彩色菜单栏下清晰，退化为模板剪影时仍有轮廓对比。
_BADGE_BG = (214, 40, 40, 255)
_BADGE_FG = (255, 255, 255, 255)
_FONT_CANDIDATES = (
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "/System/Library/Fonts/PingFang.ttc",
)


def _load_font(size: int):
    from PIL import ImageFont

    for path in _FONT_CANDIDATES:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default(size)


def badge_logo_image(base, variant: int):
    """在 RGBA ``base`` 右下角叠加 ``variant`` 数字的圆形角标，返回新 RGBA 图。

    尺寸、位置按原图边长自适应，非正方形图也能落在右下角而不越界。
    """
    from PIL import Image, ImageDraw

    img = base.convert("RGBA")
    w, h = img.size
    label = str(int(variant))

    diameter = max(24, int(round(min(w, h) * 0.42)))
    # 让角标圆心靠近右下、并完整容纳在原图内。
    cx, cy = int(w * 0.8), int(h * 0.8)
    x1, y1 = cx - diameter // 2, cy - diameter // 2
    x2, y2 = x1 + diameter, y1 + diameter

    layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    draw.ellipse(
        (x1, y1, x2, y2),
        fill=_BADGE_BG,
        outline=_BADGE_FG,
        width=max(2, diameter // 18),
    )

    font = _load_font(int(diameter * 0.7))
    box = draw.textbbox((0, 0), label, font=font)
    tw, th = box[2] - box[0], box[3] - box[1]
    draw.text(
        (cx - tw / 2 - box[0], cy - th / 2 - box[1]),
        label,
        font=font,
        fill=_BADGE_FG,
    )
    img.alpha_composite(layer)
    return img


def load_badged_logo(logo_path, variant):
    """读取 logo 并按 ``variant`` 生成角标图；``variant`` 为空则原样返回。"""
    from PIL import Image

    base = Image.open(logo_path)
    if variant is None:
        return base
    return badge_logo_image(base, variant)


def pil_to_nsimage(pil_image):
    """把 PIL 图转成 NSImage；失败返回 ``None``。"""
    import io

    from Foundation import NSData
    from AppKit import NSImage

    buf = io.BytesIO()
    pil_image.convert("RGBA").save(buf, format="PNG")
    data = buf.getvalue()
    nsdata = NSData.dataWithBytes_length_(data, len(data))
    if nsdata is None:
        return None
    return NSImage.alloc().initWithData_(nsdata)


def set_macos_dock_icon(pil_image) -> bool:
    """运行时替换本进程在 macOS Dock 上的图标。

    非 darwin、传入空图、或缺 pyobjc/AppKit 时静默返回 ``False``，绝不抛出。
    需在 AppKit 已初始化（如 pywebview 窗口启动回调中）后调用才真正生效。
    """
    import sys

    if sys.platform != "darwin" or pil_image is None:
        return False
    try:
        from AppKit import NSApplication

        image = pil_to_nsimage(pil_image)
        if image is None:
            return False
        NSApplication.sharedApplication().setApplicationIconImage_(image)
        return True
    except Exception:
        return False


__all__ = [
    "badge_logo_image",
    "load_badged_logo",
    "pil_to_nsimage",
    "set_macos_dock_icon",
]
