/*
 * Ambient glyph ripple engine (rippleCore.js) copied verbatim from
 * AGY Claude Studio v2.5.1 (https://github.com/eosglyph/agy-claude-studio)
 * Licensed under the MIT License.
 */
export interface RippleConfig {
 readonly fontSize: number
 readonly cellWidth: number
 readonly cellHeight: number
 readonly changeRate: number
}

export interface RippleWaveField {
 active(): boolean
 disturb(column: number, row: number): void
 advance(seconds: number): void
}

export interface RipplePalette {
 dark: boolean
 fontFamily: string
 ink: [number, number, number]
 wave: [number, number, number]
}

export interface RippleGlyphField {
 busy(): boolean
 needsDraw(now: number, still: boolean): boolean
 draw(now: number, palette: RipplePalette, still: boolean): void
 dispose(): void
}

export interface RippleCore {
 RIPPLE: RippleConfig
 parseCssColorToRgb(cssColor: string): [number, number, number] | null
 createWaveField(columns: number, rows: number): RippleWaveField
 createGlyphField(canvas: HTMLCanvasElement, columns: number, rows: number, waves: RippleWaveField): RippleGlyphField
}

declare const rippleCore: RippleCore
export default rippleCore
