#!/usr/bin/env python3
"""Tests for the .jer codec.  Run with `python -m pytest` or `python test_jer.py`."""

import os
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib

import jer
from benchmark import make_images


def roundtrip(img, **kwargs):
    png = jer.write_png(img)
    decoded_png = jer.read_png(png)
    blob = jer.encode_image(decoded_png, **kwargs)
    return decoded_png, blob, jer.decode_bytes(blob)


class TestLossless(unittest.TestCase):
    def test_every_image_is_pixel_identical(self):
        for name, img in make_images():
            with self.subTest(image=name):
                source, blob, decoded = roundtrip(img)
                self.assertEqual(decoded.width, source.width)
                self.assertEqual(decoded.height, source.height)
                self.assertEqual(decoded.to_rgba(), source.to_rgba(),
                                 "lossless decode changed pixels of %s" % name)

    def test_alpha_and_gray_modes(self):
        for mode, channels in (("RGBA", 4), ("GRAY", 1), ("GA", 2)):
            w, h = 23, 17
            data = bytes((x * 11 + y * 7 + c * 3) & 0xFF
                         for y in range(h) for x in range(w)
                         for c in range(channels))
            img = jer.Image(w, h, mode, data)
            source, blob, decoded = roundtrip(img)
            self.assertEqual(decoded.to_rgba(), source.to_rgba(),
                             "lossless decode changed %s pixels" % mode)
            if mode == "RGBA":
                self.assertNotEqual(jer.read_header(blob)["color_mode"],
                                    jer.M_PALETTE)

    def test_opaque_alpha_is_dropped_but_pixels_kept(self):
        w, h = 16, 8
        data = bytes(v for y in range(h) for x in range(w)
                     for v in (x * 8, y * 20, 100, 255))
        img = jer.read_png(jer.write_png(jer.Image(w, h, "RGBA", data)))
        blob = jer.encode_lossless(img)
        hdr = jer.read_header(blob)
        self.assertEqual(hdr["color_mode"], jer.M_RGB)
        self.assertEqual(jer.decode_bytes(blob).to_rgba(), img.to_rgba())

    def test_header_fields(self):
        img = jer.Image(5, 3, "RGB", bytes(range(45)))
        png = jer.write_png(img)
        blob = jer.encode_lossless(jer.read_png(png), source_size=len(png))
        hdr = jer.read_header(blob)
        self.assertEqual(blob[:4], b"JER1")
        self.assertEqual(hdr["version"], 1)
        self.assertEqual(hdr["width"], 5)
        self.assertEqual(hdr["height"], 3)
        self.assertEqual(hdr["color_mode"], jer.M_RGB)
        self.assertIn(hdr["compression"], (jer.C_RAW, jer.C_ZLIB,
                                           jer.C_LZMA, jer.C_BROTLI))
        self.assertEqual(hdr["flags"] & jer.FLAG_LOSSY, 0)
        self.assertEqual(hdr["source_size"], len(png))
        self.assertEqual(len(blob), jer.HEADER_SIZE + hdr["payload_len"])
        self.assertEqual(hdr["payload_crc"],
                         zlib.crc32(blob[jer.HEADER_SIZE:]) & 0xFFFFFFFF)

    def test_lossless_is_not_bigger_than_png_on_graphics(self):
        for name, img in make_images():
            if name == "noise":
                continue  # incompressible by nature, see README limitation
            with self.subTest(image=name):
                png = jer.write_png(img)
                blob = jer.encode_lossless(jer.read_png(png))
                self.assertLessEqual(len(blob), len(png),
                                     "lossless .jer is bigger than PNG for %s" % name)


