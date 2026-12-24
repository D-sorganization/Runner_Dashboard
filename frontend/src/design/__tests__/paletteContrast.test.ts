import rams from '../../../../docs/design/rams-editorial/tokens.json'
import { FLEET_THEMES, fleetThemeToCssVars } from '../fleetThemes'
import { editorialType } from '../type'
import { describe, expect, it } from 'vitest'
import {
  darkColorTokens,
  lightColorTokens,
  darkBadgeTokens,
  lightBadgeTokens,
} from '../tokens'

/**
 * WCAG 2.1 relative luminance and contrast ratio calculation.
 */
function channelLuminance(srgb: number): number {
  const c = srgb / 255
  return c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4)
}

function relativeLuminance(hex: string): number {
  const h = hex.replace('#', '')
  const r = channelLuminance(parseInt(h.slice(0, 2), 16))
  const g = channelLuminance(parseInt(h.slice(2, 4), 16))
  const b = channelLuminance(parseInt(h.slice(4, 6), 16))
  return 0.2126 * r + 0.7152 * g + 0.0722 * b
}

function contrastRatio(hex1: string, hex2: string): number {
  const l1 = relativeLuminance(hex1)
  const l2 = relativeLuminance(hex2)
  const lighter = Math.max(l1, l2)
  const darker = Math.min(l1, l2)
  return (lighter + 0.05) / (darker + 0.05)
}

/** Simulate blending a foreground hex with alpha onto a background hex. */
function blendHex(fgColor: string, alpha: number, bgColor: string): string {
  const fgH = fgColor.replace('#', '')
  const bgH = bgColor.replace('#', '')
  const r = Math.round(
    parseInt(bgH.slice(0, 2), 16) * (1 - alpha) + parseInt(fgH.slice(0, 2), 16) * alpha,
  )
  const g = Math.round(
    parseInt(bgH.slice(2, 4), 16) * (1 - alpha) + parseInt(fgH.slice(2, 4), 16) * alpha,
  )
  const b = Math.round(
    parseInt(bgH.slice(4, 6), 16) * (1 - alpha) + parseInt(fgH.slice(4, 6), 16) * alpha,
  )
  return `#${r.toString(16).padStart(2, '0')}${g.toString(16).padStart(2, '0')}${b.toString(16).padStart(2, '0')}`
}

describe('Design Foundation: Palette WCAG AA Contrast', () => {
  describe('Dark palette contrast', () => {
    it('primary text on bgPrimary and bgCard clears 4.5:1 (WCAG AA normal text)', () => {
      const ratioPrimary = contrastRatio(darkColorTokens.textPrimary, darkColorTokens.bgPrimary)
      const ratioCard = contrastRatio(darkColorTokens.textPrimary, darkColorTokens.bgCard)
      expect(ratioPrimary).toBeGreaterThanOrEqual(4.5)
      expect(ratioCard).toBeGreaterThanOrEqual(4.5)
    })

    it('secondary text on bgPrimary and bgCard clears 4.5:1', () => {
      const ratioPrimary = contrastRatio(darkColorTokens.textSecondary, darkColorTokens.bgPrimary)
      const ratioCard = contrastRatio(darkColorTokens.textSecondary, darkColorTokens.bgCard)
      expect(ratioPrimary).toBeGreaterThanOrEqual(4.5)
      expect(ratioCard).toBeGreaterThanOrEqual(4.5)
    })

    it('muted text clears 4.5:1 on every dark surface (#833, axe color-contrast)', () => {
      for (const bg of [darkColorTokens.bgPrimary, darkColorTokens.bgSecondary, darkColorTokens.bgTertiary, darkColorTokens.bgCard]) {
        expect(contrastRatio(darkColorTokens.textMuted, bg)).toBeGreaterThanOrEqual(4.5)
      }
    })

    it('uses warm neutral charcoal base rather than navy', () => {
      // Warm neutral charcoal has approximately equal R, G, B channels with R/G >= B
      const hex = darkColorTokens.bgPrimary.replace('#', '')
      const r = parseInt(hex.slice(0, 2), 16)
      const g = parseInt(hex.slice(2, 4), 16)
      const b = parseInt(hex.slice(4, 6), 16)
      // Navy would have b significantly higher than r and g
      expect(Math.abs(r - g)).toBeLessThanOrEqual(2)
      expect(b - r).toBeLessThanOrEqual(3)
      expect(darkColorTokens.bgPrimary).toBe('#161615')
      expect(darkColorTokens.bgCard).toBe('#1f1f1d')
    })
  })

  describe('Light palette contrast', () => {
    it('primary text on bgPrimary and bgCard clears 4.5:1', () => {
      const ratioPrimary = contrastRatio(lightColorTokens.textPrimary, lightColorTokens.bgPrimary)
      const ratioCard = contrastRatio(lightColorTokens.textPrimary, lightColorTokens.bgCard)
      expect(ratioPrimary).toBeGreaterThanOrEqual(4.5)
      expect(ratioCard).toBeGreaterThanOrEqual(4.5)
    })

    it('secondary text on bgPrimary and bgCard clears 4.5:1', () => {
      const ratioPrimary = contrastRatio(lightColorTokens.textSecondary, lightColorTokens.bgPrimary)
      const ratioCard = contrastRatio(lightColorTokens.textSecondary, lightColorTokens.bgCard)
      expect(ratioPrimary).toBeGreaterThanOrEqual(4.5)
      expect(ratioCard).toBeGreaterThanOrEqual(4.5)
    })

    it('muted text clears 4.5:1 on every light surface', () => {
      for (const bg of [lightColorTokens.bgPrimary, lightColorTokens.bgSecondary, lightColorTokens.bgTertiary, lightColorTokens.bgCard]) {
        expect(contrastRatio(lightColorTokens.textMuted, bg)).toBeGreaterThanOrEqual(4.5)
      }
    })

    it('uses clean near-white base', () => {
      expect(lightColorTokens.bgPrimary).toBe('#f3f2ef')
      expect(lightColorTokens.bgSecondary).toBe('#ffffff')
      expect(lightColorTokens.bgTertiary).toBe('#e9e7e2')
      expect(lightColorTokens.border).toBe('#d9d7d1')
    })
  })

  describe('Status and badge colors contrast', () => {
    it('dark badge foregrounds clear AA (4.5:1) on 15% tint over bgCard', () => {
      const bgCard = darkColorTokens.bgCard
      const pairs = [
        { name: 'success', fg: darkBadgeTokens.successFg },
        { name: 'warning', fg: darkBadgeTokens.warningFg },
        { name: 'danger', fg: darkBadgeTokens.dangerFg },
        { name: 'info', fg: darkBadgeTokens.infoFg },
      ]

      for (const { name, fg } of pairs) {
        const blended = blendHex(fg, 0.15, bgCard)
        const ratio = contrastRatio(fg, blended)
        expect(ratio, `dark ${name} fg ${fg} on tint ${blended}`).toBeGreaterThanOrEqual(4.5)
      }
    })

    it('light badge foregrounds clear AA (4.5:1) on 12% tint over bgPrimary', () => {
      const bgPrimary = lightColorTokens.bgPrimary
      const pairs = [
        { name: 'success', fg: lightBadgeTokens.successFg },
        { name: 'warning', fg: lightBadgeTokens.warningFg },
        { name: 'danger', fg: lightBadgeTokens.dangerFg },
        { name: 'info', fg: lightBadgeTokens.infoFg },
      ]

      for (const { name, fg } of pairs) {
        const blended = blendHex(fg, 0.12, bgPrimary)
        const ratio = contrastRatio(fg, blended)
        expect(ratio, `light ${name} fg ${fg} on tint ${blended}`).toBeGreaterThanOrEqual(4.5)
      }
    })
  })
})

