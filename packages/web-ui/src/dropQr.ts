// Byte mode, level M, mask 0. Subset of packages/qr-svg for short and long Hub origins.
const symbols = [
  { size: 41, versionBits: 0,       centers: [6, 34],         lengths: [27, 27, 27, 27], ecc: 16 },
  { size: 49, versionBits: 0x085bc, centers: [6, 24, 42],     lengths: [38, 38, 39, 39], ecc: 22 },
  { size: 77, versionBits: 0x0f928, centers: [6, 26, 48, 70], lengths: [41, 41, 41, 41, 41, 42, 42, 42, 42, 42], ecc: 24 },
];

function multiply(a: number, b: number) {
  let value = 0;
  while (b) {
    if (b & 1) value ^= a;
    b >>= 1;
    a = (a << 1) ^ (a & 128 ? 0x11d : 0);
  }
  return value;
}

function codewords(data: Uint8Array, { lengths, ecc }: typeof symbols[number]) {
  // The mode, byte count and four terminator bits take two bytes (three for v15).
  const packed = data.length > 152 ? [0x40, data.length >> 4] : [0x40 | (data.length >> 4)];
  let low = data.length & 15;
  for (const byte of data) {
    packed.push((low << 4) | (byte >> 4));
    low = byte & 15;
  }
  packed.push(low << 4);
  const capacity = lengths.reduce((a, b) => a + b);
  for (let i = 0; packed.length < capacity; i++) packed.push(i % 2 ? 0x11 : 0xec);

  // Reed-Solomon in GF(256), with a separate remainder per block.
  const generator = [1];
  for (let i = 0, root = 1; i < ecc; i++, root = multiply(root, 2)) {
    generator.push(0);
    for (let j = i; j >= 0; j--) generator[j + 1] ^= multiply(generator[j], root);
  }
  const blocks = lengths.map(length => packed.splice(0, length));
  const parity = blocks.map(block => {
    const rem = new Uint8Array(ecc);
    for (const byte of block) {
      const factor = byte ^ rem[0];
      for (let i = 0; i < ecc; i++) rem[i] = (rem[i + 1] || 0) ^ multiply(generator[i + 1], factor);
    }
    return rem;
  });
  const words: number[] = [];
  for (const group of [blocks, parity]) {
    for (let i = 0; i < group[group.length - 1].length; i++) {
      for (const block of group) if (i < block.length) words.push(block[i]);
    }
  }
  return words;
}

export function dropQr(url: string) {
  const bytes = new TextEncoder().encode(url);
  if (bytes.length > 412) return;
  const symbol = symbols[bytes.length <= 106 ? 0 : bytes.length <= 152 ? 1 : 2];
  const { size, versionBits, centers } = symbol;
  const grid = Array.from({ length: size }, () => new Int8Array(size).fill(-1));
  for (let i = 0; i < size; i++) grid[6][i] = grid[i][6] = 1 - i % 2;
  function square(cx: number, cy: number, radius: number) {
    for (let y = Math.max(0, cy - radius); y <= Math.min(size - 1, cy + radius); y++) {
      for (let x = Math.max(0, cx - radius); x <= Math.min(size - 1, cx + radius); x++) {
        const d = Math.max(Math.abs(x - cx), Math.abs(y - cy));
        grid[y][x] = Number(radius === 4 ? d !== 2 && d !== 4 : d !== 1);
      }
    }
  }
  square(3, 3, 4);
  square(size - 4, 3, 4);
  square(3, size - 4, 4);
  for (const x of centers) for (const y of centers) {
    if ((x === 6 && (y === 6 || y === size - 7)) || (y === 6 && x === size - 7)) continue;
    square(x, y, 2);
  }
  for (let i = 0; versionBits && i < 18; i++) {
    const x = size - 11 + i % 3, y = Math.floor(i / 3);
    grid[y][x] = grid[x][y] = (versionBits >> i) & 1;
  }
  // Write both copies of the format word, skipping the timing lines.
  for (let i = 0; i < 15; i++) {
    const bit = (0x5412 >> i) & 1;
    if (i < 8) grid[i < 6 ? i : i + 1][8] = grid[8][size - 1 - i] = bit;
    else grid[8][i === 8 ? 7 : 14 - i] = grid[size - 15 + i][8] = bit;
  }
  grid[size - 8][8] = 1;

  const words = codewords(bytes, symbol);
  let bit = 0, up = true;
  for (let right = size - 1; right > 0; right -= 2, up = !up) {
    if (right === 6) right--;
    for (let i = 0; i < size; i++) {
      const y = up ? size - 1 - i : i;
      for (const x of [right, right - 1]) {
        if (grid[y][x] !== -1) continue;
        const value = (words[bit >> 3] >> (7 - bit % 8)) & 1;
        grid[y][x] = value ^ Number((x + y) % 2 === 0);
        bit++;
      }
    }
  }
  let path = '';
  grid.forEach((row, y) => {
    for (let x = 0; x < size;) {
      if (!row[x]) { x++; continue; }
      const start = x;
      while (row[x]) x++;
      path += `M${start + 4} ${y + 4}h${x - start}v1H${start + 4}z`;
    }
  });
  return { size: size + 8, path };
}
