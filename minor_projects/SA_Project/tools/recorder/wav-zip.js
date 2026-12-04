// Write numeric fields explicitly in little-endian order, independent of host CPU.
export function encodeBlock(samples) {
  const bytes = new Uint8Array(samples.length * 2);
  const view = new DataView(bytes.buffer);
  let clipped = 0;
  for (let i = 0; i < samples.length; i++) {
    const sample = Math.max(-1, Math.min(1, samples[i]));
    if (Math.abs(sample) >= 0.99) clipped++;
    view.setInt16(i * 2, Math.round(sample * (sample < 0 ? 32768 : 32767)), true);
  }
  return { bytes, clipped };
}

const encoder = new TextEncoder();

export function makeWav(blocks, frames, rate) {
  const length = frames * 2;
  if (length + 36 > 0xffffffff) throw new Error('Take exceeds the RIFF size limit.');
  const header = new Uint8Array(44);
  const fields = new DataView(header.buffer);
  for (const [offset, name] of [[0, 'RIFF'], [8, 'WAVE'], [12, 'fmt '], [36, 'data']]) {
    header.set(encoder.encode(name), offset);
  }
  fields.setUint32(4, length + 36, true);
  fields.setUint32(16, 16, true);
  fields.setUint16(20, 1, true);
  fields.setUint16(22, 1, true);
  fields.setUint32(24, rate, true);
  fields.setUint32(28, rate * 2, true);
  fields.setUint16(32, 2, true);
  fields.setUint16(34, 16, true);
  fields.setUint32(40, length, true);
  return new Blob([header, ...blocks], { type: 'audio/wav' });
}

const crcTable = Uint32Array.from({ length: 256 }, (_, n) => {
  for (let bit = 0; bit < 8; bit++) n = (n >>> 1) ^ ((n & 1) ? 0xedb88320 : 0);
  return n >>> 0;
});

async function crc32(file) {
  let crc = 0xffffffff;
  const reader = file.stream().getReader();
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    for (const byte of value) crc = crcTable[(crc ^ byte) & 255] ^ (crc >>> 8);
  }
  return (crc ^ 0xffffffff) >>> 0;
}

// Classic STORE ZIP. Both directory records reference the original Blob data.
export async function makeZip(files) {
  const localParts = [];
  const directory = [];
  let offset = 0;
  let directorySize = 0;
  for (const [name, file] of files) {
    const label = encoder.encode(name);
    const crc = await crc32(file);
    const local = new Uint8Array(30 + label.length);
    const central = new Uint8Array(46 + label.length);
    const localView = new DataView(local.buffer);
    const centralView = new DataView(central.buffer);
    localView.setUint32(0, 0x04034b50, true);
    centralView.setUint32(0, 0x02014b50, true);
    centralView.setUint16(4, 20, true);
    for (const [view, shift] of [[localView, 0], [centralView, 2]]) {
      view.setUint16(4 + shift, 20, true);
      view.setUint16(6 + shift, 0x0800, true); // UTF-8 filenames
      view.setUint16(12 + shift, 33, true); // 1980-01-01
      view.setUint32(14 + shift, crc, true);
      view.setUint32(18 + shift, file.size, true);
      view.setUint32(22 + shift, file.size, true);
      view.setUint16(26 + shift, label.length, true);
    }
    centralView.setUint32(42, offset, true);
    local.set(label, 30);
    central.set(label, 46);
    localParts.push(local, file);
    directory.push(central);
    offset += local.length + file.size;
    directorySize += central.length;
  }
  if (offset + directorySize > 0xffffffff) throw new Error('Use the individual downloads for this take.');
  const end = new Uint8Array(22);
  const view = new DataView(end.buffer);
  view.setUint32(0, 0x06054b50, true);
  view.setUint16(8, directory.length, true);
  view.setUint16(10, directory.length, true);
  view.setUint32(12, directorySize, true);
  view.setUint32(16, offset, true);
  return new Blob([...localParts, ...directory, end], { type: 'application/zip' });
}
