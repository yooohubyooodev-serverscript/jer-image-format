# .jer image format — version 2 (JER2)

JER2 is a **lossless** image container. It always decodes back to exactly the
same pixels. The goal is the smallest possible file.

The design follows one idea: turn the picture into a stream of symbols first
(pixel bytes split into planes, palette indices, colour tokens), then compress
that symbol stream with a strong general compressor (LZMA, zlib or brotli).
ZIP/deflate alone compresses the raw interleaved bytes with no picture-aware
transform, so it has to store more.

There are four lossless pipelines. The encoder builds all of them and keeps the
smallest one:

| ID | Pipeline | What becomes the symbol stream |
|---:|---|---|
| 0 | interleaved predictors | raw pixel bytes, filtered row by row |
| 1 | planar channels | one plane per colour channel (R, G, B, A), RSA transform optional, each plane filtered |
| 2 | exact palette | palette of the image's real colours (max 256) + one index symbol per pixel |
| 3 | pixel tokens | frequent colours become one-byte symbols, other pixels use an escape symbol plus their value |

Every integer is **little-endian**.

```
+---------------------+ 40 bytes
| header              |
+---------------------+
| payload             | header.payload_len bytes
+---------------------+
```

## 1. Header (40 bytes)

| Offset | Size | Field | Notes |
|-------:|-----:|-------|-------|
| 0 | 4 | magic | ASCII `JER2` |
| 4 | 1 | version | `2` |
| 5 | 1 | colour mode | 0=RGB, 1=RGBA, 2=gray, 3=gray+alpha, 4=palette |
| 6 | 1 | compression | 0=raw, 1=zlib, 2=LZMA, 3=brotli |
| 7 | 1 | flags | bit2 palette/token entries have alpha, bit3 RCT was used |
| 8 | 1 | filter mode | 0=none, 1=Sub, 2=Up, 3=Average, 4=Paeth, 5=adaptive |
| 9 | 1 | codec param | zlib strategy index or LZMA property index |
| 10 | 2 | palette count | palette pipeline: 1..256, token pipeline: 1..255, otherwise 0 |
| 12 | 4 | width | pixels, 1..1,000,000 |
| 16 | 4 | height | pixels, 1..1,000,000 |
| 20 | 4 | payload length | bytes after the header |
| 24 | 4 | payload CRC-32 | CRC-32 of all payload bytes |
| 28 | 4 | header CRC-32 | see below |
| 32 | 1 | pipeline | 0..3, see the table above |
| 33 | 1 | reserved | must be 0 |
| 34 | 4 | source size | size of the original PNG in bytes, 0 if unknown |
| 38 | 2 | reserved | must be 0 |

**Header CRC:** take the 40 header bytes, set bytes 28..31 to zero, compute
CRC-32 (PNG/zlib polynomial, initial value 0xFFFFFFFF) and store it at offset
28. Do not include anything after byte 39.

A decoder MUST reject, with a clear message, a file where:

* the magic is not `JER2` (version 1 files use `JER1`, see section 9),
* the version is not 2,
* the header CRC is wrong,
* `payload_len` does not match the bytes after the header,
* the payload CRC is wrong,
* the payload cannot be decompressed with the declared codec,
* the pipeline does not fit the colour mode (for example palette pipeline
  with RGB mode, or token pipeline with grey mode),
* a filter type is outside 0..5,
* the decoded byte count differs from the size the header promises,
* a palette index or a token is out of range.

## 2. Colour modes and pixel bytes

| Colour mode | Bytes per pixel | Meaning |
|---|---|---|
| 0 | 3 | R, G, B |
| 1 | 4 | R, G, B, A |
| 2 | 1 | grey |
| 3 | 2 | grey, A |
| 4 | 1 | palette index |

Pixels are stored row by row, left to right, no padding and no per-row bytes
of their own. `bpp` in the filter section is the bytes-per-pixel value above
for modes 0..3, and 1 for palette indices.

If every alpha value is 255, an encoder should drop the alpha channel and use
RGB (or grey); this is still lossless.

## 3. Row filters

