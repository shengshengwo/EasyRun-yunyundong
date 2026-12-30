"""从 EasyRun 原有图标生成 Android 启动图标和通知图标（需要 Pillow）。"""
from __future__ import annotations

from pathlib import Path

from PIL import Image


PROJECT = Path(__file__).resolve().parents[1]
SOURCE = PROJECT.parent / "easyrun" / "web" / "static" / "assets" / "app-icon.png"
RES = PROJECT / "app" / "src" / "main" / "res"


def transparent_logo() -> Image.Image:
    """把原图的纯黑背景还原为透明度，保留渐变标志和抗锯齿边缘。"""
    source = Image.open(SOURCE).convert("RGB")
    pixels: list[tuple[int, int, int, int]] = []
    for red, green, blue in source.get_flattened_data():
        peak = max(red, green, blue)
        if peak == 0:
            pixels.append((0, 0, 0, 0))
            continue
        # 原图是黑底上的渐变标志：按峰值归一化，叠回深色背景时保持原有观感。
        pixels.append((round(red * 255 / peak), round(green * 255 / peak),
                       round(blue * 255 / peak), peak))
    result = Image.new("RGBA", source.size)
    result.putdata(pixels)
    alpha = result.getchannel("A")
    return result.crop(alpha.getbbox())


def main() -> None:
    legacy = Image.open(SOURCE).convert("RGB")
    for bucket, size in {
        "mdpi": 48, "hdpi": 72, "xhdpi": 96, "xxhdpi": 144, "xxxhdpi": 192,
    }.items():
        target = RES / f"mipmap-{bucket}" / "ic_launcher.png"
        legacy.resize((size, size), Image.Resampling.LANCZOS).save(target, optimize=True)

    logo = transparent_logo()
    # 自适应图标前景层是 108dp；xxxhdpi 下为 432px。标志控制在圆形安全区内。
    foreground = Image.new("RGBA", (432, 432), (0, 0, 0, 0))
    width = 224
    height = round(logo.height * width / logo.width)
    resized = logo.resize((width, height), Image.Resampling.LANCZOS)
    foreground.alpha_composite(resized, ((432 - width) // 2, (432 - height) // 2))
    foreground.save(RES / "drawable-xxxhdpi" / "ic_launcher_foreground.png", optimize=True)

    # 通知栏小图标是纯白色蒙版，背景必须透明。
    notification = Image.new("RGBA", (96, 96), (0, 0, 0, 0))
    width = 76
    height = round(logo.height * width / logo.width)
    mask = logo.resize((width, height), Image.Resampling.LANCZOS).getchannel("A")
    white = Image.new("RGBA", (width, height), (255, 255, 255, 0))
    white.putalpha(mask)
    notification.alpha_composite(white, ((96 - width) // 2, (96 - height) // 2))
    notification.save(RES / "drawable-xxxhdpi" / "ic_stat_easyrun.png", optimize=True)
    print("Android icons generated.")


if __name__ == "__main__":
    main()
