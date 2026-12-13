#!/usr/bin/env python3
"""jer.py -- encoder/decoder for the .jer image format (version 1).

Standard library only.  The format trades some quality for a small file:

  * lossless mode: PNG-style row predictors + zlib/LZMA/brotli, whichever is
    smallest for the image.  The decoded pixels are identical to the input.
  * smallest mode: palette reduction (median cut) with optional Floyd-Steinberg
    dithering, then the same predictor + compressor step.  Quality is lost,
    the file gets much smaller.

Usage:
    python jer.py encode in.png out.jer [--lossy] [--quality N] [--dither]
    python jer.py decode in.jer out.png
    python jer.py info in.jer

The file layout is described in SPEC.md.
"""

import argparse
import os
import struct
import sys
import zlib
import lzma
from collections import Counter

try:  # optional, the format works without it
    import brotli
except ImportError:  # pragma: no cover - depends on the machine
    brotli = None


# --------------------------------------------------------------------------- #
# Format constants
# --------------------------------------------------------------------------- #

MAGIC = b"JER1"
VERSION = 1
MAGIC2 = b"JER2"
VERSION2 = 2
HEADER_SIZE = 40

# Colour modes (header byte 5).  Palette mode stores 8-bit indices.
M_RGB = 0
M_RGBA = 1
M_GRAY = 2
M_GA = 3
M_PALETTE = 4

MODE_NAMES = {
    M_RGB: "rgb",
    M_RGBA: "rgba",
    M_GRAY: "gray",
    M_GA: "gray+alpha",
    M_PALETTE: "palette",
}

MODE_CHANNELS = {M_RGB: 3, M_RGBA: 4, M_GRAY: 1, M_GA: 2}
MODE_STR = {M_RGB: "RGB", M_RGBA: "RGBA", M_GRAY: "GRAY", M_GA: "GA"}
CHANNELS_MODE = {v: k for k, v in MODE_STR.items()}

# Compression (header byte 6).
C_RAW = 0
C_ZLIB = 1
C_LZMA = 2
C_BROTLI = 3

COMP_NAMES = {C_RAW: "raw", C_ZLIB: "zlib", C_LZMA: "lzma", C_BROTLI: "brotli"}

# Header flags (byte 7).
FLAG_LOSSY = 0x01
FLAG_DITHER = 0x02
FLAG_PALETTE_ALPHA = 0x04
FLAG_RCT = 0x08  # JER2 planar pipeline uses the reversible colour transform

# JER2 pipelines (header byte 32).
PIPE_INTERLEAVED = 0
PIPE_PLANAR = 1
PIPE_PALETTE = 2
PIPE_TOKEN = 3

PIPELINE_NAMES = {
    PIPE_INTERLEAVED: "interleaved predictors",
    PIPE_PLANAR: "planar channels",
    PIPE_PALETTE: "exact palette (symbol indices)",
    PIPE_TOKEN: "pixel symbol tokens",
}

# Filter modes (header byte 8): 0 = none, 1..4 = fixed PNG filter,
# 5 = adaptive per-row filter byte (same bytes as a PNG scanline).
FILTER_NAMES = {
    0: "none",
    1: "sub",
    2: "up",
    3: "average",
    4: "paeth",
    5: "adaptive",
}

LZMA_DICT_SIZE = 1 << 23  # 8 MiB, fixed for every .jer file
# codec_param for LZMA is an index into this table.
LZMA_PROPERTIES = [(3, 0, 2), (3, 0, 0), (2, 0, 0)]

PNG_SIG = b"\x89PNG\r\n\x1a\n"


class JerError(Exception):
    """Raised for every expected failure (bad file, unsupported input)."""


def _lzma_filters(param):
    lc, lp, pb = LZMA_PROPERTIES[param]
    return [{
        "id": lzma.FILTER_LZMA1,
        "dict_size": LZMA_DICT_SIZE,
        "lc": lc,
        "lp": lp,
        "pb": pb,
        "mode": lzma.MODE_NORMAL,
        "nice_len": 273,
        "mf": lzma.MF_BT4,
        "depth": 0,
    }]


# --------------------------------------------------------------------------- #
# In-memory image
# --------------------------------------------------------------------------- #

class Image:
    """Pixels in row-major order.  mode is RGB, RGBA, GRAY, GA or PALETTE."""

    __slots__ = ("width", "height", "mode", "data")

    def __init__(self, width, height, mode, data):
        self.width = width
        self.height = height
        self.mode = mode
        self.data = bytes(data)

    def channels(self):
        if self.mode == "PALETTE":
            return 1
        return {"RGB": 3, "RGBA": 4, "GRAY": 1, "GA": 2}[self.mode]

    def to_rgba(self):
        """Return RGBA bytes, for tests and comparisons."""
        if self.mode == "RGBA":
            return self.data
        out = bytearray(self.width * self.height * 4)
        src = self.data
        if self.mode == "RGB":
            for i in range(self.width * self.height):
                out[i * 4:i * 4 + 3] = src[i * 3:i * 3 + 3]
                out[i * 4 + 3] = 255
        elif self.mode == "GRAY":
            for i, v in enumerate(src):
                out[i * 4:i * 4 + 4] = bytes((v, v, v, 255))
        elif self.mode == "GA":
            for i in range(self.width * self.height):
                v = src[i * 2]
                out[i * 4:i * 4 + 4] = bytes((v, v, v, src[i * 2 + 1]))
        else:
            raise JerError("internal: cannot convert palette image to RGBA")
        return bytes(out)

    def __repr__(self):  # pragma: no cover - debugging aid
        return "<Image %dx%d %s>" % (self.width, self.height, self.mode)


# --------------------------------------------------------------------------- #
# PNG row filters (shared by PNG reading/writing and .jer predictors)
# --------------------------------------------------------------------------- #

def _paeth(a, b, c):
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _filter_line(line, prev, bpp, ftype):
    n = len(line)
    out = bytearray(n)
    if ftype == 0:
        out[:] = line
    elif ftype == 1:  # Sub
        for i in range(n):
            left = line[i - bpp] if i >= bpp else 0
            out[i] = (line[i] - left) & 0xFF
    elif ftype == 2:  # Up
        for i in range(n):
            out[i] = (line[i] - prev[i]) & 0xFF
    elif ftype == 3:  # Average
        for i in range(n):
            left = line[i - bpp] if i >= bpp else 0
            out[i] = (line[i] - ((left + prev[i]) >> 1)) & 0xFF
    elif ftype == 4:  # Paeth
        for i in range(n):
            left = line[i - bpp] if i >= bpp else 0
            upleft = prev[i - bpp] if i >= bpp else 0
            out[i] = (line[i] - _paeth(left, prev[i], upleft)) & 0xFF
    else:
        raise JerError("internal: bad filter type %d" % ftype)
    return out