Filters are reversible modulo 256. For byte `x` at offset `i` of a row:

* `left` = byte at `i - bpp` in the same row, or 0 when `i < bpp`
* `up` = byte at the same offset in the previous reconstructed row, or 0
  in row 0
* `upleft` = byte at `i - bpp` in the previous reconstructed row, or 0
  when `i < bpp` or in row 0

| Filter | Values to store |
|---|---|
| 0 (None) | `x` |
| 1 (Sub) | `x - left` |
| 2 (Up) | `x - up` |
| 3 (Average) | `x - floor((left + up) / 2)` |
| 4 (Paeth) | `x - Paeth(left, up, upleft)` |

`Paeth(a, b, c)`:

```
p = a + b - c
pa = abs(p - a); pb = abs(p - b); pc = abs(p - c)
if pa <= pb and pa <= pc: return a
if pb <= pc: return b
return c
```

Filter modes in the header:

* `0` — no filters, no filter bytes. Stream length = `height * stride`.
* `1..4` — every row uses that filter. No filter bytes, length = `height * stride`.
* `5` — each row starts with a one-byte filter type, chosen by the encoder to
  minimise the sum of absolute signed byte values. Length =
  `height * (stride + 1)`.

For planar data, filtering restarts for every plane, with `stride = width`
and the plane's own row 0 at the top. Filter mode 5 stores filter bytes for
each row of each plane.

## 4. Pipelines

### 4.1 Pipeline 0 — interleaved predictors

The symbol stream is exactly `bpp * width * height` pixel bytes in row order.
Apply the header's filter mode, compress, and store as the whole payload.

### 4.2 Pipeline 1 — planar channels

Only RGB and RGBA images use this pipeline in the reference encoder (the
decoder also accepts grey and grey+alpha with one or two planes).

Split the image into planes of `width * height` bytes each:

* normal order: R, G, B, A (or grey, A),
* when flag bit3 is set: `R - G`, `G`, `B - G`, A.

The RCT (reversible colour transform) is undone with `R = (R-G) + G` and
`B = (B-G) + G`, all modulo 256. It decorrelates the channels, so the
remaining planes have smaller values and compress better.

Filter every plane separately with the header's filter mode, then concatenate
the planes in order. Compress the result. The payload is that blob.

### 4.3 Pipeline 2 — exact palette (colour symbols)

This pipeline is only allowed when the image has **at most 256 distinct
colours**. It is lossless: no colour is changed or removed.

* Build the palette from the image's real colours. Entry order is free; the
  reference encoder tries sort-by-luminance and sort-by-frequency and keeps
  the smaller result.
* Replace every pixel by its palette index (0..count-1).
* Payload = palette entries (`count * 3` bytes for RGB, `count * 4` for RGBA,
  entries in palette order) followed by the compressed, filtered index stream.
  The palette bytes are not compressed.
* Header: colour mode 4, palette count = number of entries, flag bit2 set
  when entries have alpha.

### 4.4 Pipeline 3 — pixel tokens

This is the "picture becomes letters" step. Frequent colours become one-byte
symbols:

* Dictionary of `count` colours (1..255), stored uncompressed right after a
  2-byte little-endian count that must equal the header's palette count.
* Token values `0..count-1` mean the matching dictionary colour.
* Token value `count` is the escape: read the next 3 (or 4) bytes as a literal
  pixel value.
* Values above `count` are invalid.
* The token stream has exactly `width * height` pixels. It is compressed and
  placed after the dictionary. No row filters are used.

Header: colour mode RGB or RGBA, palette count = dictionary size, flag bit2
set for 4-byte entries.

## 5. Compression

| ID | Codec | Details |
|---:|---|---|
| 0 | none | payload is the symbol stream |
| 1 | zlib | a standard zlib stream; `codec_param` is only an encoder hint |
| 2 | LZMA | raw LZMA1 stream, 8 MiB dictionary, `nice_len=273`, `mf=BT4`, `mode=normal`, `depth=0`, properties from the table below |
| 3 | brotli | brotli stream, quality 11, window 24 |

LZMA `codec_param`:

