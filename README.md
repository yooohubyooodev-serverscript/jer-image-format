# .jer v2 — รูปแบบภาพ lossless ที่เล็กที่สุด

JER2 เป็นรูปแบบใหม่ **lossless เท่านั้น**: ถอดรหัสแล้วได้พิกเซลเหมือนเดิมทุกไบต์
ไม่มีโหมดลดคุณภาพในสเปกใหม่ เป้าหมายเดียวคือไฟล์เล็กที่สุด

แนวคิดตามที่เจ้าของโปรเจกต์เสนอ: แปลงภาพเป็น **สตรีมสัญลักษณ์** ก่อน
(แยกช่องสีเป็นระนาบ, แทนพิกเซลด้วย index/โทเคนสี, ทำนายค่าพิกเซล)
แล้วค่อยบีบอัดสตรีมนั้นด้วย LZMA/zlib/brotli ตัวที่เล็กที่สุด
Zip/deflate ธรรมดาบีบอัดไบต์พิกเซลดิบโดยไม่มีการแปลงเหล่านี้ JER2 จึงได้เปรียบ

มี 4 pipeline (lossless ทั้งหมด) และ encoder จะสร้างทุกแบบแล้วเลือกอันที่เล็กสุด:

| Pipeline | ทำอะไร |
|---|---|
| interleaved predictors | ฟิลเตอร์แถวแบบ PNG (Sub/Up/Average/Paeth/adaptive) บนไบต์พิกเซล |
| planar channels | แยก R, G, B, A เป็นระนาบของตัวเอง, เลือกใช้ RCT (`R-G`, `B-G`) ได้, ฟิลเตอร์แต่ละระนาบ |
| exact palette | ถ้าภาพมีสีจริงไม่เกิน 256 สี เก็บ palette + index 1 ไบต์/พิกเซล (ไม่ลดสี) |
| pixel tokens | สีที่พบบ่อยแปลงเป็นสัญลักษณ์ 1 ไบต์ สีอื่นใช้ escape + ค่าสีจริง |

รายละเอียดทุกไบต์อยู่ใน [SPEC.md](SPEC.md)

## วิธีใช้

```bash
# ค่าเริ่มต้น: เขียน JER2 (lossless, เล็กสุด)
python jer.py encode in.png out.jer

# ถอดรหัส (รองรับทั้ง JER1 และ JER2 อัตโนมัติ)
python jer.py decode out.jer out.png

# ดูขนาด/โหมด/pipeline/อัตราส่วน
python jer.py info out.jer

# เขียนไฟล์ v1 เดิม (เก็บไว้เพื่อความเข้ากันได้)
python jer.py encode in.png old_v1.jer --v1

# v1 โหมด lossy เดิม (ไม่ใช่ JER2; ยังมีไว้ตามเทสต์เก่า)
python jer.py encode in.png old_lossy.jer --lossy --quality 85 --dither
```

ตัวอย่าง `info` จริง:

```
file:         samples/photo_v2.jer
format:       JER2 (pipeline: interleaved predictors)
size:         85746 bytes
original PNG: 99906 bytes (saved 14.2%)
dimensions:   320x240
mode:         rgb, lossless
compression:  lzma (param 1)
predictor:    average
payload:      85706 bytes
version:      2
```

## ผลทดสอบจริง

รันด้วย `python benchmark.py` (ภาพทุกภาพสร้างในโค้ด; PNG คือไฟล์ที่ตัวเขียน PNG
ของโปรเจกต์สร้างด้วย adaptive filter + zlib 9; `.zip` คือไฟล์ ZIP จริงที่บรรจุ
ไบต์พิกเซลดิบ `pixels.raw` ด้วย deflate ระดับ 9)

| ภาพ | ขนาด | PNG | .zip (pixels) | .jer v1 | .jer v2 | เล็กลง vs PNG | เล็กลง vs .zip | pipeline |
|---|---|---|---|---|---|---|---|---|
| gradient (ไล่สี) | 320x240 | 2,475 | 207,950 | 972 | **537** | 78.3% | 99.7% | planar |
| photo (noise หลายชั้น) | 320x240 | 99,906 | 192,933 | 85,746 | **85,746** | 14.2% | 55.6% | interleaved |
| shapes (เรขาคณิต) | 400x300 | 1,555 | 1,765 | 785 | **662** | 57.4% | 62.5% | exact palette |
| noise (สุ่มล้วน) | 200x200 | 120,283 | 120,158 | 120,040 | **120,040** | 0.2% | 0.1% | interleaved |
| alpha (RGBA ไล่ระดับ) | 200x150 | 5,037 | 81,077 | 3,795 | **2,007** | 60.2% | 97.5% | planar |
| **รวม** | | **229,256** | **603,883** | **211,338** | **208,992** | **8.8%** | **65.4%** | |