def _unfilter_line(ftype, line, prev, bpp):
    n = len(line)
    if ftype == 0:
        return bytearray(line)
    if ftype < 0 or ftype > 4:
        raise JerError("corrupt image: bad filter type %d" % ftype)
    if len(prev) != n:
        raise JerError("corrupt image: row length mismatch")
    out = bytearray(n)
    if ftype == 1:
        for i in range(n):
            left = out[i - bpp] if i >= bpp else 0
            out[i] = (line[i] + left) & 0xFF
    elif ftype == 2:
        for i in range(n):
            out[i] = (line[i] + prev[i]) & 0xFF
    elif ftype == 3:
        for i in range(n):
            left = out[i - bpp] if i >= bpp else 0
            out[i] = (line[i] + ((left + prev[i]) >> 1)) & 0xFF
    else:
        for i in range(n):
            left = out[i - bpp] if i >= bpp else 0
            upleft = prev[i - bpp] if i >= bpp else 0
            out[i] = (line[i] + _paeth(left, prev[i], upleft)) & 0xFF
    return out


def _signed_sum(line):
    return sum(v if v < 128 else 256 - v for v in line)


def build_stream(data, width, height, bpp, filter_mode):
    """Turn pixel bytes into the stream stored in a .jer payload.

    filter_mode 0 has no per-row bytes.  Modes 1..4 apply one fixed filter.
    Mode 5 picks the best filter per row and writes its type byte first,
    which is exactly the layout of a PNG IDAT stream.
    """
    stride = width * bpp
    if len(data) < stride * height:
        raise JerError("internal: pixel buffer too short")
    if filter_mode == 0:
        return bytes(data[:stride * height])
    out = bytearray()
    prev = bytes(stride)
    for y in range(height):
        line = data[y * stride:(y + 1) * stride]
        if filter_mode == 5:
            best_ft = 0
            best = None
            best_score = None
            for ft in range(5):
                cand = _filter_line(line, prev, bpp, ft)
                score = _signed_sum(cand)
                if best_score is None or score < best_score:
                    best_ft, best, best_score = ft, cand, score
            out.append(best_ft)
            out += best
        else:
            out += _filter_line(line, prev, bpp, filter_mode)
        prev = line
    return bytes(out)


def unfilter_stream(filter_mode, stream, width, height, bpp):
    stride = width * bpp
    need = stride * height
    if filter_mode == 0:
        if len(stream) < need:
            raise JerError(
                "corrupt .jer: pixel data too short (%d of %d bytes)" % (len(stream), need))
        return bytes(stream[:need])
    if filter_mode < 1 or filter_mode > 5:
        raise JerError("corrupt .jer: bad filter mode %d" % filter_mode)
    out = bytearray()
    prev = bytes(stride)
    pos = 0
    for y in range(height):
        if pos >= len(stream):
            raise JerError("corrupt .jer: pixel data ends at row %d of %d" % (y, height))
        if filter_mode == 5:
            ft = stream[pos]
            pos += 1
        else:
            ft = filter_mode
        end = pos + stride
        if end > len(stream):
            raise JerError("corrupt .jer: row %d is truncated" % y)
        recon = _unfilter_line(ft, stream[pos:end], prev, bpp)
        out += recon
        prev = recon
        pos = end
    if pos != len(stream):
        raise JerError("corrupt .jer: %d unexpected extra pixel bytes" % (len(stream) - pos))
    return bytes(out)


# --------------------------------------------------------------------------- #
# PNG reader (zlib only, no Pillow)
# --------------------------------------------------------------------------- #

def _png_chunks(blob):
    if len(blob) < 8 or blob[:8] != PNG_SIG:
        raise JerError("input is not a PNG file (bad signature)")
    pos = 8
    while True:
        if pos + 8 > len(blob):
            raise JerError("corrupt PNG: chunk header is truncated")
        length, ctype = struct.unpack(">I4s", blob[pos:pos + 8])
        start = pos + 8
        end = start + length
        if end + 4 > len(blob):
            raise JerError("corrupt PNG: chunk %r is truncated" % ctype)
        chunk = blob[start:end]
        stored_crc = struct.unpack(">I", blob[end:end + 4])[0]
        if zlib.crc32(ctype + chunk) & 0xFFFFFFFF != stored_crc:
            raise JerError("corrupt PNG: bad CRC in chunk %r" % ctype)
        yield ctype, chunk
        pos = end + 4
        if ctype == b"IEND":
            return


