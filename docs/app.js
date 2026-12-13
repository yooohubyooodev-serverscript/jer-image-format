// docs/app.js -- UI for the client-side .jer playground. No uploads: all
// work happens in this tab.

import {
  decodePNG,
  encodePNG,
  encodeJER2,
  decodeJER2,
  parseJER2Header,
  imagesEqual,
  pipelineLabel,
  MODE_NAMES,
} from './jer2.js';

const $ = (id) => document.getElementById(id);

const state = {
  pngBytes: null,
  pngName: 'image.png',
  image: null,
  jer: null,
  jerName: 'image.jer',
  jerUrl: null,
  pngUrl: null,
};

function formatBytes(bytes) {
  return bytes.toLocaleString('en-US') + ' ไบต์';
}

function formatKB(bytes) {
  return (bytes / 1024).toFixed(1) + ' KB';
}

function isPNG(bytes) {
  const sig = [137, 80, 78, 71, 13, 10, 26, 10];
  return bytes.length >= 8 && sig.every((v, i) => bytes[i] === v);
}

function isJER(bytes) {
  return bytes.length >= 4 &&
    bytes[0] === 74 && bytes[1] === 69 && bytes[2] === 82;
}

function setStatus(text, kind = '') {
  const el = $('status');
  el.textContent = text;
  el.className = 'status ' + kind;
  el.hidden = !text;
}

function setProgress(text) {
  $('progress').textContent = text;
}

function setBusy(busy, text) {
  $('busy').hidden = !busy;
  if (busy) setProgress(text || '');
  $('pick-png').disabled = busy;
  $('pick-jer').disabled = busy;
  $('decode-button').disabled = busy || !state.jer;
}

function revoke(url) {
  if (url) URL.revokeObjectURL(url);
}

function resetOutputs() {
  revoke(state.jerUrl);
  revoke(state.pngUrl);
  state.jerUrl = null;
  state.pngUrl = null;
  $('jer-link').removeAttribute('href');
  $('png-link').removeAttribute('href');
  $('actions').hidden = true;
}

function baseName(name) {
  return name.replace(/\.(png|jer|jpe?g)$/i, '') || 'image';
}

function showError(error) {
  console.error(error);
  setStatus('ผิดพลาด: ' + (error && error.message ? error.message : String(error)), 'error');
  setBusy(false);
}

async function processPNG(bytes, name) {
  resetOutputs();
  setBusy(true, 'กำลังอ่านไฟล์ PNG...');
  setStatus('');
  try {
    const image = await decodePNG(bytes);
    state.pngBytes = bytes;
    state.pngName = name;
    state.image = image;

    setProgress('กำลังบีบอัดเป็น .jer...');
    const jer = await encodeJER2(image, bytes.length, (done, total) => {
      setProgress('กำลังบีบอัดเป็น .jer... ' + done + '/' + total);
    });
    const header = parseJER2Header(jer);
    state.jer = jer;
    state.jerName = baseName(name) + '.jer';
    state.jerUrl = URL.createObjectURL(
      new Blob([jer], { type: 'application/octet-stream' }));

    setProgress('กำลังตรวจสอบพิกเซล...');
    const decoded = await decodeJER2(jer);
    const identical = imagesEqual(image, decoded);

    const saving = bytes.length
      ? (1 - jer.length / bytes.length) * 100
      : 0;
    $('summary').textContent = saving >= 0
      ? 'เล็กลง ' + saving.toFixed(1) + '%'
      : 'ใหญ่ขึ้น ' + Math.abs(saving).toFixed(1) + '%';
    $('summary').className = 'summary ' + (saving >= 0 ? 'good' : 'warn');

    $('stat-png').textContent = formatBytes(bytes.length);
    $('stat-png-kb').textContent = formatKB(bytes.length);
    $('stat-jer').textContent = formatBytes(jer.length);
    $('stat-jer-kb').textContent = formatKB(jer.length);
    $('stat-saving').textContent = saving.toFixed(1) + '%';
    $('stat-pipeline').textContent = pipelineLabel(header);
    $('stat-size').textContent = image.width + ' × ' + image.height;
    $('stat-mode').textContent =
      'lossless (' + MODE_NAMES[header.colorMode] + ')';

    const check = $('verify');
    if (identical) {
      check.className = 'verify ok';
      check.textContent = '✅ ถอดรหัสแล้วพิกเซลตรงกันทุกไบต์ (' +
        (image.width * image.height).toLocaleString('en-US') + ' พิกเซล)';
    } else {
      check.className = 'verify bad';
      check.textContent = '❌ พิกเซลไม่ตรงกับต้นฉบับ';
    }

    $('jer-link').href = state.jerUrl;
    $('jer-link').download = state.jerName;
    $('actions').hidden = false;
    $('decode-button').disabled = false;
    setStatus('เสร็จแล้ว ไฟล์นี้ทำงานในเบราว์เซอร์เท่านั้น ไม่มีการอัปโหลด', 'ok');
  } catch (error) {
    showError(error);
  } finally {
    setBusy(false);
    setProgress('');
  }
}

