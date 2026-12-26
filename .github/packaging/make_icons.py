"""Generate per-OS app icons from the teal PNG mark (CI helper).

Usage: python .github/packaging/make_icons.py {ico|icns|png}
Writes corbula.ico, corbula.icns, or corbula.png (512x512) next to this script.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

from PIL import Image

OUT_DIR = Path(__file__).resolve().parent
ROOT = OUT_DIR.parent.parent
SOURCE = ROOT / "src" / "corbula" / "ui" / "corbula-mark-teal.png"

_ICO_SIZES = [16, 24, 32, 48, 64, 128, 256]
_ICNS_SIZES = [16, 32, 128, 256, 512]
_PNG_SIZE = 512


def _square_source(source: Path = SOURCE) -> Image.Image:
    """Pad a non-square mark onto a transparent square canvas so resizing never distorts it."""
    with Image.open(source) as raw:
        rgba = raw.convert("RGBA")
        width, height = rgba.size
        side = max(width, height)
        canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
        canvas.paste(rgba, ((side - width) // 2, (side - height) // 2))
        return canvas


def make_ico(out: Path | None = None, source: Path = SOURCE) -> Path:
    target = out or (OUT_DIR / "corbula.ico")
    square = _square_source(source)
    resized = [square.resize((s, s), Image.Resampling.LANCZOS) for s in _ICO_SIZES]
    resized[-1].save(
        target,
        format="ICO",
        sizes=[(s, s) for s in _ICO_SIZES],
        append_images=resized[:-1],
    )
    return target


def make_png(out: Path | None = None, source: Path = SOURCE) -> Path:
    target = out or (OUT_DIR / "corbula.png")
    square = _square_source(source)
    square.resize((_PNG_SIZE, _PNG_SIZE), Image.Resampling.LANCZOS).save(target, format="PNG")
    return target


def make_icns(out: Path | None = None, source: Path = SOURCE) -> Path:
    target = out or (OUT_DIR / "corbula.icns")
    iconset = target.parent / "corbula.iconset"
    if iconset.exists():
        shutil.rmtree(iconset)
    iconset.mkdir(parents=True)
    try:
        square = _square_source(source)
        for size in _ICNS_SIZES:
            square.resize((size, size), Image.Resampling.LANCZOS).save(
                iconset / f"icon_{size}x{size}.png"
            )
            square.resize((size * 2, size * 2), Image.Resampling.LANCZOS).save(
                iconset / f"icon_{size}x{size}@2x.png"
            )
        subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(target)], check=True)
    finally:
        shutil.rmtree(iconset, ignore_errors=True)
    return target


def main() -> int:
    kind = sys.argv[1] if len(sys.argv) > 1 else ""
    if kind == "ico":
        print(make_ico())
    elif kind == "icns":
        print(make_icns())
    elif kind == "png":
        print(make_png())
    else:
        print("usage: make_icons.py {ico|icns|png}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
