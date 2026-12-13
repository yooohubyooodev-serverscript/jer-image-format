// docs/jer2.js -- PNG reader/writer and JER2 codec for the browser.
// No dependencies. Works in a browser and in Node 18+ (which has
// CompressionStream/DecompressionStream).
//
// The JER2 header and pipelines follow SPEC.md. This implementation uses
// zlib/deflate only, because browsers have no LZMA.

const PNG_SIGNATURE = new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10]);
const JER2_MAGIC = new Uint8Array([74, 69, 82, 50]); // "JER2"
const HEADER_SIZE = 40;

export const COLOR_MODES = {
  RGB: 0,
  RGBA: 1,
  GRAY: 2,
  GA: 3,
  PALETTE: 4,
};

export const PIPELINE_NAMES = {
  0: 'interleaved',
  1: 'planar',
  2: 'palette',
  3: 'token',
};

export const MODE_NAMES = {
  0: 'rgb',
  1: 'rgba',
  2: 'gray',
  3: 'gray+alpha',
  4: 'palette',
};

const FLAG_PALETTE_ALPHA = 0x04;
const FLAG_RCT = 0x08;

// --------------------------------------------------------------------------
// Small helpers
// --------------------------------------------------------------------------

const CRC_TABLE = (() => {
  const table = new Uint32Array(256);
  for (let n = 0; n < 256; n++) {
    let c = n;
    for (let k = 0; k < 8; k++) {
      c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    }
    table[n] = c >>> 0;
  }
  return table;
})();

export function crc32(bytes, start = 0, end = bytes.length) {
  let c = 0xffffffff;
  for (let i = start; i < end; i++) {
    c = CRC_TABLE[(c ^ bytes[i]) & 0xff] ^ (c >>> 8);
  }
  return (c ^ 0xffffffff) >>> 0;
}

function adler32(bytes) {
  let a = 1;
  let b = 0;
  for (let i = 0; i < bytes.length; i++) {
    a = (a + bytes[i]) % 65521;
    b = (b + a) % 65521;
  }
  return ((b << 16) | a) >>> 0;
}

function u16(bytes, offset) {
  return bytes[offset] | (bytes[offset + 1] << 8);
}

function u32(bytes, offset) {
  return (bytes[offset] | (bytes[offset + 1] << 8) |
    (bytes[offset + 2] << 16) | (bytes[offset + 3] << 24)) >>> 0;
}

function putU16(bytes, offset, value) {
  bytes[offset] = value & 0xff;
  bytes[offset + 1] = (value >>> 8) & 0xff;
}

function putU32(bytes, offset, value) {
  bytes[offset] = value & 0xff;
  bytes[offset + 1] = (value >>> 8) & 0xff;
  bytes[offset + 2] = (value >>> 16) & 0xff;
  bytes[offset + 3] = (value >>> 24) & 0xff;
}

function readU32BE(bytes, offset) {
  return ((bytes[offset] << 24) | (bytes[offset + 1] << 16) |
    (bytes[offset + 2] << 8) | bytes[offset + 3]) >>> 0;
}

function putU32BE(bytes, offset, value) {
  bytes[offset] = (value >>> 24) & 0xff;
  bytes[offset + 1] = (value >>> 16) & 0xff;
  bytes[offset + 2] = (value >>> 8) & 0xff;
  bytes[offset + 3] = value & 0xff;
}

function concat(parts) {
  let length = 0;
  for (const part of parts) length += part.length;
  const out = new Uint8Array(length);
  let offset = 0;
  for (const part of parts) {
    out.set(part, offset);
    offset += part.length;
  }
  return out;
}

function paeth(a, b, c) {
  const p = a + b - c;
  const pa = Math.abs(p - a);
  const pb = Math.abs(p - b);
  const pc = Math.abs(p - c);
  if (pa <= pb && pa <= pc) return a;
  if (pb <= pc) return b;
  return c;
}

// --------------------------------------------------------------------------
// zlib through CompressionStream('deflate-raw')
// --------------------------------------------------------------------------

function supported() {
  return typeof CompressionStream !== 'undefined' &&
    typeof DecompressionStream !== 'undefined';
}

async function pipeThrough(bytes, transform) {
  const stream = new Blob([bytes]).stream().pipeThrough(transform);
  return new Uint8Array(await new Response(stream).arrayBuffer());
}

export async function deflateRaw(bytes) {
  if (!supported()) {
    throw new Error('เบราว์เซอร์นี้ไม่รองรับ CompressionStream');
  }
  return pipeThrough(bytes, new CompressionStream('deflate-raw'));
}

export async function inflateRaw(bytes) {
  if (!supported()) {
    throw new Error('เบราว์เซอร์นี้ไม่รองรับ DecompressionStream');
  }
  return pipeThrough(bytes, new DecompressionStream('deflate-raw'));
}

