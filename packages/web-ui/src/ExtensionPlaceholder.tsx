import { Plus } from './IconsExtra';

const corners = {
  nav: '2,3 87,3 98,26 98,97 13,97 2,74',
  top: '3,3 80,3 97,24 97,97 20,97 3,76',
  mobile: '4,5 76,5 96,29 96,95 24,95 4,71',
  mini: '2,4 90,4 98,24 98,96 10,96 2,76',
  patch: '1,3 95,3 99,25 99,97 5,97 1,75',
  card: '1,2 97,2 99,16 99,98 3,98 1,84',
  bar: '1,3 97,3 99,22 99,97 3,97 1,78',
} as const;

export function ExtensionPlaceholder({ variant, title, sub, active }: {
  variant: keyof typeof corners;
  title?: string;
  sub?: string;
  active?: boolean;
}) {
  const label = title ? `${title} · 前往外观与扩展配置` : '扩展槽位 · 前往外观与扩展配置';
  return <a href="#theme" class={'extension-placeholder slot-' + variant + (variant === 'patch' ? ' transit-node' : '')}
    aria-current={active ? 'page' : undefined}
    title={label} aria-label={label}>
    <span class="slot-mark">
      <svg class="slot-dash" viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden="true">
        <polygon points={corners[variant]} fill="none" stroke="currentColor" stroke-width="1.25"
          stroke-dasharray="4 3" vector-effect="non-scaling-stroke"/>
      </svg>
      <Plus size={variant === 'top' ? 12 : 14}/>
    </span>
    {variant === 'mobile' ? <span>扩展槽</span> : variant === 'mini' ? <span>{title ?? '扩展槽'}</span>
      : variant === 'patch' || variant === 'card' || variant === 'bar'
        ? <span class="slot-caption"><strong>{title ?? '可扩展槽位'}</strong><small>{sub ?? 'EXT SLOT'}</small></span> : null}
  </a>;
}
