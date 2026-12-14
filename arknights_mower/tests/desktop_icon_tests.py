"""桌面/托盘数字角标图标工具的离线单测。"""

from __future__ import annotations

import pytest

from arknights_mower.utils.desktop_icon import (
    badge_logo_image,
    load_badged_logo,
    set_macos_dock_icon,
)


def _plain_logo(size=256):
    from PIL import Image

    # 全透明底 + 中央不透明方块，模拟 logo 主体，角标区应为透明。
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    from PIL import ImageDraw

    ImageDraw.Draw(img).rectangle(
        (size // 4, size // 4, size - size // 4, size - size // 4),
        fill=(10, 120, 220, 255),
    )
    return img


def test_badge_keeps_size_and_mode():
    base = _plain_logo()
    out = badge_logo_image(base, 1)
    assert out.size == base.size
    assert out.mode == "RGBA"


def test_badge_draws_in_corner_region():
    base = _plain_logo()
    out = badge_logo_image(base, 1)
    w, h = base.size
    # 角标圆心落在右下 0.8 处，原图为透明 → 加角标后该点应被填充。
    assert out.getpixel((int(w * 0.8), int(h * 0.8)))[3] > 0
    # 原图透明底不被就地修改。
    assert base.getpixel((int(w * 0.8), int(h * 0.8)))[3] == 0


def test_different_variants_differ():
    base = _plain_logo()
    one = badge_logo_image(base, 1)
    two = badge_logo_image(base, 2)
    assert one.tobytes() != two.tobytes()


def test_load_badged_logo_none_returns_base(tmp_path):
    from PIL import Image

    src = Image.new("RGBA", (64, 64), (200, 30, 30, 255))
    p = tmp_path / "logo.png"
    src.save(p)
    out = load_badged_logo(p, None)
    assert out.size == (64, 64)
    # 无角标时应与原图逐像素一致。
    assert out.convert("RGBA").tobytes() == src.convert("RGBA").tobytes()


def test_load_badged_logo_variant_bakes(tmp_path):
    from PIL import Image

    src = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    p = tmp_path / "logo.png"
    src.save(p)
    out = load_badged_logo(p, 5)
    assert out.convert("RGBA").getpixel((int(64 * 0.8), int(64 * 0.8)))[3] > 0


def test_set_macos_dock_icon_none_is_safe_noop():
    # 空图一律安全返回 False，不抛异常。
    assert set_macos_dock_icon(None) is False


def test_set_macos_dock_icon_accepts_valid_image_without_raising():
    # 无论平台/依赖是否支持，函数都不得抛异常。
    assert set_macos_dock_icon(_plain_logo(48)) in (True, False)


def test_conf_icon_variant_bounds():
    from arknights_mower.utils.config.conf import Conf

    wv = Conf.WebViewConf
    assert wv().icon_variant is None
    assert wv(icon_variant=3).icon_variant == 3
    with pytest.raises(Exception):
        wv(icon_variant=0)
    with pytest.raises(Exception):
        wv(icon_variant=10)