// JER2 compression id 1 is a zlib stream (RFC 1950). We make it from
// deflate-raw bytes plus the 2-byte header and the Adler-32 trailer, so
// jer.py can decode it with zlib.decompress().
export async function deflateZlib(bytes) {
  const raw = await deflateRaw(bytes);
  const out = new Uint8Array(raw.length + 6);
  out[0] = 0x78;
  out[1] = 0x9c;
  out.set(raw, 2);
  const checksum = adler32(bytes);
  putU32BE(out, raw.length + 2, checksum);
  return out;
}

export async function inflateZlib(bytes) {
  if (bytes.length < 6) throw new Error('ข้อมูล zlib สั้นเกินไป');
  const cmf = bytes[0];
  const flg = bytes[1];
  if ((cmf & 0x0f) !== 8) throw new Error('ไม่ใช่ข้อมูล zlib (CM ไม่ใช่ 8)');
  if (((cmf << 8) + flg) % 31 !== 0) throw new Error('zlib header เสียหาย');
  if (flg & 0x20) throw new Error('ไม่รองรับ zlib ที่ใช้ dictionary');
  const raw = bytes.subarray(2, bytes.length - 4);
  const out = await inflateRaw(raw);
  const stored = readU32BE(bytes, bytes.length - 4);
  if (adler32(out) !== stored) throw new Error('zlib checksum ไม่ตรง');
  return out;
}

// --------------------------------------------------------------------------
// Row filters (PNG and JER2 share them)
// --------------------------------------------------------------------------

function filterLineInto(line, prev, bpp, filter, out) {
  const n = line.length;
  for (let i = 0; i < n; i++) {
    const left = i >= bpp ? line[i - bpp] : 0;
    const up = prev[i];
    const upleft = i >= bpp ? prev[i - bpp] : 0;
    let value;
    switch (filter) {
      case 0: value = line[i]; break;
      case 1: value = line[i] - left; break;
      case 2: value = line[i] - up; break;
      case 3: value = line[i] - ((left + up) >> 1); break;
      case 4: value = line[i] - paeth(left, up, upleft); break;
      default: throw new Error('filter type ไม่ถูกต้อง: ' + filter);
    }
    out[i] = value & 0xff;
  }
}

function signedSum(bytes) {
  let total = 0;
  for (let i = 0; i < bytes.length; i++) {
    total += bytes[i] < 128 ? bytes[i] : 256 - bytes[i];
  }
  return total;
}

function filterRows(data, height, stride, bpp, mode) {
  if (data.length !== stride * height) {
    throw new Error('ขนาดข้อมูลพิกเซลไม่ตรงกับภาพ');
  }
  if (mode === 0) return data.slice();
  const rowFilter = mode === 5;
  const bytesPerRow = stride + (rowFilter ? 1 : 0);
  const out = new Uint8Array(height * bytesPerRow);
  const prev = new Uint8Array(stride);
  const scratch = rowFilter
    ? Array.from({ length: 5 }, () => new Uint8Array(stride))
    : null;
  let offset = 0;
  for (let y = 0; y < height; y++) {
    const line = data.subarray(y * stride, (y + 1) * stride);
    if (rowFilter) {
      let bestFilter = 0;
      let bestScore = Infinity;
      for (let ft = 0; ft < 5; ft++) {
        filterLineInto(line, prev, bpp, ft, scratch[ft]);
        const score = signedSum(scratch[ft]);
        if (score < bestScore) {
          bestScore = score;
          bestFilter = ft;
        }
      }
      out[offset++] = bestFilter;
      out.set(scratch[bestFilter], offset);
      offset += stride;
    } else {
      filterLineInto(line, prev, bpp, mode, out.subarray(offset, offset + stride));
      offset += stride;
    }
    prev.set(line);
  }
  return out;
}

