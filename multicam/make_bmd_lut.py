#!/usr/bin/env python3
"""Build a 3D LUT (.cube) that turns Blackmagic Film Gen 5 (log) footage into
Rec.709 for normal (BT.1886) displays.

Pipeline per LUT entry:
  BMD Film Gen 5 code value -> scene linear (inverse OETF)
  -> Blackmagic Wide Gamut to Rec.709 primaries (linear)
  -> exposure, white balance trim, saturation
  -> filmic tone curve (soft toe, rolled-off highlights)
  -> BT.1886 display encoding (gamma 2.4)

The LUT expects full-range RGB input (ffmpeg converts the limited-range ProRes
YUV to full RGB before `lut3d`), and outputs full-range RGB.

    python make_bmd_lut.py -o bmd_gen5_to_709.cube --exposure 0.3
    ffmpeg -i in.mov -vf lut3d=bmd_gen5_to_709.cube:interp=tetrahedral out.mp4
"""
from __future__ import annotations

import argparse

import colour
import numpy as np

REC709_LUMA = np.array([0.2126, 0.7152, 0.0722])


def filmic(x: np.ndarray, contrast: float, shoulder: float) -> np.ndarray:
    """Hable-style filmic curve, normalised so linear white `shoulder` maps to 1.

    `contrast` scales the toe strength (1.0 = default)."""
    A, B, C, D, E, F = 0.22, 0.30, 0.10, 0.20 * contrast, 0.01, 0.30

    def h(v):
        return ((v * (A * v + C * B) + D * E) / (v * (A * v + B) + D * F)) - E / F

    return h(np.maximum(x, 0.0)) / h(shoulder)


def build(size: int, exposure: float, contrast: float, saturation: float,
          shoulder: float, warmth: float, tint: float, black: float) -> np.ndarray:
    grid = np.linspace(0.0, 1.0, size)
    # .cube ordering: red changes fastest, then green, then blue
    b, g, r = np.meshgrid(grid, grid, grid, indexing="ij")
    rgb = np.stack([r, g, b], axis=-1).reshape(-1, 3)

    lin = colour.models.oetf_inverse_BlackmagicFilmGeneration5(rgb)
    lin = colour.RGB_to_RGB(lin, colour.RGB_COLOURSPACES["Blackmagic Wide Gamut"],
                            colour.RGB_COLOURSPACES["ITU-R BT.709"])
    lin = lin * (2.0 ** exposure)
    # simple white balance trim in linear light (warmth: +red/-blue, tint: +green)
    lin = lin * np.array([1.0 + warmth, 1.0 + tint, 1.0 - warmth])
    # saturation around Rec.709 luminance
    y = (lin @ REC709_LUMA)[:, None]
    lin = y + (lin - y) * saturation
    # Hable's curve wants roughly 2x scene exposure for mid grey to land ~0.18 display
    disp = filmic(lin * 2.0, contrast, shoulder)
    disp = np.clip(disp, 0.0, 1.0)
    disp = np.clip(black + (1.0 - black) * disp, 0.0, 1.0)
    code = disp ** (1.0 / 2.4)  # BT.1886 inverse EOTF
    return np.clip(code, 0.0, 1.0)


def write_cube(path: str, table: np.ndarray, size: int, title: str):
    with open(path, "w") as f:
        f.write(f'TITLE "{title}"\n')
        f.write(f"LUT_3D_SIZE {size}\n")
        f.write("DOMAIN_MIN 0.0 0.0 0.0\nDOMAIN_MAX 1.0 1.0 1.0\n")
        for row in table:
            f.write(f"{row[0]:.6f} {row[1]:.6f} {row[2]:.6f}\n")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-o", "--output", default="bmd_gen5_to_709.cube")
    ap.add_argument("--size", type=int, default=65)
    ap.add_argument("--exposure", type=float, default=0.0, help="stops")
    ap.add_argument("--contrast", type=float, default=1.0)
    ap.add_argument("--saturation", type=float, default=1.0)
    ap.add_argument("--shoulder", type=float, default=11.2, help="linear white point of the tone curve")
    ap.add_argument("--warmth", type=float, default=0.0)
    ap.add_argument("--tint", type=float, default=0.0)
    ap.add_argument("--black", type=float, default=0.0, help="display black offset: >0 lifts, <0 crushes (about -0.01..0.02)")
    a = ap.parse_args()
    table = build(a.size, a.exposure, a.contrast, a.saturation, a.shoulder, a.warmth, a.tint, a.black)
    write_cube(a.output, table, a.size, "BMD Film Gen5 to Rec709")
    grey = colour.models.oetf_BlackmagicFilmGeneration5(np.array([[0.18, 0.18, 0.18]]))
    print(f"wrote {a.output} ({a.size}^3); 18% grey log {grey[0, 0]:.3f}")


if __name__ == "__main__":
    main()
