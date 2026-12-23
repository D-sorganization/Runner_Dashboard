import { afterEach, expect, it, vi } from 'vitest'
import { act, renderHook } from '@testing-library/react'
import { useTheme } from '../useTheme'

afterEach(() => {
  localStorage.clear()
  document.head.querySelector('meta[name="theme-color"]')?.remove()
  document.documentElement.removeAttribute('style')
  vi.restoreAllMocks()
})

it('restores a custom theme and clears its overrides on a change', () => {
  document.head.insertAdjacentHTML('beforeend', '<meta name="theme-color" content="#000000">')
  const custom = { id: 'reading', name: 'Reading', isDark: false, createdAt: '2026-01-01',
    cssVars: { '--bg-primary': '#fffdf4', '--reading-size': '16px' } }
  localStorage.setItem('runner-dashboard:theme-mode', custom.id)
  localStorage.setItem('runner-dashboard:custom-themes', JSON.stringify([custom]))
  const { result } = renderHook(() => useTheme())
  const root = document.documentElement
  const chrome = document.querySelector<HTMLMetaElement>('meta[name="theme-color"]')!
  expect(result.current.mode).toBe('reading')
  expect(root.dataset.theme).toBe('light')
  expect(chrome.content).toBe('#fffdf4')
  expect(root.style.getPropertyValue('--reading-size')).toBe('16px')
  act(() => result.current.setMode('dark'))
  expect(root.style.getPropertyValue('--reading-size')).toBe('')
  expect(root.style.colorScheme).toBe('dark')
  expect(chrome.content).toBe(root.style.getPropertyValue('--bg-primary'))
})

it.each(['null', '{}', '[null]', 'broken'])('ignores malformed saved themes %s', raw => {
  localStorage.setItem('runner-dashboard:theme-mode', 'constructor')
  localStorage.setItem('runner-dashboard:custom-themes', raw)
  const { result } = renderHook(() => useTheme())
  expect(result.current.mode).toBe('system')
  expect(result.current.customThemes).toEqual([])
})