function unfilterRows(stream, height, stride, bpp, mode) {
  if (mode === 0) {
    if (stream.length < stride * height) {
      throw new Error('ข้อมูลพิกเซลสั้นเกินไป');
    }
    return stream.slice(0, stride * height);
  }
  if (mode < 1 || mode > 5) throw new Error('filter mode ไม่ถูกต้อง: ' + mode);
  const rowFilter = mode === 5;
  const out = new Uint8Array(stride * height);
  const prev = new Uint8Array(stride);
  let pos = 0;
  for (let y = 0; y < height; y++) {
    let ft = mode;
    if (rowFilter) {
      if (pos >= stream.length) throw new Error('ข้อมูลพิกเซลขาดหายที่แถว ' + y);
      ft = stream[pos++];
    }
    if (ft < 0 || ft > 4) throw new Error('filter type ไม่ถูกต้อง: ' + ft);
    if (pos + stride > stream.length) throw new Error('ข้อมูลพิกเซลขาดหายที่แถว ' + y);
    const rowOut = out.subarray(y * stride, (y + 1) * stride);
    for (let i = 0; i < stride; i++) {
      const left = i >= bpp ? rowOut[i - bpp] : 0;
      const up = prev[i];
      const upleft = i >= bpp ? prev[i - bpp] : 0;
      let predictor;
      switch (ft) {
        case 0: predictor = 0; break;
        case 1: predictor = left; break;
        case 2: predictor = up; break;
        case 3: predictor = (left + up) >> 1; break;
        default: predictor = paeth(left, up, upleft);
      }
      rowOut[i] = (stream[pos + i] + predictor) & 0xff;
    }
    pos += stride;
    prev.set(rowOut);
  }
  if (pos !== stream.length) throw new Error('ข้อมูลพิกเซลเกินกว่าที่ประกาศไว้');
  return out;
}

// --------------------------------------------------------------------------
// PNG reader
// --------------------------------------------------------------------------

function pngChunks(bytes) {
  if (bytes.length < 8) throw new Error('ไฟล์สั้นเกินไป ไม่ใช่ PNG');
  for (let i = 0; i < 8; i++) {
    if (bytes[i] !== PNG_SIGNATURE[i]) throw new Error('ไฟล์นี้ไม่ใช่ PNG');
  }
  const chunks = [];
  let pos = 8;
  while (pos + 12 <= bytes.length) {
    const length = readU32BE(bytes, pos);
    const type = String.fromCharCode(
      bytes[pos + 4], bytes[pos + 5], bytes[pos + 6], bytes[pos + 7]);
    const start = pos + 8;
    const end = start + length;
    if (end + 4 > bytes.length) throw new Error('chunk ' + type + ' ขาดหาย');
    const stored = readU32BE(bytes, end);
    if (crc32(bytes, pos + 4, end) !== stored) {
      throw new Error('CRC ของ chunk ' + type + ' ไม่ตรง');
    }
    chunks.push({ type, data: bytes.subarray(start, end) });
    pos = end + 4;
    if (type === 'IEND') break;
  }
  return chunks;
}

function unpackBits(row, count, depth) {
  const out = new Uint8Array(count);
  if (depth === 8) {
    out.set(row.subarray(0, count));
    return out;
  }
  const perByte = 8 / depth;
  const mask = (1 << depth) - 1;
  for (let i = 0; i < count; i++) {
    const shift = 8 - depth * ((i % perByte) + 1);
    out[i] = (row[Math.floor(i / perByte)] >> shift) & mask;
  }
  return out;
}

