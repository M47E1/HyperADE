const segments = [
  '4,1 14,1 16,3 14,5 4,5 2,3', '15,6 17,4 17,15 15,17 13,15 13,8',
  '15,19 17,21 17,32 15,30 13,28 13,21', '4,31 14,31 16,33 14,35 4,35 2,33',
  '1,21 3,19 5,21 5,28 1,32', '1,4 5,8 5,15 3,17 1,15', '4,16 14,16 16,18 14,20 4,20 2,18',
];
const masks = [63, 6, 91, 79, 102, 109, 125, 7, 127, 111];

export function SegDigits({ value }: { value: number }) {
  const digits = String(value).padStart(2, '0');
  return <svg class="seg-digits" role="img" aria-label={String(value)} viewBox={`0 0 ${digits.length * 22 + 5} 36`}>
    {[...digits].map((digit, i) => <g key={i} transform={`translate(${i * 22 + 5} 0) skewX(-7)`}>
      {segments.map((points, bit) => <polygon key={bit} points={points} class={masks[+digit] & (1 << bit) ? 'seg-lit' : 'seg-ghost'}/>)}
    </g>)}
  </svg>;
}