รันซ้ำได้ด้วย `python benchmark.py` ผลดิบอยู่ใน `benchmark_results.json`
และไฟล์ตัวอย่าง (`*_v2.jer`, `*_v2_decoded.png`) อยู่ใน `samples/`

**ภาพแบบไหนชนะ/แพ้**

* ชนะชัด: ภาพไล่สีเนียน (gradient −78.3%), ภาพที่มี alpha เนียน (−60.2%),
  ภาพสีแบน/สีน้อย (shapes −57.4%) — planar และ exact palette ได้ผลมาก
* ชนะพอสมควร: ภาพถ่าย/texture (photo −14.2% vs PNG, −55.6% vs zip)
  ใช้ pipeline interleaved + LZMA
* แพ้/เสมอตัว: noise สุ่มล้วน (−0.2% vs PNG) เพราะไม่มีอะไรให้บีบอัด
  ไฟล์ JER2 ยังเล็กกว่า PNG และ zip เล็กน้อย แต่ไม่มาก
* ถ้าไม่นับ noise: PNG 108,973 → v1 91,298 (16.2%) → v2 88,952
  (18.4% เล็กลงกว่า PNG, และ 2.6% เล็กกว่า v1)
* zip ของไฟล์ PNG เองมีขนาดใกล้ PNG มาก (gradient 1,577 / photo 100,057 /
  shapes 1,426 / noise 120,439 / alpha 5,158 ไบต์) การบีบอัดซ้ำไฟล์ที่
  บีบอัดแล้วไม่ได้ช่วยอะไร

## เทสต์

```
python test_jer.py        # หรือ python -m pytest
Ran 36 tests in 142.7s
OK
```

ครอบคลุม: lossless คืนพิกเซลเดิมทุกภาพ (RGB/RGBA/gray/alpha), header/CRC,
JER2 ทั้ง 3 pipeline ที่ถูกเลือกจริง (planar, palette, interleaved)
บวก token pipeline ที่ทดสอบด้วยไฟล์ที่สร้างเอง, ขนาด JER2 ≤ PNG และ ≤ v1,
ไฟล์เสียหาย (magic/version/CRC/truncate/decompress/pipeline/index/token),
decode ข้าม v1/v2, และ CLI ทั้ง encode/decode/info

## ข้อจำกัด (ตามที่เจ้าของกำหนดรอบนี้)

* **ไม่รองรับ** PNG 16 บิต, interlaced, animation และ metadata (ICC/EXIF)
  — ไฟล์แบบนี้จะถูกปฏิเสธพร้อมข้อความ error
* exact palette และ pixel tokens ใช้ได้เมื่อสีไม่เกิน 256 สี; ถ้าสีมากกว่า
  จะใช้ interleaved/planar แทน (ยัง lossless)
* ภาพ noise สุ่มล้วนแทบไม่เล็กลงกว่า PNG เพราะข้อมูลเกือบไม่มีความซ้ำ
* LZMA ใน Python ทำงานช้าและกิน RAM กับภาพใหญ่ (โหลดทั้งภาพไว้ในหน่วยความจำ)
  ภาพตัวอย่าง 320x240 ใช้เวลาราว 2-4 วินาทีต่อไฟล์
* brotli เป็นตัวเลือกเสริม: เครื่องนี้ไม่มีโมดูล brotli จึงวัดด้วย zlib/LZMA
  เท่านั้น ไฟล์ที่เขียนด้วย brotli ต้องมี brotli ตอน decode
* `.zip` ที่วัดคือ zip ของไบต์พิกเซลดิบ ไม่ใช่ zip ของ PNG (ถ้า zip ไฟล์ PNG
  ที่บีบอัดแล้ว ขนาดจะใกล้เคียง PNG ตามที่ระบุข้างบน)

## คำถามที่ต้องให้เจ้าของตัดสินใจ

1. ยังต้องเขียน JER1 (`--v1` และโหมด `--lossy` เดิม) ต่อไป หรือลบทิ้งในรอบหน้า
2. ต้องการ pipeline ใหม่เพิ่มไหม เช่น tile/pattern dictionary สำหรับภาพ
   screenshot หรือการบีบอัดแบบ context model เฉพาะทาง
3. ภาพขนาดใหญ่ (หลายสิบเมกะพิกเซล) ต้องรองรับในหน่วยความจำจำกัดไหม
   ถ้าใช่ต้องเปลี่ยนเป็น encode/decode แบบ streaming
4. ต้องการให้ `--quality`/`--dither` กลับมาเป็นฟีเจอร์ใน JER2 ไหม
   (ตอนนี้สเปกใหม่เป็น lossless-only ตามที่กำหนด)