def _unpack_bits(row, count, depth):
    if depth == 8:
        return list(row[:count])
    per_byte = 8 // depth
    mask = (1 << depth) - 1
    out = []
    for i in range(count):
        shift = 8 - depth * (i % per_byte + 1)
        out.append((row[i // per_byte] >> shift) & mask)
    return out


def read_png(blob):
    """Decode an 8-bit (or 1/2/4-bit gray/palette) PNG into an Image."""
    ihdr = None
    plte = None
    trns = None
    idat = []
    for ctype, chunk in _png_chunks(blob):
        if ctype == b"IHDR":
            if len(chunk) != 13:
                raise JerError("corrupt PNG: IHDR has the wrong size")
            ihdr = struct.unpack(">IIBBBBB", chunk)
        elif ctype == b"PLTE":
            plte = chunk
        elif ctype == b"tRNS":
            trns = chunk
        elif ctype == b"IDAT":
            idat.append(chunk)
    if ihdr is None:
        raise JerError("corrupt PNG: no IHDR chunk")
    if not idat:
        raise JerError("corrupt PNG: no IDAT chunk")

    width, height, depth, ctype, comp, filt, interlace = ihdr
    if width == 0 or height == 0:
        raise JerError("corrupt PNG: zero image size")
    if comp != 0 or filt != 0:
        raise JerError("unsupported PNG: unknown compression or filter method")
    if interlace != 0:
        raise JerError("unsupported PNG: interlaced (Adam7) images are not supported")
    if depth == 16:
        raise JerError("unsupported PNG: 16-bit images are not supported (8-bit only)")
    channels_by_type = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
    if ctype not in channels_by_type:
        raise JerError("corrupt PNG: bad colour type %d" % ctype)
    channels = channels_by_type[ctype]
    if ctype in (2, 4, 6) and depth != 8:
        raise JerError("unsupported PNG: bit depth %d for colour type %d" % (depth, ctype))
    if ctype in (0, 3) and depth not in (1, 2, 4, 8):
        raise JerError("unsupported PNG: bit depth %d" % depth)
    if ctype == 3 and plte is None:
        raise JerError("corrupt PNG: palette image without PLTE")

    try:
        raw = zlib.decompress(b"".join(idat))
    except zlib.error as exc:
        raise JerError("corrupt PNG: cannot inflate image data (%s)" % exc)

    stride = (width * channels * depth + 7) // 8
    bpp = max(1, channels * depth // 8)
    expected = (stride + 1) * height
    if len(raw) < expected:
        raise JerError(
            "corrupt PNG: image data too short (%d of %d bytes)" % (len(raw), expected))

    rows = []
    prev = bytes(stride)
    pos = 0
    for _y in range(height):
        ft = raw[pos]
        pos += 1
        line = raw[pos:pos + stride]
        pos += stride
        recon = _unfilter_line(ft, line, prev, bpp)
        rows.append(recon)
        prev = recon

    maxval = (1 << depth) - 1
    scale = 255 // maxval if maxval else 0

    if ctype == 0:
        if depth == 8:
            data = b"".join(bytes(r[:width]) for r in rows)
        else:
            out = bytearray()
            for r in rows:
                for v in _unpack_bits(r, width, depth):
                    out.append(v * scale)
            data = bytes(out)
        return Image(width, height, "GRAY", data)

    if ctype == 4:
        return Image(width, height, "GA", b"".join(bytes(r[:width * 2]) for r in rows))

    if ctype == 2:
        return Image(width, height, "RGB", b"".join(bytes(r[:width * 3]) for r in rows))

    if ctype == 6:
        return Image(width, height, "RGBA", b"".join(bytes(r[:width * 4]) for r in rows))

    # Paletted image.
    if len(plte) % 3 != 0 or len(plte) == 0:
        raise JerError("corrupt PNG: bad PLTE size")
    count = len(plte) // 3
    palette = [(plte[i * 3], plte[i * 3 + 1], plte[i * 3 + 2]) for i in range(count)]
    alphas = list(trns) if trns else []
    has_alpha = any(a != 255 for a in alphas)
    out = bytearray()
    for r in rows:
        for idx in _unpack_bits(r, width, depth):
            if idx >= count:
                raise JerError("corrupt PNG: palette index out of range")
            r_, g_, b_ = palette[idx]
            out += bytes((r_, g_, b_))
            if has_alpha:
                out.append(alphas[idx] if idx < len(alphas) else 255)
    if has_alpha:
        return Image(width, height, "RGBA", out)
    return Image(width, height, "RGB", out)


# --------------------------------------------------------------------------- #
# PNG writer (for `decode`)
# --------------------------------------------------------------------------- #

def _png_chunk(ctype, data):
    return (struct.pack(">I", len(data)) + ctype + data
            + struct.pack(">I", zlib.crc32(ctype + data) & 0xFFFFFFFF))


def _best_zlib(data):
    best = None
    for strategy in (zlib.Z_DEFAULT_STRATEGY, zlib.Z_FILTERED, zlib.Z_RLE):
        co = zlib.compressobj(9, zlib.DEFLATED, 15, 9, strategy)
        blob = co.compress(data) + co.flush()
        if best is None or len(blob) < len(best):
            best = blob
    return best


def write_png(img):
    """Encode an Image (RGB, RGBA, GRAY, GA) as PNG bytes."""
    if img.mode not in ("RGB", "RGBA", "GRAY", "GA"):
        raise JerError("internal: write_png cannot write mode %s" % img.mode)
    colour_type = {"GRAY": 0, "RGB": 2, "GA": 4, "RGBA": 6}[img.mode]
    bpp = img.channels()
    scanlines = build_stream(img.data, img.width, img.height, bpp, 5)
    ihdr = struct.pack(">IIBBBBB", img.width, img.height, 8, colour_type, 0, 0, 0)
    return (PNG_SIG
            + _png_chunk(b"IHDR", ihdr)
            + _png_chunk(b"IDAT", _best_zlib(scanlines))
            + _png_chunk(b"IEND", b""))


def palette_png(width, height, palette, indices):
    """Write an 8-bit paletted PNG.  Used by benchmark.py for a fair baseline."""
    has_alpha = any(len(p) == 4 and p[3] != 255 for p in palette)
    plte = bytearray()
    trns = bytearray()
    for p in palette:
        plte += bytes(p[:3])
        trns.append(p[3] if len(p) == 4 else 255)
    scanlines = build_stream(indices, width, height, 1, 5)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 3, 0, 0, 0)
    out = PNG_SIG + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"PLTE", bytes(plte))
    if has_alpha:
        out += _png_chunk(b"tRNS", bytes(trns))
    return out + _png_chunk(b"IDAT", _best_zlib(scanlines)) + _png_chunk(b"IEND", b"")


# --------------------------------------------------------------------------- #
# Compression helpers
# --------------------------------------------------------------------------- #

def _zlib_bytes(data, strategy):
    co = zlib.compressobj(9, zlib.DEFLATED, 15, 9, strategy)
    return co.compress(data) + co.flush()


ZLIB_STRATEGIES = (zlib.Z_DEFAULT_STRATEGY, zlib.Z_FILTERED, zlib.Z_RLE)


def _compress_blob(data, codec, param):
    if codec == C_RAW:
        return data
    if codec == C_ZLIB:
        return _zlib_bytes(data, ZLIB_STRATEGIES[param])
    if codec == C_LZMA:
        return lzma.compress(data, format=lzma.FORMAT_RAW, filters=_lzma_filters(param))
    if codec == C_BROTLI:
        if brotli is None:
            raise JerError("brotli is not installed on this machine")
        return brotli.compress(data, quality=11, lgwin=24)
    raise JerError("internal: bad codec %r" % (codec,))


def _decompress_blob(payload, codec, param):
    try:
        if codec == C_RAW:
            return payload
        if codec == C_ZLIB:
            return zlib.decompress(payload)
        if codec == C_LZMA:
            if not 0 <= param < len(LZMA_PROPERTIES):
                raise JerError("corrupt .jer: bad LZMA parameter index %d" % param)
            return lzma.decompress(
                payload, format=lzma.FORMAT_RAW, filters=_lzma_filters(param))
        if codec == C_BROTLI:
            if brotli is None:
                raise JerError(
                    "this .jer file needs brotli support, but the brotli module is not installed")
            return brotli.decompress(payload)
    except JerError:
        raise
    except (zlib.error, lzma.LZMAError, ValueError) as exc:
        raise JerError("corrupt .jer: cannot decompress payload (%s)" % exc)
    raise JerError("corrupt .jer: unknown compression id %r" % (codec,))


def _encode_stream_best(raw, width, height, bpp):
    """Pick the smallest (filter, codec) combination for one raw stream."""
    zlib_candidates = []
    streams = []
    for fmode in range(6):
        stream = build_stream(raw, width, height, bpp, fmode)
        streams.append((fmode, stream))
        best = None
        for pi in range(len(ZLIB_STRATEGIES)):
            blob = _zlib_bytes(stream, ZLIB_STRATEGIES[pi])
            if best is None or len(blob) < len(best[2]):
                best = (C_ZLIB, pi, blob)
        zlib_candidates.append((best[2], fmode, best[0], best[1]))

    order = sorted(zlib_candidates, key=lambda item: len(item[0]))
    best = (order[0][2], order[0][3], order[0][1], order[0][0])
    if len(streams[0][1]) < len(best[3]):
        best = (C_RAW, 0, 0, streams[0][1])

    # LZMA and brotli are slow, so try them only on the two best filters.
    slow_filters = []
    for item in order:
        if item[1] not in slow_filters:
            slow_filters.append(item[1])
        if len(slow_filters) == 2:
            break
    for fmode in slow_filters:
        stream = streams[fmode][1]
        for pi in range(len(LZMA_PROPERTIES)):
            blob = lzma.compress(stream, format=lzma.FORMAT_RAW,
                                 filters=_lzma_filters(pi))
            if len(blob) < len(best[3]):
                best = (C_LZMA, pi, fmode, blob)
        if brotli is not None:
            blob = brotli.compress(stream, quality=11, lgwin=24)
            if len(blob) < len(best[3]):
                best = (C_BROTLI, 0, fmode, blob)
        if len(stream) < len(best[3]):
            best = (C_RAW, 0, fmode, stream)
    return best


# --------------------------------------------------------------------------- #
# Header
# --------------------------------------------------------------------------- #

def _pack_header(colour_mode, compression, flags, filter_mode, codec_param,
                 palette_count, width, height, payload, quality, source_size):
    pcrc = zlib.crc32(payload) & 0xFFFFFFFF
    head = bytearray(struct.pack(
        "<4sBBBBBBHIIII", MAGIC, VERSION, colour_mode, compression, flags,
        filter_mode, codec_param, palette_count, width, height, len(payload), pcrc))
    head += struct.pack("<IBBIH", 0, quality & 0xFF, 0, source_size & 0xFFFFFFFF, 0)
    crc = zlib.crc32(head) & 0xFFFFFFFF
    struct.pack_into("<I", head, 28, crc)
    return bytes(head) + bytes(payload)


def _pack_header2(pipeline, colour_mode, compression, flags, filter_mode,
                  codec_param, palette_count, width, height, payload,
                  source_size):
    pcrc = zlib.crc32(payload) & 0xFFFFFFFF
    head = bytearray(struct.pack(
        "<4sBBBBBBHIIII", MAGIC2, VERSION2, colour_mode, compression, flags,
        filter_mode, codec_param, palette_count, width, height, len(payload), pcrc))
    head += struct.pack("<IBBIH", 0, pipeline, 0, source_size & 0xFFFFFFFF, 0)
    crc = zlib.crc32(head) & 0xFFFFFFFF
    struct.pack_into("<I", head, 28, crc)
    return bytes(head) + bytes(payload)


def _parse_header(blob, magic, version):
    if len(blob) < HEADER_SIZE:
        raise JerError(
            "file is too small to be a .jer image (%d bytes, header needs %d)"
            % (len(blob), HEADER_SIZE))
    (got_magic, got_version, cmode, comp, flags, fmode, cparam, pcount,
     width, height, plen, pcrc) = struct.unpack_from("<4sBBBBBBHIIII", blob, 0)
    if got_magic != magic:
        raise JerError(
            "not a %s file: bad magic %r (expected %r)"
            % (magic.decode(), got_magic, magic))
    if got_version != version:
        raise JerError(
            "unsupported .jer version %d (this reader expects version %d)"
            % (got_version, version))
    stored_crc = struct.unpack_from("<I", blob, 28)[0]
    check = bytearray(blob[:HEADER_SIZE])
    check[28:32] = b"\x00\x00\x00\x00"
    if zlib.crc32(bytes(check)) & 0xFFFFFFFF != stored_crc:
        raise JerError("corrupt .jer: header checksum mismatch")
    extra32, extra33, source_size = struct.unpack_from("<BBI", blob, 32)

    if cmode not in MODE_CHANNELS and cmode != M_PALETTE:
        raise JerError("corrupt .jer: unknown colour mode %d" % cmode)
    if comp not in COMP_NAMES:
        raise JerError("corrupt .jer: unknown compression id %d" % comp)
    if comp == C_ZLIB and cparam >= len(ZLIB_STRATEGIES):
        raise JerError("corrupt .jer: bad zlib parameter index %d" % cparam)
    if comp == C_LZMA and cparam >= len(LZMA_PROPERTIES):
        raise JerError("corrupt .jer: bad LZMA parameter index %d" % cparam)
    if fmode not in FILTER_NAMES:
        raise JerError("corrupt .jer: unknown filter mode %d" % fmode)
    if width == 0 or height == 0 or width > 1_000_000 or height > 1_000_000:
        raise JerError("corrupt .jer: bad image size %dx%d" % (width, height))
    if len(blob) < HEADER_SIZE + plen:
        raise JerError(
            "corrupt .jer: truncated payload (header says %d bytes, file has %d)"
            % (plen, len(blob) - HEADER_SIZE))
    if len(blob) > HEADER_SIZE + plen:
        raise JerError(
            "corrupt .jer: %d unexpected trailing bytes"
            % (len(blob) - HEADER_SIZE - plen))
    if zlib.crc32(blob[HEADER_SIZE:]) & 0xFFFFFFFF != pcrc:
        raise JerError("corrupt .jer: payload checksum mismatch")

    return {
        "version": got_version,
        "color_mode": cmode,
        "compression": comp,
        "flags": flags,
        "filter_mode": fmode,
        "codec_param": cparam,
        "palette_count": pcount,
        "width": width,
        "height": height,
        "payload_len": plen,
        "payload_crc": pcrc,
        "field32": extra32,
        "field33": extra33,
        "source_size": source_size,
    }


def read_header(blob):
    hdr = _parse_header(blob, MAGIC, VERSION)
    hdr["quality"] = hdr["field32"]
    hdr["pipeline"] = PIPE_INTERLEAVED
    cmode = hdr["color_mode"]
    count = hdr["palette_count"]
    if hdr["flags"] & ~(FLAG_LOSSY | FLAG_DITHER | FLAG_PALETTE_ALPHA):
        raise JerError("corrupt .jer: unknown flag bits 0x%02x" % hdr["flags"])
    if cmode == M_PALETTE and not 1 <= count <= 256:
        raise JerError("corrupt .jer: bad palette size %d" % count)
    if cmode != M_PALETTE and count != 0:
        raise JerError("corrupt .jer: palette size set for a non-palette image")
    return hdr


def read_header2(blob):
    hdr = _parse_header(blob, MAGIC2, VERSION2)
    pipeline = hdr["field32"]
    hdr["pipeline"] = pipeline
    hdr["quality"] = 100
    count = hdr["palette_count"]
    cmode = hdr["color_mode"]
    if pipeline not in PIPELINE_NAMES:
        raise JerError("corrupt .jer: unknown JER2 pipeline %d" % pipeline)
    if hdr["flags"] & ~(FLAG_PALETTE_ALPHA | FLAG_RCT):
        raise JerError("corrupt .jer: unknown JER2 flag bits 0x%02x" % hdr["flags"])
    if pipeline == PIPE_PALETTE:
        if cmode != M_PALETTE:
            raise JerError("corrupt .jer: palette pipeline with colour mode %d" % cmode)
        if not 1 <= count <= 256:
            raise JerError("corrupt .jer: bad palette size %d" % count)
    elif pipeline == PIPE_TOKEN:
        if cmode not in (M_RGB, M_RGBA):
            raise JerError("corrupt .jer: token pipeline with colour mode %d" % cmode)
        if not 1 <= count <= 255:
            raise JerError("corrupt .jer: bad token dictionary size %d" % count)
    else:
        if cmode not in MODE_CHANNELS:
            raise JerError("corrupt .jer: pipeline %d needs a full colour mode" % pipeline)
        if count != 0:
            raise JerError("corrupt .jer: palette size set for a non-palette image")
        if pipeline == PIPE_INTERLEAVED and hdr["flags"] & FLAG_RCT:
            raise JerError("corrupt .jer: RCT flag needs the planar pipeline")
    return hdr


def read_header_any(blob):
    if blob[:4] == MAGIC2:
        return read_header2(blob)
    return read_header(blob)


# --------------------------------------------------------------------------- #
# Palette quantisation (median cut + optional Floyd-Steinberg dither)
# --------------------------------------------------------------------------- #

def colours_for_quality(quality):
    """Map --quality (1..100) to a palette size (2..256)."""
    q = max(1, min(100, int(quality)))
    return max(2, min(256, int(round(2 + (q / 100.0) ** 1.6 * 254))))


def _median_cut(entries, ncolours):
    boxes = [list(entries)]
    while len(boxes) < ncolours:
        pick = None
        pick_score = -1
        for i, box in enumerate(boxes):
            if len(box) < 2:
                continue
            count = sum(c for _, c in box)
            ranges = []
            for ch in range(len(box[0][0])):
                values = [v[0][ch] for v in box]
                ranges.append(max(values) - min(values))
            score = max(ranges) * count
            if score > pick_score:
                pick, pick_score = i, score
        if pick is None:
            break
        box = boxes.pop(pick)
        widest = max(range(len(box[0][0])), key=lambda ch: (
            max(v[0][ch] for v in box) - min(v[0][ch] for v in box)))
        box.sort(key=lambda item: item[0][widest])
        total = sum(c for _, c in box)
        acc = 0
        split = 1
        for i, (_colour, count) in enumerate(box):
            acc += count
            if acc * 2 >= total:
                split = i + 1
                break
        split = min(max(split, 1), len(box) - 1)
        boxes.append(box[:split])
        boxes.append(box[split:])
    palette = []
    for box in boxes:
        total = sum(c for _, c in box)
        mean = [0.0] * len(box[0][0])
        for colour, count in box:
            for ch in range(len(colour)):
                mean[ch] += colour[ch] * count
        palette.append(tuple(int(round(v / total)) for v in mean))
    return palette


def _nearest_colour(r, g, b, a, palette):
    best = 0
    best_d = 1 << 60
    for i in range(len(palette)):
        p = palette[i]
        d = (r - p[0]) ** 2 + (g - p[1]) ** 2 + (b - p[2]) ** 2
        if len(p) == 4:
            d += (a - p[3]) ** 2
        if d < best_d:
            best_d = d
            best = i
            if d == 0:
                break
    return best


def quantize(img, ncolours, dither):
    """Return (palette, indices).  img must be RGB or RGBA."""
    if img.mode not in ("RGB", "RGBA"):
        raise JerError("internal: quantize needs RGB or RGBA")
    ch = img.channels()
    hist = Counter()
    data = img.data
    if ch == 3:
        hist.update(tuple(data[i:i + 3]) for i in range(0, len(data), 3))
    else:
        hist.update(tuple(data[i:i + 4]) for i in range(0, len(data), 4))

    if len(hist) <= ncolours:
        palette = [colour for colour, _count in hist.most_common()]
    else:
        palette = _median_cut(hist.items(), ncolours)

    width, height = img.width, img.height
    out = bytearray(width * height)

    if not dither:
        cache = {}
        pos = 0
        for i in range(width * height):
            colour = tuple(data[pos:pos + ch])
            pos += ch
            idx = cache.get(colour)
            if idx is None:
                if ch == 4:
                    idx = _nearest_colour(colour[0], colour[1], colour[2], colour[3], palette)
                else:
                    idx = _nearest_colour(colour[0], colour[1], colour[2], 255, palette)
                cache[colour] = idx
            out[i] = idx
        return palette, bytes(out)

    # Floyd-Steinberg error diffusion, serpentine order.
    rows = []
    for y in range(height):
        row = []
        base = y * width * ch
        for x in range(width):
            row.append([float(data[base + x * ch + c]) for c in range(3)])
        rows.append(row)
    alphas = None
    if ch == 4:
        alphas = [[data[(y * width + x) * 4 + 3] for x in range(width)]
                  for y in range(height)]

    for y in range(height):
        left_to_right = (y % 2 == 0)
        xs = range(width) if left_to_right else range(width - 1, -1, -1)
        step = 1 if left_to_right else -1
        for x in xs:
            cur = rows[y][x]
            r = 0 if cur[0] < 0 else (255 if cur[0] > 255 else int(cur[0] + 0.5))
            g = 0 if cur[1] < 0 else (255 if cur[1] > 255 else int(cur[1] + 0.5))
            b = 0 if cur[2] < 0 else (255 if cur[2] > 255 else int(cur[2] + 0.5))
            a = alphas[y][x] if alphas is not None else 255
            idx = _nearest_colour(r, g, b, a, palette)
            out[y * width + x] = idx
            p = palette[idx]
            err = (cur[0] - p[0], cur[1] - p[1], cur[2] - p[2])

            def spread(tx, ty, factor):
                if 0 <= tx < width and 0 <= ty < height:
                    target = rows[ty][tx]
                    target[0] += err[0] * factor
                    target[1] += err[1] * factor
                    target[2] += err[2] * factor

            spread(x + step, y, 7 / 16.0)
            spread(x - step, y + 1, 3 / 16.0)
            spread(x, y + 1, 5 / 16.0)
            spread(x + step, y + 1, 1 / 16.0)
    return palette, bytes(out)


# --------------------------------------------------------------------------- #
# Encoding
# --------------------------------------------------------------------------- #

def _drop_opaque_alpha(img):
    if img.mode == "RGBA" and all(v == 255 for v in img.data[3::4]):
        out = bytearray(img.width * img.height * 3)
        for i in range(img.width * img.height):
            out[i * 3:i * 3 + 3] = img.data[i * 4:i * 4 + 3]
        return Image(img.width, img.height, "RGB", out)
    if img.mode == "GA" and all(v == 255 for v in img.data[1::2]):
        return Image(img.width, img.height, "GRAY", img.data[::2])
    return img


def _lossy_input(img):
    if img.mode == "RGB":
        return img
    if img.mode == "RGBA":
        return img
    if img.mode == "GRAY":
        out = bytearray(img.width * img.height * 3)
        for i, v in enumerate(img.data):
            out[i * 3:i * 3 + 3] = bytes((v, v, v))
        return Image(img.width, img.height, "RGB", out)
    if img.mode == "GA":
        out = bytearray(img.width * img.height * 4)
        for i in range(img.width * img.height):
            v = img.data[i * 2]
            out[i * 4:i * 4 + 4] = bytes((v, v, v, img.data[i * 2 + 1]))
        return Image(img.width, img.height, "RGBA", out)
    raise JerError("internal: unsupported mode %s" % img.mode)


def encode_lossless(img, source_size=0):
    """Encode an Image without quality loss.  Returns .jer bytes."""
    img = _drop_opaque_alpha(img)
    cmode = CHANNELS_MODE[img.mode]
    codec, cparam, fmode, blob = _encode_stream_best(
        img.data, img.width, img.height, img.channels())
    return _pack_header(cmode, codec, 0, fmode, cparam, 0,
                        img.width, img.height, blob, 100, source_size)


def encode_lossy(img, quality=85, dither=False, source_size=0):
    """Quantise to a palette and encode.  Returns (jer bytes, palette, indices)."""
    img = _lossy_input(img)
    ncolours = colours_for_quality(quality)
    palette, indices = quantize(img, ncolours, dither)
    has_alpha = any(len(p) == 4 for p in palette)
    entry = 4 if has_alpha else 3
    palette_bytes = bytearray()
    for p in palette:
        palette_bytes += bytes(p[:entry])
    codec, cparam, fmode, blob = _encode_stream_best(
        indices, img.width, img.height, 1)
    flags = FLAG_LOSSY
    if dither:
        flags |= FLAG_DITHER
    if has_alpha:
        flags |= FLAG_PALETTE_ALPHA
    jer = _pack_header(M_PALETTE, codec, flags, fmode, cparam, len(palette),
                       img.width, img.height, bytes(palette_bytes) + blob,
                       quality, source_size)
    # Palette indices can be larger than the predicted original on very smooth
    # images (a gradient, for example).  Then the lossless result is both
    # smaller and better, so keep it.
    lossless = encode_lossless(img, source_size)
    if len(lossless) < len(jer):
        return lossless, palette, indices
    return jer, palette, indices


def encode_image(img, lossy=False, quality=85, dither=False, source_size=0):
    if lossy:
        return encode_lossy(img, quality, dither, source_size)[0]
    return encode_lossless(img, source_size)


# --------------------------------------------------------------------------- #
# JER2: lossless, symbol/predictor based, smallest result wins
# --------------------------------------------------------------------------- #

def _zlib_screen(stream):
    """Cheap size estimate used to rank candidate transforms."""
    best = len(stream)
    for strategy in (zlib.Z_DEFAULT_STRATEGY, zlib.Z_FILTERED):
        best = min(best, len(_zlib_bytes(stream, strategy)))
    return best


def _best_codec(stream):
    """Smallest codec blob for one stream (raw, zlib, LZMA, brotli)."""
    candidates = [(C_RAW, 0, stream)]
    for pi in range(len(ZLIB_STRATEGIES)):
        candidates.append((C_ZLIB, pi, _zlib_bytes(stream, ZLIB_STRATEGIES[pi])))
    best = min(candidates, key=lambda item: len(item[2]))
    if len(stream) >= 32:
        for pi in (0, 1):  # two property sets are enough in practice
            blob = lzma.compress(stream, format=lzma.FORMAT_RAW,
                                 filters=_lzma_filters(pi))
            if len(blob) < len(best[2]):
                best = (C_LZMA, pi, blob)
        if brotli is not None:
            blob = brotli.compress(stream, quality=11, lgwin=24)
            if len(blob) < len(best[2]):
                best = (C_BROTLI, 0, blob)
    return best


def _image_planes(img, rct):
    """Split an image into one byte plane per channel (optionally RCT)."""
    ch = img.channels()
    data = img.data
    if ch == 1:
        return [data]
    if ch == 2:
        return [data[0::2], data[1::2]]
    red = data[0::ch]
    green = data[1::ch]
    blue = data[2::ch]
    if rct:
        planes = [bytes((r - g) & 0xFF for r, g in zip(red, green)), green,
                  bytes((b - g) & 0xFF for b, g in zip(blue, green))]
    else:
        planes = [red, green, blue]
    if ch == 4:
        planes.append(data[3::ch])
    return planes


def _planar_stream(planes, width, height, filter_mode):
    return b"".join(build_stream(p, width, height, 1, filter_mode) for p in planes)


def _planar_candidate(img):
    """Best (codec, param, filter, rct, blob) over planar variants, or None."""
    if img.channels() < 3:
        return None
    scored = []
    for rct in (False, True):
        planes = _image_planes(img, rct)
        for fmode in (0, 1, 2, 4, 5):
            stream = _planar_stream(planes, img.width, img.height, fmode)
            scored.append((_zlib_screen(stream), stream, rct, fmode))
    scored.sort(key=lambda item: item[0])
    best = None
    for _score, stream, rct, fmode in scored[:2]:
        codec, param, blob = _best_codec(stream)
        if best is None or len(blob) < len(best[4]):
            best = (codec, param, fmode, rct, blob)
    return best


def _exact_palette(img):
    """Return (palette entries, indices) when the image has at most 256 colours."""
    ch = img.channels()
    if ch not in (3, 4):
        return None
    data = img.data
    hist = Counter(data[i:i + ch] for i in range(0, len(data), ch))
    if not 1 <= len(hist) <= 256:
        return None
    by_luma = sorted(hist, key=lambda c: (c[0] * 299 + c[1] * 587 + c[2] * 114, c))
    by_use = [c for c, _count in hist.most_common()]
    best = None
    for palette in (by_luma, by_use):
        mapping = {colour: i for i, colour in enumerate(palette)}
        indices = bytes(mapping[data[i:i + ch]] for i in range(0, len(data), ch))
        scored = []
        for fmode in (0, 1, 2, 4, 5):
            stream = build_stream(indices, img.width, img.height, 1, fmode)
            scored.append((_zlib_screen(stream), stream, fmode))
        scored.sort(key=lambda item: item[0])
        for _score, stream, fmode in scored[:2]:
            codec, param, blob = _best_codec(stream)
            total = len(blob) + len(palette) * ch
            if best is None or total < best[0]:
                best = (total, codec, param, fmode, palette, blob)
    return best


def _token_candidate(img):
    """Frequent colours become one-byte symbols; other pixels use an escape."""
    ch = img.channels()
    if ch not in (3, 4):
        return None
    data = img.data
    hist = Counter(data[i:i + ch] for i in range(0, len(data), ch))
    unique = len(hist)
    if unique < 2:
        return None
    sizes = set()
    if unique <= 255:
        sizes.add(unique)
    sizes.update(k for k in (8, 32, 128, 250) if k < unique)
    scored = []
    for k in sorted(sizes):
        palette = [c for c, _count in hist.most_common(k)]
        mapping = {colour: i for i, colour in enumerate(palette)}
        stream = bytearray()
        for i in range(0, len(data), ch):
            colour = data[i:i + ch]
            token = mapping.get(colour)
            if token is None:
                stream.append(k)
                stream += colour
            else:
                stream.append(token)
        scored.append((_zlib_screen(bytes(stream)), bytes(stream), palette))
    scored.sort(key=lambda item: item[0])
    best = None
    for _score, stream, palette in scored[:2]:
        codec, param, blob = _best_codec(stream)
        total = 2 + len(palette) * ch + len(blob)
        if best is None or total < best[0]:
            best = (total, codec, param, palette, blob)
    return best


def encode_jer2(img, source_size=0):
    """Encode an image as lossless JER2, picking the smallest pipeline."""
    img = _drop_opaque_alpha(img)
    ch = img.channels()
    cmode = CHANNELS_MODE[img.mode]
    width, height = img.width, img.height
    best = None  # (payload, pipeline, colour mode, flags, filter, codec, param, count)

    codec, param, fmode, blob = _encode_stream_best(img.data, width, height, ch)
    best = (blob, PIPE_INTERLEAVED, cmode, 0, fmode, codec, param, 0)

    planar = _planar_candidate(img)
    if planar is not None:
        codec, param, fmode, rct, blob = planar
        if len(blob) < len(best[0]):
            flags = FLAG_RCT if rct else 0
            best = (blob, PIPE_PLANAR, cmode, flags, fmode, codec, param, 0)

    palette = _exact_palette(img)
    if palette is not None:
        _total, codec, param, fmode, colours, blob = palette
        payload = b"".join(bytes(c) for c in colours) + blob
        if len(payload) < len(best[0]):
            flags = FLAG_PALETTE_ALPHA if ch == 4 else 0
            best = (payload, PIPE_PALETTE, M_PALETTE, flags, fmode, codec,
                    param, len(colours))

    token = _token_candidate(img)
    if token is not None:
        _total, codec, param, palette_entries, blob = token
        payload = (struct.pack("<H", len(palette_entries))
                   + b"".join(bytes(c) for c in palette_entries) + blob)
        if len(payload) < len(best[0]):
            flags = FLAG_PALETTE_ALPHA if ch == 4 else 0
            best = (payload, PIPE_TOKEN, cmode, flags, 0, codec, param,
                    len(palette_entries))

    payload, pipeline, out_mode, flags, fmode, codec, param, count = best
    return _pack_header2(pipeline, out_mode, codec, flags, fmode, param, count,
                         width, height, payload, source_size)


# --------------------------------------------------------------------------- #
# Decoding
# --------------------------------------------------------------------------- #

def _decode_v1(blob):
    """Decode a JER1 (version 1) file."""
    hdr = read_header(blob)
    payload = blob[HEADER_SIZE:]
    width, height = hdr["width"], hdr["height"]
    flags = hdr["flags"]
    fmode = hdr["filter_mode"]

    if hdr["color_mode"] == M_PALETTE:
        count = hdr["palette_count"]
        entry = 4 if flags & FLAG_PALETTE_ALPHA else 3
        need = count * entry
        if len(payload) < need:
            raise JerError("corrupt .jer: palette data is truncated")
        palette = []
        for i in range(count):
            vals = payload[i * entry:(i + 1) * entry]
            palette.append(tuple(vals) if entry == 4 else (vals[0], vals[1], vals[2]))
        indices = unfilter_stream(
            fmode, _decompress_blob(payload[need:], hdr["compression"],
                                    hdr["codec_param"]),
            width, height, 1)
        out = bytearray()
        if entry == 4:
            for idx in indices:
                if idx >= count:
                    raise JerError("corrupt .jer: palette index %d is out of range" % idx)
                out += bytes(palette[idx])
            return Image(width, height, "RGBA", out)
        for idx in indices:
            if idx >= count:
                raise JerError("corrupt .jer: palette index %d is out of range" % idx)
            out += bytes(palette[idx][:3])
        return Image(width, height, "RGB", out)

    bpp = MODE_CHANNELS[hdr["color_mode"]]
    raw = _decompress_blob(payload, hdr["compression"], hdr["codec_param"])
    data = unfilter_stream(fmode, raw, width, height, bpp)
    mode = MODE_STR[hdr["color_mode"]]
    return Image(width, height, mode, data)


def _palette_entries(blob, count, entry_size):
    out = []
    for i in range(count):
        vals = blob[i * entry_size:(i + 1) * entry_size]
        if len(vals) != entry_size:
            raise JerError("corrupt .jer: palette data is truncated")
        out.append(tuple(vals))
    return out


def decode_jer2(blob):
    """Decode a JER2 (version 2) lossless file."""
    hdr = read_header2(blob)
    payload = blob[HEADER_SIZE:]
    width, height = hdr["width"], hdr["height"]
    fmode = hdr["filter_mode"]
    flags = hdr["flags"]
    pipeline = hdr["pipeline"]
    cmode = hdr["color_mode"]
    ch = MODE_CHANNELS.get(cmode)

    if pipeline == PIPE_PALETTE:
        entry = 4 if flags & FLAG_PALETTE_ALPHA else 3
        need = hdr["palette_count"] * entry
        if len(payload) < need:
            raise JerError("corrupt .jer: palette data is truncated")
        palette = _palette_entries(payload, hdr["palette_count"], entry)
        raw = _decompress_blob(payload[need:], hdr["compression"],
                               hdr["codec_param"])
        indices = unfilter_stream(fmode, raw, width, height, 1)
        out = bytearray()
        for idx in indices:
            if idx >= len(palette):
                raise JerError("corrupt .jer: palette index %d is out of range" % idx)
            out += bytes(palette[idx])
        mode = "RGBA" if entry == 4 else "RGB"
        return Image(width, height, mode, out)

    if pipeline == PIPE_TOKEN:
        entry = 4 if flags & FLAG_PALETTE_ALPHA else 3
        count = hdr["palette_count"]
        if len(payload) < 2:
            raise JerError("corrupt .jer: token dictionary is truncated")
        stored = struct.unpack_from("<H", payload, 0)[0]
        if stored != count:
            raise JerError(
                "corrupt .jer: token dictionary count %d does not match header %d"
                % (stored, count))
        need = 2 + count * entry
        if len(payload) < need:
            raise JerError("corrupt .jer: token dictionary is truncated")
        palette = _palette_entries(payload[2:], count, entry)
        raw = _decompress_blob(payload[need:], hdr["compression"],
                               hdr["codec_param"])
        pixels = width * height
        out = bytearray()
        pos = 0
        for pixel in range(pixels):
            if pos >= len(raw):
                raise JerError("corrupt .jer: token stream ends after %d of %d pixels"
                               % (pixel, pixels))
            token = raw[pos]
            pos += 1
            if token < count:
                out += bytes(palette[token])
            elif token == count:
                if pos + entry > len(raw):
                    raise JerError("corrupt .jer: literal pixel is truncated")
                out += raw[pos:pos + entry]
                pos += entry
            else:
                raise JerError("corrupt .jer: token %d is out of range" % token)
        if pos != len(raw):
            raise JerError("corrupt .jer: %d unexpected bytes after the last pixel"
                           % (len(raw) - pos))
        return Image(width, height, MODE_STR[cmode], out)

    raw = _decompress_blob(payload, hdr["compression"], hdr["codec_param"])

    if pipeline == PIPE_INTERLEAVED:
        data = unfilter_stream(fmode, raw, width, height, ch)
        return Image(width, height, MODE_STR[cmode], data)

    # PIPE_PLANAR: one filtered plane per channel, concatenated.
    plane_len = height * (width + 1) if fmode == 5 else height * width
    if len(raw) != plane_len * ch:
        raise JerError(
            "corrupt .jer: planar data is %d bytes, expected %d"
            % (len(raw), plane_len * ch))
    planes = []
    for i in range(ch):
        part = raw[i * plane_len:(i + 1) * plane_len]
        planes.append(unfilter_stream(fmode, part, width, height, 1))
    pixels = width * height
    rct = bool(flags & FLAG_RCT)
    if ch == 1:
        return Image(width, height, "GRAY", planes[0])
    if ch == 2:
        out = bytearray(pixels * 2)
        out[0::2] = planes[0]
        out[1::2] = planes[1]
        return Image(width, height, "GA", out)
    green = planes[1]
    red = planes[0]
    blue = planes[2]
    if rct:
        red = bytes((r + g) & 0xFF for r, g in zip(red, green))
        blue = bytes((b + g) & 0xFF for b, g in zip(blue, green))
    if ch == 3:
        out = bytearray(pixels * 3)
        out[0::3] = red
        out[1::3] = green
        out[2::3] = blue
        return Image(width, height, "RGB", out)
    out = bytearray(pixels * 4)
    out[0::4] = red
    out[1::4] = green
    out[2::4] = blue
    out[3::4] = planes[3]
    return Image(width, height, "RGBA", out)


def decode_bytes(blob):
    """Decode JER1 or JER2 bytes into an Image."""
    if blob[:4] == MAGIC2:
        return decode_jer2(blob)
    return _decode_v1(blob)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def _read_file(path):
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except OSError as exc:
        raise JerError("cannot read %s: %s" % (path, exc))


def _write_file(path, blob):
    try:
        with open(path, "wb") as fh:
            fh.write(blob)
    except OSError as exc:
        raise JerError("cannot write %s: %s" % (path, exc))


def _mode_text(hdr):
    text = MODE_NAMES[hdr["color_mode"]]
    if hdr["color_mode"] == M_PALETTE:
        text += " (%d colours%s)" % (
            hdr["palette_count"],
            ", dithered" if hdr["flags"] & FLAG_DITHER else "")
    if hdr["flags"] & FLAG_LOSSY:
        text += ", lossy q%d" % hdr["quality"]
    else:
        text += ", lossless"
    return text


def cmd_encode(args):
    blob = _read_file(args.input)
    img = read_png(blob)
    if args.lossy:
        out, _palette, _indices = encode_lossy(
            img, args.quality, args.dither, source_size=len(blob))
        mode = "JER1 smallest (lossy q%d%s)" % (
            args.quality, ", dither" if args.dither else "")
    elif args.v1:
        out = encode_lossless(img, source_size=len(blob))
        mode = "JER1 lossless"
    else:
        out = encode_jer2(img, source_size=len(blob))
        mode = "JER2 lossless"
    _write_file(args.output, out)
    ratio = 100.0 * len(out) / len(blob) if blob else 0.0
    print("%s -> %s: %s, %d bytes (%.1f%% of the PNG size)"
          % (args.input, args.output, mode, len(out), ratio))
    return 0


def cmd_decode(args):
    blob = _read_file(args.input)
    img = decode_bytes(blob)
    _write_file(args.output, write_png(img))
    print("%s -> %s: %dx%d %s"
          % (args.input, args.output, img.width, img.height, img.mode))
    return 0


def cmd_info(args):
    blob = _read_file(args.input)
    hdr = read_header_any(blob)
    print("file:         %s" % args.input)
    print("format:       JER%d%s" % (
        hdr["version"],
        (" (pipeline: %s)" % PIPELINE_NAMES[hdr["pipeline"]])
        if hdr["version"] == 2 else ""))
    print("size:         %d bytes" % len(blob))
    if hdr["source_size"]:
        saved = 100.0 * (1.0 - len(blob) / hdr["source_size"])
        print("original PNG: %d bytes (saved %.1f%%)" % (hdr["source_size"], saved))
    else:
        print("original PNG: unknown")
    print("dimensions:   %dx%d" % (hdr["width"], hdr["height"]))
    print("mode:         %s" % _mode_text(hdr))
    print("compression:  %s (param %d)" % (COMP_NAMES[hdr["compression"]],
                                           hdr["codec_param"]))
    print("predictor:    %s" % FILTER_NAMES[hdr["filter_mode"]])
    print("payload:      %d bytes" % hdr["payload_len"])
    print("version:      %d" % hdr["version"])
    return 0


def build_parser():
    p = argparse.ArgumentParser(
        prog="jer.py", description="Encode and decode .jer images (format v1).")
    sub = p.add_subparsers(dest="command", required=True)

    e = sub.add_parser("encode", help="PNG -> .jer")
    e.add_argument("input")
    e.add_argument("output")
    e.add_argument("--v1", action="store_true",
                   help="write a legacy JER1 lossless file instead of JER2")
    e.add_argument("--lossy", action="store_true",
                   help="legacy JER1 palette mode (loses quality; not JER2)")
    e.add_argument("--quality", type=int, default=85,
                   help="legacy JER1 quality 1..100 (default 85)")
    e.add_argument("--dither", action="store_true",
                   help="legacy JER1 Floyd-Steinberg dithering")
    e.set_defaults(func=cmd_encode)

    d = sub.add_parser("decode", help=".jer -> PNG")
    d.add_argument("input")
    d.add_argument("output")
    d.set_defaults(func=cmd_decode)

    i = sub.add_parser("info", help="show .jer header and size details")
    i.add_argument("input")
    i.set_defaults(func=cmd_info)
    return p


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except JerError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