export async function decodePNG(bytes) {
  let ihdr = null;
  let plte = null;
  let trns = null;
  const idat = [];
  for (const { type, data } of pngChunks(bytes)) {
    if (type === 'IHDR') {
      if (data.length !== 13) throw new Error('IHDR เสียหาย');
      ihdr = {
        width: readU32BE(data, 0),
        height: readU32BE(data, 4),
        depth: data[8],
        colorType: data[9],
        compression: data[10],
        filter: data[11],
        interlace: data[12],
      };
    } else if (type === 'PLTE') {
      plte = data;
    } else if (type === 'tRNS') {
      trns = data;
    } else if (type === 'IDAT') {
      idat.push(data);
    }
  }
  if (!ihdr) throw new Error('PNG ไม่มี IHDR');
  if (!idat.length) throw new Error('PNG ไม่มี IDAT');
  if (ihdr.interlace !== 0) throw new Error('ไม่รองรับ PNG แบบ interlaced');
  if (ihdr.depth === 16) throw new Error('ไม่รองรับ PNG 16 บิต (รองรับ 8 บิต)');
  if (ihdr.compression !== 0 || ihdr.filter !== 0) {
    throw new Error('PNG ใช้วิธีบีบอัด/ฟิลเตอร์ที่ไม่รู้จัก');
  }

  const channelsByType = { 0: 1, 2: 3, 3: 1, 4: 2, 6: 4 };
  const channels = channelsByType[ihdr.colorType];
  if (!channels) throw new Error('PNG colour type ไม่ถูกต้อง');
  if ([2, 4, 6].includes(ihdr.colorType) && ihdr.depth !== 8) {
    throw new Error('bit depth นี้ไม่รองรับ');
  }
  if (ihdr.colorType === 3 && !plte) throw new Error('PNG palette ไม่มี PLTE');

  const inflated = await inflateZlib(concat(idat));
  const stride = Math.ceil((ihdr.width * channels * ihdr.depth) / 8);
  const bpp = Math.max(1, Math.floor((channels * ihdr.depth) / 8));
  const rows = unfilterRows(inflated, ihdr.height, stride, bpp, 5);

  const width = ihdr.width;
  const height = ihdr.height;
  const maxValue = (1 << ihdr.depth) - 1;
  const scale = maxValue ? 255 / maxValue : 0;

  if (ihdr.colorType === 0) {
    const data = new Uint8Array(width * height * 3);
    for (let y = 0; y < height; y++) {
      const row = rows.subarray(y * stride, (y + 1) * stride);
      const values = unpackBits(row, width, ihdr.depth);
      for (let x = 0; x < width; x++) {
        const v = ihdr.depth === 8 ? values[x] : Math.round(values[x] * scale);
        const i = (y * width + x) * 3;
        data[i] = v;
        data[i + 1] = v;
        data[i + 2] = v;
      }
    }
    return { width, height, mode: 'RGB', data };
  }

  if (ihdr.colorType === 2) {
    const data = new Uint8Array(rows.length ? width * height * 3 : 0);
    for (let y = 0; y < height; y++) {
      const src = y * stride;
      const dst = y * width * 3;
      data.set(rows.subarray(src, src + width * 3), dst);
    }
    return { width, height, mode: 'RGB', data };
  }

  if (ihdr.colorType === 4) {
    const data = new Uint8Array(width * height * 4);
    for (let y = 0; y < height; y++) {
      const row = rows.subarray(y * stride, (y + 1) * stride);
      for (let x = 0; x < width; x++) {
        const v = row[x * 2];
        const a = row[x * 2 + 1];
        const i = (y * width + x) * 4;
        data[i] = v;
        data[i + 1] = v;
        data[i + 2] = v;
        data[i + 3] = a;
      }
    }
    return { width, height, mode: 'RGBA', data };
  }

  if (ihdr.colorType === 6) {
    const data = new Uint8Array(rows.length ? width * height * 4 : 0);
    for (let y = 0; y < height; y++) {
      const src = y * stride;
      const dst = y * width * 4;
      data.set(rows.subarray(src, src + width * 4), dst);
    }
    return { width, height, mode: 'RGBA', data };
  }

  // Palette image.
  const count = Math.floor(plte.length / 3);
  const alphas = trns || new Uint8Array(0);
  const hasAlpha = alphas.length > 0;
  const data = new Uint8Array(width * height * (hasAlpha ? 4 : 3));
  for (let y = 0; y < height; y++) {
    const row = rows.subarray(y * stride, (y + 1) * stride);
    const values = unpackBits(row, width, ihdr.depth);
    for (let x = 0; x < width; x++) {
      const index = values[x];
      if (index >= count) throw new Error('palette index เกินขอบเขต');
      const o = (y * width + x) * (hasAlpha ? 4 : 3);
      data[o] = plte[index * 3];
      data[o + 1] = plte[index * 3 + 1];
      data[o + 2] = plte[index * 3 + 2];
      if (hasAlpha) data[o + 3] = index < alphas.length ? alphas[index] : 255;
    }
  }
  return { width, height, mode: hasAlpha ? 'RGBA' : 'RGB', data };
}

// --------------------------------------------------------------------------
// PNG writer
// --------------------------------------------------------------------------

function pngChunk(type, data) {
  const typeBytes = new Uint8Array([...type].map((c) => c.charCodeAt(0)));
  const out = new Uint8Array(8 + data.length + 4);
  putU32BE(out, 0, data.length);
  out.set(typeBytes, 4);
  out.set(data, 8);
  putU32BE(out, 8 + data.length, crc32(out, 4, 8 + data.length));
  return out;
}

export async function encodePNG(img) {
  const channels = img.mode === 'RGBA' ? 4 : 3;
  const colorType = channels === 4 ? 6 : 2;
  const raw = filterRows(
    img.data, img.height, img.width * channels, channels, 5);
  const compressed = await deflateZlib(raw);
  const ihdr = new Uint8Array(13);
  putU32BE(ihdr, 0, img.width);
  putU32BE(ihdr, 4, img.height);
  ihdr[8] = 8;
  ihdr[9] = colorType;
  return concat([
    PNG_SIGNATURE,
    pngChunk('IHDR', ihdr),
    pngChunk('IDAT', compressed),
    pngChunk('IEND', new Uint8Array(0)),
  ]);
}

// --------------------------------------------------------------------------
// JER2 header
// --------------------------------------------------------------------------

