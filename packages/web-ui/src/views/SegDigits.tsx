const segments = [
 '3.8,1 12.2,1 13.8,2.5 12.1,4 3.9,4 2.2,2.5',
 '14.2,3.4 15.6,4.9 15.6,14.6 14.1,16.1 12.6,14.6 12.6,4.9',
 '14.2,17.9 15.6,19.4 15.6,29.1 14.1,30.6 12.6,29.1 12.6,19.4',
 '3.8,30 12.2,30 13.8,31.5 12.1,33 3.9,33 2.2,31.5',
 '1.9,17.9 3.4,19.4 3.4,29.1 1.8,30.6 0.4,29.1 0.4,19.4',
 '1.9,3.4 3.4,4.9 3.4,14.6 1.8,16.1 0.4,14.6 0.4,4.9',
 '3.8,15.5 12.2,15.5 13.6,17 12.2,18.5 3.8,18.5 2.4,17',
]
const masks = [0x3f,0x06,0x5b,0x4f,0x66,0x6d,0x7d,0x07,0x7f,0x6f]
const pitch = 20

export function SegDigits({value}:{value:number}) {
 const digits = String(value)
 const slots = [...digits.padStart(2, ' ')]
 const width = slots.length * pitch + 6
 return <b className="seg-digits">
  <span className="sr-only">{digits}</span>
  <svg aria-hidden="true" focusable="false" width={width} height={34} viewBox={`0 0 ${width} 34`}>
   {slots.map((digit, index) => {
    const lit = digit === ' ' ? 0 : masks[Number(digit)]
    return <g key={index} transform={`translate(${5.2+index*pitch} 0) skewX(-7)`}>
     <g className="seg-ghost">{segments.map(points => <polygon key={points} points={points}/>)}</g>
     <g className="seg-lit">{segments.map((points, bit) => lit & (1 << bit) ? <polygon key={points} points={points}/> : null)}</g>
    </g>
   })}
  </svg>
 </b>
}