| Param | lc | lp | pb |
|---:|---:|---:|---:|
| 0 | 3 | 0 | 2 |
| 1 | 3 | 0 | 0 |
| 2 | 2 | 0 | 0 |

Brotli is optional. A decoder without brotli must report a clear error when it
meets compression ID 3. Files written with brotli need brotli to decode.

## 6. Encoder algorithm

1. Read the PNG (8-bit RGB/RGBA/grey/grey+alpha/palette; 1/2/4-bit grey and
   palette are supported; 16-bit and interlaced files are rejected).
2. Drop a fully opaque alpha channel.
3. Build candidate streams:
   * **interleaved**: filter modes 0,1,2,3,4,5;
   * **planar**: RCT off/on × filter modes 0,1,2,4,5 (RGB/RGBA only);
   * **exact palette**: two palette orders × filter modes 0,1,2,4,5, only if
     distinct colours ≤ 256;
   * **tokens**: dictionary sizes from the image's distinct-colour count and
     from 8, 32, 128, 250 (only values below the distinct count).
4. Rank candidates cheaply with zlib, then compress the best two of each
   group with LZMA property sets 0 and 1 and with brotli when available. A raw
   (uncompressed) stream is also a candidate.
5. Compare total payload sizes, including the uncompressed palette or token
   dictionary prefix, and keep the smallest.
6. Write the header: pipeline, colour mode, flags, filter mode, codec and
   `source_size` (the input PNG size).

## 7. Why this is smaller than ZIP/deflate

* ZIP compresses raw, interleaved pixel bytes. This format first removes
  spatial and cross-channel redundancy with row predictors and planar/RCT
  transforms. The bytes that reach the compressor are mostly small residuals,
  so the same compressor needs fewer bits.
* LZMA finds long matches and codes them with a context model; on filtered
  image data it beats deflate by a wide margin. zlib remains a candidate for
  tiny images where LZMA headers cost more.
* The symbol pipelines remove whole bytes per pixel: one index byte instead of
  three RGB bytes for flat art, and exactly the real palette (no lossy
  quantisation).
* For pure random noise there is nothing to exploit. Then all candidates are
  close to raw size, and the format only wins by a fraction of a percent. The
  encoder still picks the smallest result.

## 8. Decoder algorithm

1. Check the header (section 1) and the CRCs.
2. Read the palette or token dictionary prefix when the pipeline needs it.
3. Decompress the remaining payload.
4. Undo the pipeline:
   * interleaved: unfilter the stream with `bpp` bytes per pixel;
   * planar: split the decompressed stream into `channels` equal filtered
     planes, unfilter each with `bpp=1`, undo RCT when flag bit3 is set, then
     interleave the channels;
   * palette: unfilter the indices with `bpp=1`, replace each index with its
     palette entry, reject indices ≥ count;
   * tokens: read `width * height` tokens, reject tokens > count, reject
     truncated literals and extra trailing bytes.
5. Write the pixels as PNG colour type 0, 2, 4 or 6, 8-bit.

## 9. JER1 compatibility

JER1 (`JER1`, version 1) is the previous format. It is still readable and the
CLI can write it with `--v1` (lossless) or `--lossy` (palette, quality loss).
JER1 uses the same 40-byte header, but byte 32 is `quality` instead of
`pipeline`, flags bit0/bit1 mean lossy/dither, and its payload layout is
described in the JER1 appendix below.

## 10. Reference values

* Header: 40 bytes, magic `JER2`, version 2.
* Maximum palette or token dictionary: 256 / 255 entries.
* Reference implementation: `jer.py` (`encode_jer2`, `decode_jer2`).

## Appendix — JER1 payload layout (legacy)

JER1 palette mode stores the palette uncompressed at the start of the payload,
followed by the compressed filtered index stream. Other modes store the
compressed filtered pixel stream directly. Lossy JER1 quantises colours with
median cut and optional Floyd–Steinberg dithering; quality 1..100 maps to
`clamp(round(2 + (quality/100)^1.6 * 254), 2, 256)` colours. JER1 has no
planar, RCT or token pipelines.
