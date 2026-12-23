import { FLEET_THEMES, fleetThemeToCssVars, type FleetThemeId } from './fleetThemes'

export const STORAGE_KEY = 'runner-dashboard:theme-mode'
export const ACCENT_STORAGE_KEY = 'runner-dashboard:accent-color'
export const CUSTOM_THEMES_KEY = 'runner-dashboard:custom-themes'
export const THEME_READY = 'runner-dashboard:theme-ready'
export const SYSTEM_QUERY = '(prefers-color-scheme: dark)'

export interface CustomTheme {
  id: string
  name: string
  isDark: boolean
  cssVars: Record<string, string>
  createdAt: string
}

export type ThemeMode = 'system' | FleetThemeId | CustomTheme['id']
type Scheme = 'light' | 'dark'

function stored(key: string) {
  try { return localStorage.getItem(key) } catch { return null }
}

function isBuiltIn(id: string): id is FleetThemeId {
  return Object.prototype.hasOwnProperty.call(FLEET_THEMES, id)
}

function readCustom(): CustomTheme[] {
  try {
    const data = JSON.parse(stored(CUSTOM_THEMES_KEY) ?? '[]')
    if (!Array.isArray(data)) return []
    return data.filter(t => t && typeof t.id === 'string' && t.id && t.id !== 'system' &&
      !isBuiltIn(t.id) && typeof t.isDark === 'boolean' && t.cssVars &&
      typeof t.cssVars === 'object' && !Array.isArray(t.cssVars) &&
      Object.entries(t.cssVars).every(([k, v]) => k.startsWith('--') && typeof v === 'string'))
  } catch { return [] }
}

export function readPreferences() {
  const custom = readCustom()
  const id = stored(STORAGE_KEY)
  const mode = id && (isBuiltIn(id) || custom.some(t => t.id === id)) ? id : 'system'
  const system: Scheme = typeof window === 'undefined' || window.matchMedia(SYSTEM_QUERY).matches ? 'dark' : 'light'
  return { custom, mode, system, accent: stored(ACCENT_STORAGE_KEY) }
}

export function resolvePalette(mode: ThemeMode, system: Scheme, custom: CustomTheme[], accent: string | null) {
  const saved = custom.find(t => t.id === mode)
  const base = isBuiltIn(mode) ? mode : saved ? (saved.isDark ? 'dark' : 'light') : system
  const def = FLEET_THEMES[base]
  const theme: Scheme = def.isDark ? 'dark' : 'light'
  const vars = fleetThemeToCssVars(def)
  if (saved) {
    Object.assign(vars, saved.cssVars)
    const bg = saved.cssVars['--bg-primary'] || saved.cssVars['--bg']
    if (bg) vars['--bg'] = vars['--bg-primary'] = bg
    const text = saved.cssVars['--text-primary'] || saved.cssVars['--ink']
    if (text) vars['--ink'] = vars['--text-primary'] = text
  }
  if (accent) vars['--accent-blue'] = vars['--badge-info-fg'] = accent
  return { theme, vars, resolvedThemeId: saved?.id ?? base }
}

export function applyPalette({ theme, vars }: ReturnType<typeof resolvePalette>) {
  const root = document.documentElement
  root.dataset.theme = theme
  root.style.colorScheme = theme
  for (const [key, value] of Object.entries(vars)) root.style.setProperty(key, value)
  root.style.backgroundColor = 'var(--bg-primary)'
  const chrome = document.querySelector<HTMLMetaElement>('meta[name="theme-color"]')
  if (chrome) chrome.content = vars['--bg-primary']
  return () => { for (const key of Object.keys(vars)) root.style.removeProperty(key) }
}