function buildHeader2(meta, width, height, payload, sourceSize) {
  const header = new Uint8Array(HEADER_SIZE);
  header.set(JER2_MAGIC, 0);
  header[4] = 2;
  header[5] = meta.colorMode;
  header[6] = meta.compression;
  header[7] = meta.flags;
  header[8] = meta.filterMode;
  header[9] = meta.codecParam || 0;
  putU16(header, 10, meta.paletteCount || 0);
  putU32(header, 12, width);
  putU32(header, 16, height);
  putU32(header, 20, payload.length);
  putU32(header, 24, crc32(payload));
  header[32] = meta.pipeline;
  putU32(header, 34, sourceSize >>> 0);
  // Header CRC covers all 40 bytes with bytes 28..31 zeroed. They are still
  // zero at this point.
  putU32(header, 28, crc32(header));
  return concat([header, payload]);
}

export function parseJER2Header(blob) {
  if (blob.length < HEADER_SIZE) {
    throw new Error('ไฟล์สั้นเกินไปสำหรับ .jer');
  }
  for (let i = 0; i < 4; i++) {
    if (blob[i] !== JER2_MAGIC[i]) {
      throw new Error('ไม่ใช่ไฟล์ JER2 (magic ไม่ตรง)');
    }
  }
  if (blob[4] !== 2) throw new Error('เวอร์ชัน .jer ไม่รองรับ: ' + blob[4]);
  const copy = blob.slice(0, HEADER_SIZE);
  const storedHeaderCrc = u32(copy, 28);
  copy[28] = copy[29] = copy[30] = copy[31] = 0;
  if (crc32(copy) !== storedHeaderCrc) throw new Error('header checksum ไม่ตรง');

  const header = {
    colorMode: blob[5],
    compression: blob[6],
    flags: blob[7],
    filterMode: blob[8],
    codecParam: blob[9],
    paletteCount: u16(blob, 10),
    width: u32(blob, 12),
    height: u32(blob, 16),
    payloadLength: u32(blob, 20),
    payloadCrc: u32(blob, 24),
    pipeline: blob[32],
    sourceSize: u32(blob, 34),
  };

  if (header.colorMode > COLOR_MODES.PALETTE) {
    throw new Error('colour mode ไม่รู้จัก: ' + header.colorMode);
  }
  if (header.compression > 3) throw new Error('compression ไม่รู้จัก');
  if (header.filterMode > 5) throw new Error('filter mode ไม่รู้จัก');
  if (!(header.pipeline in PIPELINE_NAMES)) {
    throw new Error('pipeline ไม่รู้จัก: ' + header.pipeline);
  }
  if (!header.width || !header.height) throw new Error('ขนาดภาพไม่ถูกต้อง');
  if (header.flags & ~(FLAG_PALETTE_ALPHA | FLAG_RCT)) {
    throw new Error('flags ของ JER2 ไม่ถูกต้อง');
  }
  if (header.pipeline === 2) {
    if (header.colorMode !== COLOR_MODES.PALETTE) {
      throw new Error('pipeline palette ต้องใช้ colour mode 4');
    }
    if (header.paletteCount < 1 || header.paletteCount > 256) {
      throw new Error('จำนวนสีใน palette ไม่ถูกต้อง');
    }
  } else if (header.pipeline === 3) {
    if (header.colorMode !== COLOR_MODES.RGB &&
        header.colorMode !== COLOR_MODES.RGBA) {
      throw new Error('pipeline token ต้องเป็น RGB หรือ RGBA');
    }
    if (header.paletteCount < 1 || header.paletteCount > 255) {
      throw new Error('ขนาด dictionary ของ token ไม่ถูกต้อง');
    }
  } else if (header.paletteCount !== 0) {
    throw new Error('pipeline นี้ไม่ควรมี palette');
  }
  if (header.pipeline === 0 && (header.flags & FLAG_RCT)) {
    throw new Error('pipeline interleaved ไม่ใช้ RCT');
  }
  if (blob.length !== HEADER_SIZE + header.payloadLength) {
    throw new Error(
      'ขนาดไฟล์ไม่ตรงกับ header (ควรเป็น ' +
      (HEADER_SIZE + header.payloadLength) + ' ไบต์)');
  }
  const payload = blob.subarray(HEADER_SIZE);
  if (crc32(payload) !== header.payloadCrc) {
    throw new Error('payload checksum ไม่ตรง');
  }
  return header;
}

// --------------------------------------------------------------------------
// JER2 encoder
// --------------------------------------------------------------------------

function splitPlanes(img, rct) {
  const channels = img.mode === 'RGBA' ? 4 : 3;
  const pixels = img.width * img.height;
  const planes = [];
  const red = new Uint8Array(pixels);
  const green = new Uint8Array(pixels);
  const blue = new Uint8Array(pixels);
  for (let i = 0; i < pixels; i++) {
    red[i] = img.data[i * channels];
    green[i] = img.data[i * channels + 1];
    blue[i] = img.data[i * channels + 2];
  }
  if (rct) {
    const rp = new Uint8Array(pixels);
    const bp = new Uint8Array(pixels);
    for (let i = 0; i < pixels; i++) {
      rp[i] = (red[i] - green[i]) & 0xff;
      bp[i] = (blue[i] - green[i]) & 0xff;
    }
    planes.push(rp, green, bp);
  } else {
    planes.push(red, green, blue);
  }
  if (channels === 4) {
    const alpha = new Uint8Array(pixels);
    for (let i = 0; i < pixels; i++) alpha[i] = img.data[i * 4 + 3];
    planes.push(alpha);
  }
  return planes;
}

