import { applyPalette, readPreferences, resolvePalette, SYSTEM_QUERY } from './themeRuntime'

// This classic, same-origin script executes before the first body element.
const { mode, system, custom, accent } = readPreferences()
applyPalette(resolvePalette(mode, system, custom, accent))
if (document.documentElement.hasAttribute('data-offline')) {
  if (mode === 'system') window.matchMedia(SYSTEM_QUERY).addEventListener('change', e => {
    applyPalette(resolvePalette(mode, e.matches ? 'dark' : 'light', custom, accent))
  })
  document.addEventListener('DOMContentLoaded', () =>
    document.querySelector('#retry')?.addEventListener('click', () => location.reload()))
}
