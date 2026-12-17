// Browser port of packages/qr-svg/hyperade_qr/encoder.py: byte mode, level M.
// Model 2 versions 1–17 cover normal entry origins and encoded share paths.
const totalWords = [26, 44, 70, 100, 134, 172, 196, 242, 292, 346, 404, 466, 532, 581, 655, 733, 815];
const blocksM = [[1, 10], [1, 16], [1, 26], [2, 18], [2, 24], [4, 16], [4, 18], [4, 22], [5, 22],
  [5, 26], [5, 30], [8, 22], [9, 22], [9, 24], [10, 24], [10, 28], [11, 28]];
const alignment = [[], [6, 18], [6, 22], [6, 26], [6, 30], [6, 34], [6, 22, 38], [6, 24, 42],
  [6, 26, 46], [6, 28, 50], [6, 30, 54], [6, 32, 58], [6, 34, 62], [6, 26, 46, 66],
  [6, 26, 48, 70], [6, 26, 50, 74], [6, 30, 54, 78]];
const masks = [
  (x: number, y: number) => (x + y) % 2, (_x: number, y: number) => y % 2, (x: number) => x % 3,
  (x: number, y: number) => (x + y) % 3, (x: number, y: number) => (Math.floor(y / 2) + Math.floor(x / 3)) % 2,
  (x: number, y: number) => (x * y) % 2 + (x * y) % 3, (x: number, y: number) => ((x * y) % 2 + (x * y) % 3) % 2,
  (x: number, y: number) => ((x + y) % 2 + (x * y) % 3) % 2,
];

function mul(a: number, b: number) {
  let c = 0;
  for (; b; b >>= 1) {
    if (b & 1) c ^= a;
    a = (a << 1) ^ (a & 128 ? 0x11d : 0);
  }
  return c;
}
function bch(value: number, degree: number, poly: number) {
  let remainder = value << degree;
  for (let i = 31 - Math.clz32(value); i >= 0; --i) {
    if (remainder & (1 << (i + degree))) remainder ^= poly << i;
  }
  return (value << degree) | remainder;
}

function interleave(data: number[], count: number, ecc: number) {
  let generator = [1], root = 1;
  for (let i = 0; i < ecc; ++i) {
    const next = [...generator, 0];
    generator.forEach((word, j) => next[j + 1] ^= mul(word, root));
    generator = next;
    root = mul(root, 2);
  }
  const short = Math.floor(data.length / count), longer = data.length % count;
  const blocks: number[][] = [], parity: number[][] = [];
  let offset = 0;
  for (let i = 0; i < count; ++i) {
    const length = short + Number(i >= count - longer);
    const block = data.slice(offset, offset + length);
    offset += length;
    blocks.push(block);
    const rest = Array<number>(ecc).fill(0);
    for (const word of block) {
      const factor = word ^ rest.shift()!;
      rest.push(0);
      for (let j = 0; j < ecc; ++j) rest[j] ^= mul(factor, generator[j + 1]);
    }
    parity.push(rest);
  }
  const words: number[] = [];
  for (const column of [blocks, parity]) {
    for (let i = 0; i < column.at(-1)!.length; ++i) {
      for (const row of column) if (i < row.length) words.push(row[i]);
    }
  }
  return words;
}

function penalty(matrix: number[][]) {
  const n = matrix.length;
  function line(values: number[]) {
    const runs = [n]; // The light quiet zone also participates in finder-like patterns.
    let prev = 0;
    for (const value of values) {
      if (value === prev) runs[runs.length - 1]++;
      else { runs.push(1); prev = value; }
    }
    if (prev) runs.push(0);
    runs[runs.length - 1] += n;
    let score = runs.reduce((sum, run, i) => {
      const normal = run - (i === 0 ? n : 0) - (i === runs.length - 1 ? n : 0);
      return sum + (normal >= 5 ? normal - 2 : 0);
    }, 0);
    for (let i = 1; i + 5 < runs.length; i += 2) {
      const a = runs[i];
      if (runs[i + 1] === a && runs[i + 2] === 3 * a && runs[i + 3] === a && runs[i + 4] === a) {
        const l = runs[i - 1], r = runs[i + 5];
        score += 40 * (Number(l >= 4 * a && r >= a) + Number(r >= 4 * a && l >= a));
      }
    }
    return score;
  }
  let score = 0, dark = 0;
  for (let y = 0; y < n; ++y) {
    score += line(matrix[y]) + line(matrix.map(row => row[y]));
    for (let x = 0; x < n; ++x) {
      const value = matrix[y][x];
      dark += value;
      if (x && y && value === matrix[y][x - 1] && value === matrix[y - 1][x] && value === matrix[y - 1][x - 1]) score += 3;
    }
  }
  return score + 10 * Math.floor(Math.abs(20 * dark - 10 * n * n) / (n * n));
}