class TestLossy(unittest.TestCase):
    def test_palette_mode_roundtrip(self):
        img = next(image for name, image in make_images() if name == "photo")
        source, blob, decoded = roundtrip(img, lossy=True, quality=80, dither=True)
        hdr = jer.read_header(blob)
        self.assertEqual(hdr["color_mode"], jer.M_PALETTE)
        self.assertLessEqual(hdr["palette_count"], 256)
        self.assertTrue(hdr["flags"] & jer.FLAG_LOSSY)
        self.assertTrue(hdr["flags"] & jer.FLAG_DITHER)
        self.assertEqual(decoded.width, source.width)
        self.assertEqual(decoded.height, source.height)
        self.assertLess(len(blob), len(jer.write_png(img)),
                        "lossy .jer should be much smaller than PNG")

    def test_quality_changes_palette_size(self):
        img = next(image for name, image in make_images() if name == "photo")
        low = jer.read_header(jer.encode_lossy(img, 30, False)[0])
        high = jer.read_header(jer.encode_lossy(img, 95, False)[0])
        self.assertLess(low["palette_count"], high["palette_count"])
        self.assertLess(low["quality"], high["quality"])

    def test_lossy_is_clearly_smaller_than_png(self):
        for name, img in make_images():
            with self.subTest(image=name):
                png = jer.write_png(img)
                lossy = jer.encode_lossy(img, 85, False)[0]
                self.assertLess(len(lossy), len(png) * 0.7,
                                "smallest .jer should save at least 30%% for %s" % name)

    def test_fallback_to_lossless_when_palette_is_worse(self):
        # Extra palette data on a smooth gradient is larger than the predicted
        # original, so the encoder must return a lossless file instead.
        img = next(image for name, image in make_images() if name == "gradient")
        blob = jer.encode_lossy(img, 85, False)[0]
        self.assertEqual(jer.read_header(blob)["flags"] & jer.FLAG_LOSSY, 0)
        self.assertEqual(jer.decode_bytes(blob).to_rgba(), img.to_rgba())


class TestErrors(unittest.TestCase):
    def setUp(self):
        self.img = make_images()[1][1]
        self.blob = jer.encode_image(self.img)
        self.assertGreater(len(self.blob), jer.HEADER_SIZE + 4)

    def assert_corrupt(self, blob, text):
        with self.assertRaises(jer.JerError) as ctx:
            jer.decode_bytes(blob)
        self.assertIn(text, str(ctx.exception).lower())

    def test_bad_magic(self):
        bad = bytearray(self.blob)
        bad[:4] = b"NOPE"
        self.assert_corrupt(bytes(bad), "magic")

    def test_bad_version(self):
        bad = bytearray(self.blob)
        bad[4] = 9
        struct.pack_into("<I", bad, 28,
                         zlib.crc32(bytes(bad[:28]) + b"\x00" * 4 + bytes(bad[32:40]))
                         & 0xFFFFFFFF)
        self.assert_corrupt(bytes(bad), "version")

    def test_header_checksum(self):
        bad = bytearray(self.blob)
        bad[12] ^= 0x01  # width low byte
        self.assert_corrupt(bytes(bad), "header checksum")

    def test_truncated_file(self):
        self.assert_corrupt(self.blob[:-3], "truncated payload")

    def test_too_small(self):
        self.assert_corrupt(b"JER1", "too small")

    def test_payload_checksum(self):
        bad = bytearray(self.blob)
        bad[-1] ^= 0xFF
        self.assert_corrupt(bytes(bad), "payload checksum")

    def test_decompression_failure_with_fresh_checksums(self):
        # Keep the CRCs valid but destroy the compressed bytes, so the
        # decompressor itself must report a clear error.
        bad = bytearray(self.blob)
        for i in range(jer.HEADER_SIZE + 4, jer.HEADER_SIZE + 12):
            bad[i] = 0xFF
        struct.pack_into("<I", bad, 24,
                         zlib.crc32(bytes(bad[jer.HEADER_SIZE:])) & 0xFFFFFFFF)
        struct.pack_into("<I", bad, 28,
                         zlib.crc32(bytes(bad[:28]) + b"\x00" * 4 + bytes(bad[32:40]))
                         & 0xFFFFFFFF)
        with self.assertRaises(jer.JerError) as ctx:
            jer.decode_bytes(bytes(bad))
        self.assertIn("corrupt .jer", str(ctx.exception))

    def test_not_a_png(self):
        with self.assertRaises(jer.JerError) as ctx:
            jer.read_png(b"not a png at all")
        self.assertIn("png", str(ctx.exception).lower())

    def test_interlaced_png_is_rejected(self):
        png = bytearray(jer.write_png(self.img))
        png[28] = 1  # IHDR interlace byte (8 sig + 4 len + 4 type + 12)
        png[29:33] = struct.pack(">I", zlib.crc32(bytes(png[12:29])) & 0xFFFFFFFF)
        with self.assertRaises(jer.JerError) as ctx:
            jer.read_png(bytes(png))
        self.assertIn("interlaced", str(ctx.exception))


def _fix_header_crc(blob):
    out = bytearray(blob)
    out[28:32] = b"\x00\x00\x00\x00"
    struct.pack_into("<I", out, 28,
                     zlib.crc32(bytes(out[:jer.HEADER_SIZE])) & 0xFFFFFFFF)
    return bytes(out)


