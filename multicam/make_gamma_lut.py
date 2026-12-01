#!/usr/bin/env python3
"""Write a simple brightening 3D LUT (.cube), out = in ** (1 / gamma) per channel.

Only for analysis: it lifts dark footage so the person detector and pose model
see seated people in the back rows. It is not a grade.

    python make_gamma_lut.py -o bright.cube --gamma 1.8
"""
import argparse

import numpy as np


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-o", "--output", required=True)
    ap.add_argument("--gamma", type=float, default=1.8)
    ap.add_argument("--size", type=int, default=33)
    a = ap.parse_args()
    g = np.linspace(0, 1, a.size) ** (1 / a.gamma)
    with open(a.output, "w") as f:
        f.write(f'TITLE "gamma {a.gamma}"\nLUT_3D_SIZE {a.size}\n')
        for b in g:  # .cube order: red fastest, then green, then blue
            for gg in g:
                for r in g:
                    f.write(f"{r:.6f} {gg:.6f} {b:.6f}\n")


if __name__ == "__main__":
    main()