export function dropQrMatrix(value: string) {
  const data = new TextEncoder().encode(value);
  const index = blocksM.findIndex(([count, ecc], i) => data.length + (i < 9 ? 2 : 3) <= totalWords[i] - count * ecc);
  if (index < 0) return;
  const [count, ecc] = blocksM[index], version = index + 1, size = 17 + 4 * version;
  const capacity = totalWords[index] - count * ecc, width = version < 10 ? 8 : 16;
  const bits: number[] = [];
  const pushBits = (word: number, count: number) => { while (count) bits.push((word >> --count) & 1); };
  pushBits(4, 4); pushBits(data.length, width);
  for (const byte of data) pushBits(byte, 8);
  pushBits(0, Math.min(4, capacity * 8 - bits.length));
  pushBits(0, (8 - bits.length % 8) % 8);
  const words: number[] = [];
  for (let i = 0; i < bits.length; i += 8) words.push(bits.slice(i, i + 8).reduce((sum, bit) => (sum << 1) | bit, 0));
  for (let i = 0; words.length < capacity; ++i) words.push(i % 2 ? 0x11 : 0xec);
  const code = interleave(words, count, ecc);
  const base = Array.from({ length: size }, () => Array<number>(size).fill(-1));
  for (let i = 0; i < size; ++i) base[6][i] = base[i][6] = 1 - i % 2;
  function pattern(cx: number, cy: number, radius: number) {
    for (let y = Math.max(0, cy - radius); y <= Math.min(size - 1, cy + radius); ++y) {
      for (let x = Math.max(0, cx - radius); x <= Math.min(size - 1, cx + radius); ++x) {
        const distance = Math.max(Math.abs(cx - x), Math.abs(cy - y));
        base[y][x] = Number(radius === 4 ? distance !== 2 && distance !== 4 : distance !== 1);
      }
    }
  }
  pattern(3, 3, 4); pattern(size - 4, 3, 4); pattern(3, size - 4, 4);
  const centers = alignment[index], last = centers.at(-1);
  for (const y of centers) for (const x of centers) {
    if (!(x === 6 && (y === 6 || y === last) || x === last && y === 6)) pattern(x, y, 2);
  }
  function format(matrix: number[][], mask: number) {
    const bits = bch(mask, 10, 0x537) ^ 0x5412; // Level M format bits are 00.
    for (let i = 0; i < 15; ++i) {
      const bit = (bits >> i) & 1;
      if (i < 8) matrix[i < 6 ? i : i + 1][8] = matrix[8][size - 1 - i] = bit;
      else matrix[8][i === 8 ? 7 : 14 - i] = matrix[size - 15 + i][8] = bit;
    }
    matrix[size - 8][8] = 1;
  }
  format(base, 0);
  if (version >= 7) {
    const bits = bch(version, 12, 0x1f25);
    for (let i = 0; i < 18; ++i) {
      const x = size - 11 + i % 3, y = Math.floor(i / 3);
      base[y][x] = base[x][y] = (bits >> i) & 1;
    }
  }
  let best: number[][] | undefined, bestScore = Infinity;
  masks.forEach((mask, idx) => {
    const matrix = base.map(row => row.slice());
    let bit = 0, upward = true;
    for (let right = size - 1; right > 0; right -= 2, upward = !upward) {
      if (right === 6) --right;
      for (let i = 0; i < size; ++i) {
        const y = upward ? size - 1 - i : i;
        for (let x = right; x >= right - 1; --x) {
          if (base[y][x] !== -1) continue;
          matrix[y][x] = ((code[bit >> 3] >> (7 - bit % 8)) & 1) ^ Number(mask(x, y) === 0);
          ++bit;
        }
      }
    }
    format(matrix, idx);
    const score = penalty(matrix);
    if (score < bestScore) { best = matrix; bestScore = score; }
  });
  return best;
}
