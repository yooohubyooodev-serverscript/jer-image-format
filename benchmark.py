#!/usr/bin/env python3
"""Benchmark .jer v2 (lossless) against PNG, ZIP/deflate and .jer v1.

Run: python benchmark.py
It prints a table, writes benchmark_results.json and sample files to samples/.
"""

import io
import json
import math
import os
import random
import shutil
import zipfile

import jer

HERE = os.path.dirname(os.path.abspath(__file__))
SAMPLE_DIR = os.path.join(HERE, "samples")


def make_gradient(w=320, h=240):
    data = bytearray(w * h * 3)
    for y in range(h):
        for x in range(w):
            i = (y * w + x) * 3
            data[i] = int(255 * x / (w - 1))
            data[i + 1] = int(255 * y / (h - 1))
            data[i + 2] = int(127 + 120 * math.sin((x + y) / 28.0))
    return jer.Image(w, h, "RGB", data)


def _value_noise(rnd, octaves=5, w=320, h=240):
    grids = []
    for octave in range(octaves):
        gw = max(2, w >> (octaves - 1 - octave))
        gh = max(2, h >> (octaves - 1 - octave))
        grids.append(([[rnd.random() for _ in range(gw + 1)] for _ in range(gh + 1)],
                      gw, gh))

    def sample(grid, gw, gh, u, v):
        gx, gy = u * gw, v * gh
        x0, y0 = int(gx), int(gy)
        x1, y1 = min(x0 + 1, gw), min(y0 + 1, gh)
        tx, ty = gx - x0, gy - y0
        tx = tx * tx * (3 - 2 * tx)
        ty = ty * ty * (3 - 2 * ty)
        top = grid[y0][x0] * (1 - tx) + grid[y0][x1] * tx
        bottom = grid[y1][x0] * (1 - tx) + grid[y1][x1] * tx
        return top * (1 - ty) + bottom * ty

    norm = sum(0.5 ** i for i in range(octaves))
    return lambda u, v: sum(
        sample(grid, gw, gh, u, v) * (0.5 ** i)
        for i, (grid, gw, gh) in enumerate(grids)) / norm


def make_photo(w=320, h=240):
    """Textured, photo-like image made from fractal value noise."""
    noise = _value_noise(random.Random(77), 5, w, h)
    data = bytearray(w * h * 3)
    for y in range(h):
        for x in range(w):
            u, v = x / w, y / h
            n = noise(u, v)
            r = 60 + 150 * n + 30 * math.sin(v * 8)
            g = 40 + 140 * n * n + 30 * math.sin(u * 6 + 1)
            b = 80 + 120 * (1 - n) + 25 * math.cos((u + v) * 5)
            i = (y * w + x) * 3
            data[i] = max(0, min(255, int(r)))
            data[i + 1] = max(0, min(255, int(g)))
            data[i + 2] = max(0, min(255, int(b)))
    return jer.Image(w, h, "RGB", data)


def make_shapes(w=400, h=300):
    data = bytearray(w * h * 3)
    bg = (246, 244, 238)
    for i in range(0, len(data), 3):
        data[i:i + 3] = bytes(bg)

    def rect(x0, y0, x1, y1, colour):
        for y in range(max(0, y0), min(h, y1)):
            for x in range(max(0, x0), min(w, x1)):
                i = (y * w + x) * 3
                data[i:i + 3] = bytes(colour)

    def circle(cx, cy, radius, colour):
        for y in range(max(0, cy - radius), min(h, cy + radius)):
            dy = y - cy
            span = int(math.sqrt(max(0, radius * radius - dy * dy)))
            for x in range(max(0, cx - span), min(w, cx + span)):
                j = (y * w + x) * 3
                data[j:j + 3] = bytes(colour)

    rect(30, 30, 170, 120, (210, 60, 60))
    rect(90, 80, 230, 180, (60, 90, 200))
    circle(300, 90, 55, (245, 190, 40))
    circle(150, 220, 65, (40, 160, 110))
    rect(250, 200, 380, 270, (30, 30, 30))
    return jer.Image(w, h, "RGB", data)


def make_noise(w=200, h=200, seed=1234):
    rnd = random.Random(seed)
    return jer.Image(w, h, "RGB", bytes(rnd.randrange(256) for _ in range(w * h * 3)))


def make_alpha(w=200, h=150):
    data = bytearray(w * h * 4)
    cx, cy = w / 2.0, h / 2.0
    for y in range(h):
        for x in range(w):
            i = (y * w + x) * 4
            d = math.hypot(x - cx, y - cy) / (w / 2.0)
            data[i] = int(255 * x / (w - 1))
            data[i + 1] = int(255 * y / (h - 1))
            data[i + 2] = 90
            data[i + 3] = max(0, min(255, int(255 * (1.0 - d))))
    return jer.Image(w, h, "RGBA", data)