class TestJer2(unittest.TestCase):
    def test_lossless_header_and_size(self):
        pipelines = set()
        for name, img in make_images():
            with self.subTest(image=name):
                png = jer.write_png(img)
                source = jer.read_png(png)
                v1 = jer.encode_lossless(source)
                blob = jer.encode_jer2(source, source_size=len(png))
                hdr = jer.read_header2(blob)
                decoded = jer.decode_bytes(blob)
                self.assertEqual(blob[:4], b"JER2")
                self.assertEqual(hdr["version"], 2)
                self.assertIn(hdr["pipeline"], jer.PIPELINE_NAMES)
                self.assertEqual((hdr["width"], hdr["height"]),
                                 (img.width, img.height))
                self.assertEqual(hdr["source_size"], len(png))
                self.assertEqual(hdr["payload_crc"],
                                 zlib.crc32(blob[jer.HEADER_SIZE:]) & 0xFFFFFFFF)
                self.assertEqual(decoded.to_rgba(), source.to_rgba(),
                                 "JER2 is not lossless for %s" % name)
                self.assertLessEqual(len(blob), len(png),
                                     "JER2 is bigger than PNG for %s" % name)
                self.assertLessEqual(len(blob), len(v1),
                                     "JER2 is bigger than JER1 for %s" % name)
                pipelines.add(hdr["pipeline"])
        self.assertIn(jer.PIPE_PLANAR, pipelines)
        self.assertIn(jer.PIPE_PALETTE, pipelines)

    def test_large_image_and_gray(self):
        w, h = 700, 500
        data = bytes((x * 3 + y * 5) & 0xFF for y in range(h) for x in range(w))
        img = jer.read_png(jer.write_png(jer.Image(w, h, "GRAY", data)))
        blob = jer.encode_jer2(img)
        self.assertEqual(jer.decode_bytes(blob).to_rgba(), img.to_rgba())

    def test_decode_accepts_both_versions(self):
        img = make_images()[2][1]
        source = jer.read_png(jer.write_png(img))
        for blob in (jer.encode_lossless(source),
                     jer.encode_jer2(source)):
            self.assertEqual(jer.decode_bytes(blob).to_rgba(), source.to_rgba())

    def test_token_pipeline_decodes(self):
        # Two colours, 3x2 pixels, token 0/1, no escapes.
        red = bytes((255, 0, 0))
        blue = bytes((0, 0, 255))
        tokens = bytes((0, 1, 0, 1, 0, 1))
        payload = (struct.pack("<H", 2) + red + blue + tokens)
        blob = jer._pack_header2(
            jer.PIPE_TOKEN, jer.M_RGB, jer.C_RAW, 0, 0, 0, 2,
            3, 2, payload, 0)
        decoded = jer.decode_bytes(blob)
        self.assertEqual(decoded.data, red + blue + red + blue + red + blue)
        self.assertEqual(jer.read_header2(blob)["pipeline"], jer.PIPE_TOKEN)


class TestJer2Errors(unittest.TestCase):
    def setUp(self):
        w, h = 24, 16
        data = bytes((x * 9 + y * 13 + c * 40) & 0xFF for y in range(h)
                     for x in range(w) for c in range(3))
        source = jer.read_png(jer.write_png(jer.Image(w, h, "RGB", data)))
        self.img = source
        self.blob = jer.encode_jer2(source)

    def assert_header_error(self, blob, text):
        with self.assertRaises(jer.JerError) as ctx:
            jer.read_header2(blob)
        self.assertIn(text, str(ctx.exception).lower())

    def test_bad_magic(self):
        bad = bytearray(self.blob)
        bad[:4] = b"JERX"
        self.assert_header_error(bytes(bad), "magic")

    def test_bad_version(self):
        bad = bytearray(self.blob)
        bad[4] = 3
        self.assert_header_error(_fix_header_crc(bad), "version")

    def test_header_checksum(self):
        bad = bytearray(self.blob)
        bad[12] ^= 0x01
        self.assert_header_error(bytes(bad), "header checksum")

    def test_payload_checksum(self):
        bad = bytearray(self.blob)
        bad[-1] ^= 0xFF
        self.assert_header_error(bytes(bad), "payload checksum")

    def test_truncated(self):
        self.assert_header_error(self.blob[:-1], "truncated payload")

    def test_bad_pipeline(self):
        bad = bytearray(self.blob)
        bad[32] = 9
        self.assert_header_error(_fix_header_crc(bad), "pipeline")

    def test_bad_compressed_payload(self):
        payload = b"\xff" * 24
        blob = jer._pack_header2(
            jer.PIPE_INTERLEAVED, jer.M_RGB, jer.C_LZMA, 0, 5, 0, 0,
            24, 16, payload, 0)
        with self.assertRaises(jer.JerError) as ctx:
            jer.decode_bytes(blob)
        self.assertIn("cannot decompress", str(ctx.exception).lower())

    def test_palette_index_out_of_range(self):
        payload = bytes((255, 0, 0)) + bytes((5,))
        blob = jer._pack_header2(
            jer.PIPE_PALETTE, jer.M_PALETTE, jer.C_RAW, 0, 0, 0, 1,
            1, 1, payload, 0)
        with self.assertRaises(jer.JerError) as ctx:
            jer.decode_bytes(blob)
        self.assertIn("palette index", str(ctx.exception).lower())

    def test_token_out_of_range(self):
        payload = struct.pack("<H", 1) + bytes((10, 20, 30)) + bytes((7, 7))
        blob = jer._pack_header2(
            jer.PIPE_TOKEN, jer.M_RGB, jer.C_RAW, 0, 0, 0, 1,
            2, 1, payload, 0)
        with self.assertRaises(jer.JerError) as ctx:
            jer.decode_bytes(blob)
        self.assertIn("token 7", str(ctx.exception).lower())

    def test_token_stream_truncated(self):
        payload = struct.pack("<H", 1) + bytes((10, 20, 30)) + bytes((0,))
        blob = jer._pack_header2(
            jer.PIPE_TOKEN, jer.M_RGB, jer.C_RAW, 0, 0, 0, 1,
            2, 1, payload, 0)
        with self.assertRaises(jer.JerError) as ctx:
            jer.decode_bytes(blob)
        self.assertIn("pixel", str(ctx.exception).lower())


