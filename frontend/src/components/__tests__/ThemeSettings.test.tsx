import { describe, it, expect, afterEach, vi } from 'vitest'
import { render, screen, fireEvent, cleanup } from '@testing-library/react'
import { ThemeSettings } from '../ThemeSettings'
import { getFleetThemeIds } from '../../design/fleetThemes'
import { ThemeContext } from '../../design/ThemeContext'

afterEach(cleanup)

describe('ThemeSettings — mounts the full ThemeSelector', () => {
  it('exposes the full fleet palette and distinguishes the original Graphite', () => {
    render(<ThemeSettings />)
    // The selector toggle is present and opens the full category picker.
    fireEvent.click(screen.getByTitle('Change theme'))
    expect(document.getElementById('theme-option-graphite')).toHaveTextContent('Graphite Classic')
    expect(document.getElementById('theme-option-dark')).toHaveTextContent('Graphite')
    for (const id of getFleetThemeIds()) {
      expect(document.getElementById(`theme-option-${id}`)).not.toBeNull()
    }
  })

  it('still renders the accent-color presets', () => {
    render(<ThemeSettings />)
    expect(screen.getByText('Accent Color')).not.toBeNull()
    expect(screen.getByText('Default')).toHaveAttribute('data-touch-primitive', 'TouchButton')
    expect(screen.getByRole('button', { name: 'Blue accent' })).toHaveClass(
      'theme-settings__accent-swatch--blue',
    )
  })

  it('keeps accent preset values wired to the theme context', () => {
    const setAccentColor = vi.fn()
    render(
      <ThemeContext.Provider
        value={{
          theme: 'dark',
          mode: 'system',
          setMode: vi.fn(),
          accentColor: null,
          setAccentColor,
        }}
      >
        <ThemeSettings />
      </ThemeContext.Provider>,
    )

    fireEvent.click(screen.getByRole('button', { name: 'Blue accent' }))
    expect(setAccentColor).toHaveBeenCalledWith('#58a6ff')
  })
})

it('shows the real capacity cutoffs alongside the primary appearance choices', () => {
  render(<ThemeSettings />)
  for (const name of ['Auto', 'Warm Stone', 'Graphite']) {
    expect(screen.getByRole('button', { name })).toHaveAttribute('aria-pressed')
  }
  const limits = screen.getByRole('region', { name: 'Fleet thresholds' })
  expect(limits).toHaveTextContent(/CPU or memory.*75%.*90%/)
  expect(limits).toHaveTextContent(/I\/O pressure.*20%.*50%/)
  expect(limits).toHaveTextContent(/Capacity.*120 s/)
  expect(limits).toHaveTextContent(/CLI inventory.*1,800 s/)
})

it('dismisses the full palette selector on Escape and returns focus', () => {
  render(<ThemeSettings />)
  const trigger = screen.getByTitle('Change theme')
  fireEvent.click(trigger)
  expect(trigger).toHaveAttribute('aria-expanded', 'true')
  const option = document.getElementById('theme-option-system')!
  option.focus()
  fireEvent.keyDown(option, { key: 'Escape' })
  expect(document.getElementById('theme-option-system')).toBeNull()
  expect(trigger).toHaveFocus()
})

it('keeps saved palettes selectable by name after switching to Auto', () => {
  const setMode = vi.fn()
  const custom = { id: 'studio-1', name: 'Studio', isDark: true, cssVars: {}, createdAt: '2026-01-01' }
  const context = { theme: 'dark' as const, mode: 'system', setMode, accentColor: null, setAccentColor: vi.fn(),
    customThemes: [custom, { ...custom, name: 'Duplicate' }] }
  render(<ThemeContext.Provider value={context}><ThemeSettings /></ThemeContext.Provider>)
  fireEvent.click(screen.getByTitle('Change theme'))
  expect(screen.queryByText('Duplicate')).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: 'Select saved theme Studio' }))
  expect(setMode).toHaveBeenCalledWith('studio-1')
  expect(screen.getByTitle('Change theme')).toHaveFocus()
})

it('does not render a malformed saved name as a React child', () => {
  const saved = JSON.parse('{"id":"local","name":{"label":"not text"},"isDark":false,"cssVars":{}}')
  const context = { theme: 'light' as const, mode: saved.id, setMode: vi.fn(), accentColor: null,
    setAccentColor: vi.fn(), customThemes: [saved] }
  render(<ThemeContext.Provider value={context}><ThemeSettings /></ThemeContext.Provider>)
  const trigger = screen.getByTitle('Change theme')
  expect(trigger).toHaveTextContent('Saved theme 1')
  fireEvent.click(trigger)
  expect(screen.getByText('Saved theme 1', { selector: '#theme-selector-dropdown button' })).toHaveAttribute('aria-pressed', 'true')
})
