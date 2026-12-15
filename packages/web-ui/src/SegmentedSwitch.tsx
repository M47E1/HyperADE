import type {CSSProperties,ReactNode} from './kit'

// Equal tracks keep the indicator aligned even when the group wraps or resizes.
export function SegmentedSwitch({label,kind,active,count,accent,children}:{
 label:string;kind:'engine'|'host';active:number;count:number;accent?:string;children:ReactNode
}) {
 return <div className={'cmd-switch '+`cmd-${kind}-switch`}
  role="group" aria-label={label} style={{'--active-index':active,'--segments':count,'--unit':accent} as CSSProperties}>
  {children}
 </div>
}
