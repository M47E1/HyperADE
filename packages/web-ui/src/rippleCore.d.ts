/*
 * Flowing dot-matrix & physical click-ripple engine for horizontal topology cards and slots.
 */
export interface RippleConfig {
  readonly fontSize: number;
  readonly cellWidth: number;
  readonly cellHeight: number;
  readonly changeRate: number;
}

export interface DotMatrixHost {
  setTone(tone: 'dark' | 'light' | 'geek'): void;
  dispose(): void;
}

export interface RippleCore {
  RIPPLE: RippleConfig;
  parseCssColorToRgb(cssColor: string): [number, number, number] | null;
  attachDotMatrixHost(root: HTMLElement, tone: 'dark' | 'light' | 'geek'): DotMatrixHost;
}

declare const rippleCore: RippleCore;
export default rippleCore;