function combinePlanes(planes, width, height, rct, withAlpha) {
  const pixels = width * height;
  const channels = withAlpha ? 4 : 3;
  const data = new Uint8Array(pixels * channels);
  let red = planes[0];
  const green = planes[1];
  let blue = planes[2];
  if (rct) {
    const r = new Uint8Array(pixels);
    const b = new Uint8Array(pixels);
    for (let i = 0; i < pixels; i++) {
      r[i] = (red[i] + green[i]) & 0xff;
      b[i] = (blue[i] + green[i]) & 0xff;
    }
    red = r;
    blue = b;
  }
  for (let i = 0; i < pixels; i++) {
    data[i * channels] = red[i];
    data[i * channels + 1] = green[i];
    data[i * channels + 2] = blue[i];
    if (withAlpha) data[i * channels + 3] = planes[3][i];
  }
  return { width, height, mode: withAlpha ? 'RGBA' : 'RGB', data };
}

function colourKey(data, offset, channels) {
  if (channels === 4) {
    return (((data[offset] << 24) | (data[offset + 1] << 16) |
      (data[offset + 2] << 8) | data[offset + 3]) >>> 0);
  }
  return (data[offset] << 16) | (data[offset + 1] << 8) | data[offset + 2];
}

function keyBytes(key, channels) {
  if (channels === 4) {
    return new Uint8Array([
      (key >>> 24) & 0xff, (key >>> 16) & 0xff,
      (key >>> 8) & 0xff, key & 0xff,
    ]);
  }
  return new Uint8Array([
    (key >>> 16) & 0xff, (key >>> 8) & 0xff, key & 0xff,
  ]);
}

function brightness(key, channels) {
  const r = channels === 4 ? (key >>> 24) & 0xff : (key >>> 16) & 0xff;
  const g = channels === 4 ? (key >>> 16) & 0xff : (key >>> 8) & 0xff;
  const b = channels === 4 ? (key >>> 8) & 0xff : key & 0xff;
  return r * 299 + g * 587 + b * 114;
}

function buildPalette(img) {
  const channels = img.mode === 'RGBA' ? 4 : 3;
  const counts = new Map();
  for (let i = 0; i < img.data.length; i += channels) {
    const key = colourKey(img.data, i, channels);
    counts.set(key, (counts.get(key) || 0) + 1);
  }
  if (counts.size > 256) return null;

  const byLuma = [...counts.keys()].sort(
    (a, b) => brightness(a, channels) - brightness(b, channels) || a - b);
  const byUse = [...counts.keys()].sort(
    (a, b) => (counts.get(b) - counts.get(a)) || a - b);

  const orders = [byLuma];
  if (byUse.some((key, i) => key !== byLuma[i])) orders.push(byUse);

  return orders.map((order) => {
    const mapping = new Map(order.map((key, i) => [key, i]));
    const indices = new Uint8Array(img.width * img.height);
    for (let p = 0, i = 0; i < img.data.length; i += channels, p++) {
      indices[p] = mapping.get(colourKey(img.data, i, channels));
    }
    const prefix = new Uint8Array(order.length * channels);
    order.forEach((key, i) => prefix.set(keyBytes(key, channels), i * channels));
    return { indices, prefix, count: order.length };
  });
}

