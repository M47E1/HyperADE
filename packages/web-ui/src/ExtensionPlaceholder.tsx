import { Plus } from './IconsExtra';

const corners = {
  nav: '2,3 87,3 98,26 98,97 13,97 2,74',
  mobile: '4,5 76,5 96,29 96,95 24,95 4,71',
  patch: '1,3 95,3 99,25 99,97 5,97 1,75',
} as const;

export function ExtensionPlaceholder({ variant }: { variant: keyof typeof corners }) {
  const label = '扩展槽位 · 前往外观与扩展配置';
  return <a href="#theme" class={'extension-placeholder slot-' + variant + (variant === 'patch' ? ' transit-node' : '')}
    title={label} aria-label={label}>
    <span class="slot-mark">
      <svg class="slot-dash" viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden="true">
        <polygon points={corners[variant]} fill="none" stroke="currentColor" stroke-width="1.25"
          stroke-dasharray="4 3" vector-effect="non-scaling-stroke"/>
      </svg>
      <Plus size={14}/>
    </span>
    {variant === 'mobile' ? <span>扩展槽</span> : variant === 'patch'
      ? <span class="slot-caption"><strong>可扩展槽位</strong><small>EXT SLOT</small></span> : null}
  </a>;
}