class TestCli(unittest.TestCase):
    def test_encode_decode_info(self):
        img = next(image for name, image in make_images() if name == "photo")
        with tempfile.TemporaryDirectory() as tmp:
            png_in = os.path.join(tmp, "in.png")
            jer_path = os.path.join(tmp, "out.jer")
            png_out = os.path.join(tmp, "out.png")
            with open(png_in, "wb") as fh:
                fh.write(jer.write_png(img))
            run = subprocess.run(
                [sys.executable, "jer.py", "encode", png_in, jer_path,
                 "--lossy", "--quality", "90", "--dither"],
                capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            run = subprocess.run(
                [sys.executable, "jer.py", "decode", jer_path, png_out],
                capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            run = subprocess.run(
                [sys.executable, "jer.py", "info", jer_path],
                capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertIn("palette", run.stdout)
            self.assertIn("dimensions:   %dx%d" % (img.width, img.height), run.stdout)
            decoded = jer.read_png(open(png_out, "rb").read())
            self.assertEqual((decoded.width, decoded.height), (img.width, img.height))

    def test_default_cli_writes_jer2(self):
        img = next(image for name, image in make_images() if name == "gradient")
        with tempfile.TemporaryDirectory() as tmp:
            png_in = os.path.join(tmp, "in.png")
            jer_path = os.path.join(tmp, "out.jer")
            png_out = os.path.join(tmp, "out.png")
            with open(png_in, "wb") as fh:
                fh.write(jer.write_png(img))
            run = subprocess.run(
                [sys.executable, "jer.py", "encode", png_in, jer_path],
                capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertIn("JER2", run.stdout)
            run = subprocess.run(
                [sys.executable, "jer.py", "info", jer_path],
                capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertIn("JER2", run.stdout)
            run = subprocess.run(
                [sys.executable, "jer.py", "decode", jer_path, png_out],
                capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            decoded = jer.read_png(open(png_out, "rb").read())
            self.assertEqual(decoded.to_rgba(), img.to_rgba())

    def test_v1_flag_still_works(self):
        img = make_images()[0][1]
        with tempfile.TemporaryDirectory() as tmp:
            png_in = os.path.join(tmp, "in.png")
            jer_path = os.path.join(tmp, "out.jer")
            with open(png_in, "wb") as fh:
                fh.write(jer.write_png(img))
            run = subprocess.run(
                [sys.executable, "jer.py", "encode", png_in, jer_path, "--v1"],
                capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(open(jer_path, "rb").read()[:4], b"JER1")

    def test_cli_error_is_clear(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = os.path.join(tmp, "bad.jer")
            with open(bad, "wb") as fh:
                fh.write(b"JER1" + b"\x00" * 20)
            run = subprocess.run(
                [sys.executable, "jer.py", "info", bad],
                capture_output=True, text=True)
            self.assertEqual(run.returncode, 1)
            self.assertIn("error:", run.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