export async function encodeJER2(img, sourceSize = 0, onStep = null) {
  if (img.mode !== 'RGB' && img.mode !== 'RGBA') {
    throw new Error('encodeJER2 รับเฉพาะ RGB/RGBA');
  }
  const channels = img.mode === 'RGBA' ? 4 : 3;
  const colorMode = channels === 4 ? COLOR_MODES.RGBA : COLOR_MODES.RGB;
  const palette = buildPalette(img);
  const paletteOrders = palette ? palette.length : 0;
  const totalSteps = 5 + 10 + paletteOrders * 5;
  let step = 0;
  let best = null;

  const consider = async (meta, stream, prefix) => {
    const compressed = await deflateZlib(stream);
    let blob = compressed;
    let compression = 1;
    if (stream.length < compressed.length) {
      blob = stream;
      compression = 0;
    }
    const payload = prefix ? concat([prefix, blob]) : blob;
    if (!best || payload.length < best.payload.length) {
      best = {
        payload,
        meta: { ...meta, compression, codecParam: 0 },
      };
    }
    step++;
    if (onStep) onStep(step, totalSteps);
  };

  // Pipeline 0: interleaved.
  for (const fmode of [0, 1, 2, 4, 5]) {
    const stream = filterRows(
      img.data, img.height, img.width * channels, channels, fmode);
    await consider(
      { pipeline: 0, colorMode, flags: 0, filterMode: fmode, paletteCount: 0 },
      stream, null);
  }

  // Pipeline 1: planar, with and without RCT.
  for (const rct of [false, true]) {
    const planes = splitPlanes(img, rct);
    for (const fmode of [0, 1, 2, 4, 5]) {
      const parts = planes.map((plane) => filterRows(
        plane, img.height, img.width, 1, fmode));
      await consider(
        {
          pipeline: 1,
          colorMode,
          flags: rct ? FLAG_RCT : 0,
          filterMode: fmode,
          paletteCount: 0,
        },
        concat(parts), null);
    }
  }

  // Pipeline 2: exact palette, if there are at most 256 colours.
  if (palette) {
    for (const order of palette) {
      for (const fmode of [0, 1, 2, 4, 5]) {
        const stream = filterRows(
          order.indices, img.height, img.width, 1, fmode);
        await consider(
          {
            pipeline: 2,
            colorMode: COLOR_MODES.PALETTE,
            flags: channels === 4 ? FLAG_PALETTE_ALPHA : 0,
            filterMode: fmode,
            paletteCount: order.count,
          },
          stream, order.prefix);
      }
    }
  }

  return buildHeader2(best.meta, img.width, img.height, best.payload, sourceSize);
}

// --------------------------------------------------------------------------
// JER2 decoder
// --------------------------------------------------------------------------

function expandPixels(cmode, data, pixels) {
  if (cmode === COLOR_MODES.RGB) {
    return { width: 0, height: 0, mode: 'RGB', data };
  }
  if (cmode === COLOR_MODES.RGBA) {
    return { width: 0, height: 0, mode: 'RGBA', data };
  }
  if (cmode === COLOR_MODES.GRAY) {
    const out = new Uint8Array(pixels * 3);
    for (let i = 0; i < pixels; i++) {
      out[i * 3] = out[i * 3 + 1] = out[i * 3 + 2] = data[i];
    }
    return { width: 0, height: 0, mode: 'RGB', data: out };
  }
  const out = new Uint8Array(pixels * 4);
  for (let i = 0; i < pixels; i++) {
    out[i * 4] = out[i * 4 + 1] = out[i * 4 + 2] = data[i * 2];
    out[i * 4 + 3] = data[i * 2 + 1];
  }
  return { width: 0, height: 0, mode: 'RGBA', data: out };
}