def make_images():
    return [
        ("gradient", make_gradient()),
        ("photo", make_photo()),
        ("shapes", make_shapes()),
        ("noise", make_noise()),
        ("alpha", make_alpha()),
    ]


def zip_size(name, data):
    """Size of a real .zip file that holds one stored file, deflate level 9."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        archive.writestr(name, data)
    return len(buf.getvalue())


def saving(before, after):
    return 100.0 * (1.0 - after / before)


def run():
    if os.path.isdir(SAMPLE_DIR):
        shutil.rmtree(SAMPLE_DIR)
    os.makedirs(SAMPLE_DIR)
    rows = []
    for name, img in make_images():
        png = jer.write_png(img)
        source = jer.read_png(png)

        v1 = jer.encode_lossless(source, source_size=len(png))
        v2 = jer.encode_jer2(source, source_size=len(png))
        hdr2 = jer.read_header2(v2)
        decoded2 = jer.decode_bytes(v2)
        if decoded2.to_rgba() != source.to_rgba():
            raise SystemExit("JER2 round trip failed for %s" % name)

        rows.append({
            "name": name,
            "width": img.width,
            "height": img.height,
            "png": len(png),
            "zip_pixels": zip_size("pixels.raw", source.data),
            "zip_png": zip_size("image.png", png),
            "jer_v1": len(v1),
            "jer_v2": len(v2),
            "v2_saving_pct": round(saving(len(png), len(v2)), 1),
            "v2_vs_v1_pct": round(saving(len(v1), len(v2)), 1),
            "v2_vs_zip_pct": round(saving(zip_size("pixels.raw", source.data),
                                          len(v2)), 1),
            "v2_pipeline": jer.PIPELINE_NAMES[hdr2["pipeline"]],
            "v2_filter": jer.FILTER_NAMES[hdr2["filter_mode"]],
            "v2_mode": jer.MODE_NAMES[hdr2["color_mode"]],
        })

        with open(os.path.join(SAMPLE_DIR, name + "_original.png"), "wb") as fh:
            fh.write(png)
        with open(os.path.join(SAMPLE_DIR, name + "_v1.jer"), "wb") as fh:
            fh.write(v1)
        with open(os.path.join(SAMPLE_DIR, name + "_v2.jer"), "wb") as fh:
            fh.write(v2)
        with open(os.path.join(SAMPLE_DIR, name + "_v2_decoded.png"), "wb") as fh:
            fh.write(jer.write_png(decoded2))

    totals = {key: sum(r[key] for r in rows)
              for key in ("png", "zip_pixels", "jer_v1", "jer_v2")}
    totals["v2_saving_pct"] = round(saving(totals["png"], totals["jer_v2"]), 1)
    totals["v2_vs_v1_pct"] = round(saving(totals["jer_v1"], totals["jer_v2"]), 1)
    totals["v2_vs_zip_pct"] = round(saving(totals["zip_pixels"], totals["jer_v2"]), 1)

    print("| image | size | PNG | .zip (deflate) | .jer v1 | .jer v2 | vs PNG "
          "| vs .zip | pipeline |")
    print("|---|---|---|---|---|---|---|---|---|")
    for r in rows:
        print("| %s | %dx%d | %d | %d | %d | %d | -%.1f%% | -%.1f%% | %s |"
              % (r["name"], r["width"], r["height"], r["png"], r["zip_pixels"],
                 r["jer_v1"], r["jer_v2"], r["v2_saving_pct"],
                 r["v2_vs_zip_pct"], r["v2_pipeline"]))
    print("| **total** | | %d | %d | %d | %d | -%.1f%% | -%.1f%% | |"
          % (totals["png"], totals["zip_pixels"], totals["jer_v1"],
             totals["jer_v2"], totals["v2_saving_pct"], totals["v2_vs_zip_pct"]))

    without_noise = [r for r in rows if r["name"] != "noise"]
    png_sum = sum(r["png"] for r in without_noise)
    v1_sum = sum(r["jer_v1"] for r in without_noise)
    v2_sum = sum(r["jer_v2"] for r in without_noise)
    print("\nwithout the noise image (best case for PNG):")
    print("  PNG %d, .jer v1 %d (-%.1f%%), .jer v2 %d (-%.1f%%, %.1f%% smaller than v1)"
          % (png_sum, v1_sum, saving(png_sum, v1_sum), v2_sum,
             saving(png_sum, v2_sum), saving(v1_sum, v2_sum)))
    print("\nzip of the PNG file itself: %s"
          % ", ".join("%s %d" % (r["name"], r["zip_png"]) for r in rows))
    print("v2 filters: %s"
          % ", ".join("%s %s" % (r["name"], r["v2_filter"]) for r in rows))

    result = {"rows": rows, "totals": totals}
    with open(os.path.join(HERE, "benchmark_results.json"), "w", encoding="utf-8") as fh:
        json.dump(result, fh, indent=2)
    print("\nsamples written to samples/, results in benchmark_results.json")
    return result


if __name__ == "__main__":
    run()
