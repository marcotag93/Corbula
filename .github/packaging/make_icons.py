"""Generate the per-OS app icon from the teal PNG mark (CI helper).

Usage: python .github/packaging/make_icons.py {ico|icns}
Writes corbula.ico or corbula.icns next to this script.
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
_ICNS_SIZES = [16, 32, 64, 128, 256, 512]


def make_ico() -> Path:
    out = OUT_DIR / "corbula.ico"
    with Image.open(SOURCE) as image:
        image.save(out, sizes=[(s, s) for s in _ICO_SIZES])
    return out


def make_icns() -> Path:
    iconset = OUT_DIR / "corbula.iconset"
    iconset.mkdir(exist_ok=True)
    with Image.open(SOURCE) as image:
        for size in _ICNS_SIZES:
            image.resize((size, size)).save(iconset / f"icon_{size}x{size}.png")
            image.resize((size * 2, size * 2)).save(iconset / f"icon_{size}x{size}@2x.png")
    out = OUT_DIR / "corbula.icns"
    subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(out)], check=True)
    shutil.rmtree(iconset)
    return out


def main() -> int:
    kind = sys.argv[1] if len(sys.argv) > 1 else ""
    if kind == "ico":
        print(make_ico())
    elif kind == "icns":
        print(make_icns())
    else:
        print("usage: make_icons.py {ico|icns}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