export async function decodeJER2(blob) {
  const header = parseJER2Header(blob);
  const payload = blob.subarray(HEADER_SIZE);
  const width = header.width;
  const height = header.height;
  const pixels = width * height;

  if (header.compression === 2) {
    throw new Error(
      'ไฟล์นี้ใช้ LZMA (จาก jer.py) เว็บเบราว์เซอร์ถอดไม่ได้ ' +
      'ใช้ python jer.py decode ได้');
  }
  if (header.compression === 3) {
    throw new Error('ไฟล์นี้ใช้ brotli เว็บเบราว์เซอร์ถอดไม่ได้');
  }

  let compressedPart = payload;
  let palette = null;
  let entrySize = 0;

  if (header.pipeline === 2 || header.pipeline === 3) {
    entrySize = (header.flags & FLAG_PALETTE_ALPHA) ? 4 : 3;
    let prefixStart = 0;
    if (header.pipeline === 3) {
      if (payload.length < 2) throw new Error('token dictionary ขาดหาย');
      const stored = u16(payload, 0);
      if (stored !== header.paletteCount) {
        throw new Error('จำนวน token dictionary ไม่ตรงกับ header');
      }
      prefixStart = 2;
    }
    const prefixLength = header.paletteCount * entrySize;
    if (payload.length < prefixStart + prefixLength) {
      throw new Error('palette/token dictionary ขาดหาย');
    }
    palette = new Uint8Array(prefixLength);
    palette.set(payload.subarray(prefixStart, prefixStart + prefixLength));
    compressedPart = payload.subarray(prefixStart + prefixLength);
  }

  const decompressed = header.compression === 0
    ? compressedPart
    : await inflateZlib(compressedPart);

  if (header.pipeline === 2) {
    const indices = unfilterRows(
      decompressed, height, width, 1, header.filterMode);
    const channels = entrySize === 4 ? 4 : 3;
    const data = new Uint8Array(pixels * channels);
    for (let i = 0; i < pixels; i++) {
      const index = indices[i];
      if (index >= header.paletteCount) {
        throw new Error('palette index เกินขอบเขต');
      }
      for (let c = 0; c < channels; c++) {
        data[i * channels + c] = palette[index * entrySize + c];
      }
    }
    return { width, height, mode: channels === 4 ? 'RGBA' : 'RGB', data };
  }

  if (header.pipeline === 3) {
    const channels = entrySize === 4 ? 4 : 3;
    const data = new Uint8Array(pixels * channels);
    let pos = 0;
    for (let p = 0; p < pixels; p++) {
      if (pos >= decompressed.length) {
        throw new Error('token stream สั้นกว่าจำนวนพิกเซล');
      }
      const token = decompressed[pos++];
      if (token < header.paletteCount) {
        for (let c = 0; c < channels; c++) {
          data[p * channels + c] = palette[token * entrySize + c];
        }
      } else if (token === header.paletteCount) {
        if (pos + channels > decompressed.length) {
          throw new Error('literal pixel ของ token ขาดหาย');
        }
        for (let c = 0; c < channels; c++) {
          data[p * channels + c] = decompressed[pos + c];
        }
        pos += channels;
      } else {
        throw new Error('token เกินขอบเขต: ' + token);
      }
    }
    if (pos !== decompressed.length) {
      throw new Error('มีข้อมูลเกินหลัง token สุดท้าย');
    }
    const mode = header.colorMode === COLOR_MODES.RGBA ? 'RGBA' : 'RGB';
    return { width, height, mode, data };
  }

  if (header.pipeline === 0) {
    const channels = header.colorMode === COLOR_MODES.RGB ? 3
      : header.colorMode === COLOR_MODES.RGBA ? 4
        : header.colorMode === COLOR_MODES.GRAY ? 1 : 2;
    const raw = unfilterRows(
      decompressed, height, width * channels, channels, header.filterMode);
    const expanded = expandPixels(header.colorMode, raw, pixels);
    expanded.width = width;
    expanded.height = height;
    return expanded;
  }

  // Pipeline 1: planar.
  const channels = header.colorMode === COLOR_MODES.RGB ? 3
    : header.colorMode === COLOR_MODES.RGBA ? 4
      : header.colorMode === COLOR_MODES.GRAY ? 1 : 2;
  const planeLength = header.filterMode === 5
    ? height * (width + 1)
    : height * width;
  if (decompressed.length !== planeLength * channels) {
    throw new Error('ขนาดข้อมูล planar ไม่ตรงกับ header');
  }
  const planes = [];
  for (let i = 0; i < channels; i++) {
    planes.push(unfilterRows(
      decompressed.subarray(i * planeLength, (i + 1) * planeLength),
      height, width, 1, header.filterMode));
  }
  if (channels === 1) {
    return {
      width, height, mode: 'RGB',
      data: (() => {
        const out = new Uint8Array(pixels * 3);
        for (let i = 0; i < pixels; i++) {
          out[i * 3] = out[i * 3 + 1] = out[i * 3 + 2] = planes[0][i];
        }
        return out;
      })(),
    };
  }
  if (channels === 2) {
    const out = new Uint8Array(pixels * 4);
    for (let i = 0; i < pixels; i++) {
      out[i * 4] = out[i * 4 + 1] = out[i * 4 + 2] = planes[0][i];
      out[i * 4 + 3] = planes[1][i];
    }
    return { width, height, mode: 'RGBA', data: out };
  }
  const image = combinePlanes(
    planes, width, height,
    Boolean(header.flags & FLAG_RCT),
    channels === 4);
  return image;
}

// --------------------------------------------------------------------------
// Pixel helpers for the UI and tests
// --------------------------------------------------------------------------

export function toRGBA(img) {
  if (img.mode === 'RGBA') return img.data;
  const out = new Uint8Array(img.width * img.height * 4);
  for (let i = 0, o = 0; i < img.data.length; i += 3, o += 4) {
    out[o] = img.data[i];
    out[o + 1] = img.data[i + 1];
    out[o + 2] = img.data[i + 2];
    out[o + 3] = 255;
  }
  return out;
}

export function imagesEqual(a, b) {
  const left = toRGBA(a);
  const right = toRGBA(b);
  if (left.length !== right.length) return false;
  for (let i = 0; i < left.length; i++) {
    if (left[i] !== right[i]) return false;
  }
  return true;
}

export function pipelineLabel(header) {
  const name = PIPELINE_NAMES[header.pipeline] || 'unknown';
  if (header.pipeline === 2) return 'palette (' + header.paletteCount + ' สี)';
  if (header.pipeline === 1) {
    return header.flags & FLAG_RCT ? 'planar + RCT' : 'planar';
  }
  return name;
}