async function showDecoded(jerBytes, name) {
  const image = await decodeJER2(jerBytes);
  const header = parseJER2Header(jerBytes);
  const png = await encodePNG(image);
  revoke(state.pngUrl);
  state.pngUrl = URL.createObjectURL(new Blob([png], { type: 'image/png' }));

  $('decoded-card').hidden = false;
  $('decoded-info').textContent =
    image.width + ' × ' + image.height + ' · ' + image.mode +
    ' · ' + pipelineLabel(header) + ' · ไฟล์ .jer ' +
    formatBytes(jerBytes.length);
  $('png-link').href = state.pngUrl;
  $('png-link').download = baseName(name) + '.png';
  return image;
}

async function decodeCurrent() {
  if (!state.jer) return;
  setBusy(true, 'กำลังถอดรหัส .jer...');
  try {
    const image = await showDecoded(state.jer, state.jerName);
    const check = $('verify');
    if (state.image) {
      if (imagesEqual(state.image, image)) {
        check.className = 'verify ok';
        check.textContent = '✅ ภาพที่ถอดจาก .jer ตรงกับ PNG ต้นฉบับทุกไบต์';
      } else {
        check.className = 'verify bad';
        check.textContent = '❌ ภาพที่ถอดไม่ตรงกับต้นฉบับ';
      }
    }
    setStatus('ถอดรหัสสำเร็จ ดาวน์โหลด PNG ได้เลย', 'ok');
  } catch (error) {
    showError(error);
  } finally {
    setBusy(false);
  }
}

async function openJer(bytes, name) {
  resetOutputs();
  setBusy(true, 'กำลังอ่าน .jer...');
  try {
    state.image = null;
    state.jer = bytes;
    state.jerName = baseName(name) + '.jer';
    state.jerUrl = URL.createObjectURL(
      new Blob([bytes], { type: 'application/octet-stream' }));
    await showDecoded(bytes, name);
    $('summary').textContent = 'เปิดไฟล์ .jer';
    $('summary').className = 'summary';
    $('stat-png').textContent = '—';
    $('stat-png-kb').textContent = 'ไม่มี PNG ต้นฉบับ';
    $('stat-jer').textContent = formatBytes(bytes.length);
    $('stat-jer-kb').textContent = formatKB(bytes.length);
    $('stat-saving').textContent = '—';
    const header = parseJER2Header(bytes);
    $('stat-pipeline').textContent = pipelineLabel(header);
    $('stat-size').textContent = header.width + ' × ' + header.height;
    $('stat-mode').textContent =
      'lossless (' + MODE_NAMES[header.colorMode] + ')';
    $('verify').className = 'verify';
    $('verify').textContent = 'ไม่มีภาพต้นฉบับให้เทียบ แต่ถอดรหัสได้ตามสเปก';
    $('jer-link').href = state.jerUrl;
    $('jer-link').download = state.jerName;
    $('actions').hidden = false;
    $('decode-button').disabled = false;
    setStatus('เปิดไฟล์ .jer แล้ว ดาวน์โหลด PNG ได้เลย', 'ok');
  } catch (error) {
    showError(error);
  } finally {
    setBusy(false);
  }
}

async function handleFile(file) {
  if (!file) return;
  try {
    const bytes = new Uint8Array(await file.arrayBuffer());
    if (isPNG(bytes)) {
      await processPNG(bytes, file.name || 'image.png');
    } else if (isJER(bytes)) {
      if (!isJER2(bytes)) {
        throw new Error('ไฟล์ JER1 เก่า หรือไฟล์นี้ใช้ LZMA — เว็บรองรับ JER2/zlib');
      }
      await openJer(bytes, file.name || 'image.jer');
    } else {
      throw new Error('เลือกไฟล์ PNG หรือ .jer (JER2) เท่านั้น');
    }
  } catch (error) {
    showError(error);
  }
}

function isJER2(bytes) {
  return bytes.length >= 4 &&
    bytes[0] === 74 && bytes[1] === 69 && bytes[2] === 82 && bytes[3] === 50;
}

function setup() {
  const pngInput = $('png-input');
  const jerInput = $('jer-input');
  const drop = $('drop');

  $('pick-png').addEventListener('click', () => pngInput.click());
  $('pick-jer').addEventListener('click', () => jerInput.click());
  pngInput.addEventListener('change', () => {
    if (pngInput.files[0]) handleFile(pngInput.files[0]);
    pngInput.value = '';
  });
  jerInput.addEventListener('change', () => {
    if (jerInput.files[0]) handleFile(jerInput.files[0]);
    jerInput.value = '';
  });

  drop.addEventListener('click', (event) => {
    if (event.target.closest('button')) return;
    pngInput.click();
  });
  drop.addEventListener('keydown', (event) => {
    if (event.key === 'Enter' || event.key === ' ') pngInput.click();
  });
  drop.addEventListener('dragover', (event) => {
    event.preventDefault();
    drop.classList.add('over');
  });
  drop.addEventListener('dragleave', () => drop.classList.remove('over'));
  drop.addEventListener('drop', (event) => {
    event.preventDefault();
    drop.classList.remove('over');
    const file = event.dataTransfer.files[0];
    if (file) handleFile(file);
  });

  $('decode-button').addEventListener('click', decodeCurrent);

  if (typeof CompressionStream === 'undefined') {
    setStatus('เบราว์เซอร์นี้ไม่รองรับ CompressionStream กรุณาใช้ Chrome/Safari เวอร์ชันใหม่', 'error');
  }
}

document.addEventListener('DOMContentLoaded', setup);