describe.each(['light', 'dark'] as const)('Rams %s theme', (id) => {
  const t = rams[id]
  const theme = FLEET_THEMES[id]
  const vars = fleetThemeToCssVars(theme)
  const surfaces = [t.bg, t.sf, t.plate, t['tip-bg']]
  function check(fg: string, bg: string, floor = 4.5) {
    expect(contrastRatio(fg, bg), fg + ' on ' + bg).toBeGreaterThanOrEqual(floor)
  }

  it('maps every token and uses the existing semantic warning channel', () => {
    for (const [key, value] of Object.entries(t)) expect(vars['--' + key]).toBe(String(value))
    expect(theme.semantic.warning).toBe(t.acc)
    expect(vars['--accent-yellow']).toBe(theme.semantic.warning)
    expect(vars['--acc-ink']).toBe(id === 'dark' ? '#161615' : '#ffffff')
    expect(vars).toMatchObject({ '--bg-primary': t.bg, '--bg-card': t.sf,
      '--bg-tertiary': t.plate, '--border': t.rule, '--text-primary': t.ink })
    expect(editorialType.h1.fontSize).toBe('40px')
    expect(editorialType.drawerTitle).toEqual({ fontSize: '20px', fontWeight: 500, letterSpacing: '-0.01em' })
    expect(editorialType.eyebrow.fontSize).toBe('11px')
    expect(editorialType.hero).toMatchObject({ fontWeight: 300, color: 'var(--ink)' })
    expect(parseFloat(editorialType.hero.fontSize)).toBeGreaterThanOrEqual(30)
    expect(editorialType.alert.fontWeight).toBe(400)
  })

  it('checks labels, rings, keyboard focus, warning and neutral pills over each surface', () => {
    check(t['acc-ink'], t.acc)
    for (const bg of surfaces) {
      for (const fg of [t.ink, t.ink2, t.acc]) check(fg, bg)
      for (const ring of [t.ink3, vars['--focus-ring']]) check(ring, bg, 3)
      for (const role of ['neutral', 'warning', 'danger', 'success', 'info']) {
        const tint = vars['--badge-' + role + '-bg']
        check(vars['--badge-' + role + '-fg'], blendHex(tint.slice(0, 7), parseInt(tint.slice(7), 16) / 255, bg))
      }
    }
    check(vars['--focus-ring'], t.rule, 3)
  })

  it('checks both sides of activity strokes and ink boundaries on the mineral ramp', () => {
    for (const bg of surfaces) {
      for (const mark of [t['ch-primary'], t['ch-secondary']]) {
        check(mark, bg, 3)
        check(mark, blendHex(mark, t['chart-fill-activity'], bg), 3)
      }
      for (const key of ['st-1', 'st-2', 'st-3', 'st-4', 'st-5', 'st-6', 'st-7'] as const)
        check(t.ink, blendHex(t[key], t['chart-fill-stage'], bg), 3)
    }
  })
})
