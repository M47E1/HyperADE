import type {JSX} from './kit'

type Props = JSX.ButtonHTMLAttributes<HTMLButtonElement>
const spins = new WeakMap<SVGElement,Animation>()

export function RefreshButton({className,onClick,children,...props}:Props) {
 return <button {...props} type="button" className={className ? `btn-refresh ${className}` : 'btn-refresh'}
  onClick={event=>{
   const icon = event.currentTarget.querySelector('svg')
   if (typeof icon?.animate==='function' && !matchMedia('(prefers-reduced-motion: reduce)').matches) {
    spins.get(icon)?.cancel()
    spins.set(icon,icon.animate([{rotate:'0deg'},{rotate:'360deg'}],{duration:480,easing:'cubic-bezier(.2,.75,.25,1)'}))
   }
   onClick?.(event)
  }}>{children}</button>
}
