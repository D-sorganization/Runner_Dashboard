import { applyPalette, readPreferences, resolvePalette, SYSTEM_QUERY, THEME_READY } from './themeRuntime'

// This classic, same-origin script executes before the first body element.
const { mode, system, custom, accent } = readPreferences()
applyPalette(resolvePalette(mode, system, custom, accent))
if (mode === 'system') {
  const media = window.matchMedia(SYSTEM_QUERY)
  const sync = (e: MediaQueryListEvent) =>
    applyPalette(resolvePalette(mode, e.matches ? 'dark' : 'light', custom, accent))
  media.addEventListener('change', sync)
  // Offline pages keep this listener. The app takes ownership on mount.
  document.addEventListener(THEME_READY, () => media.removeEventListener('change', sync), { once: true })
}
if (document.documentElement.hasAttribute('data-offline')) {
  document.addEventListener('DOMContentLoaded', () =>
    document.querySelector('#retry')?.addEventListener('click', () => location.reload()))
}
