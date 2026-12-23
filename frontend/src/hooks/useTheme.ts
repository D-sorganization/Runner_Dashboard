/**
 * useTheme — React hook for fleet-wide theme management.
 *
 * Extends the original system/light/dark toggle to support all 13
 * fleet themes from the canonical themes.json, plus custom user themes.
 * Maintains backward compatibility: 'system', 'light', 'dark' still work.
 *
 * Addresses: Runner_Dashboard#618 (Color Theme Management)
 */
import { useCallback, useLayoutEffect, useMemo, useState } from 'react';
import { getFleetThemeIds } from '../design/fleetThemes';
import {
  STORAGE_KEY, ACCENT_STORAGE_KEY, CUSTOM_THEMES_KEY, SYSTEM_QUERY, THEME_READY,
  readPreferences, resolvePalette, applyPalette, type ThemeMode, type CustomTheme,
} from '../design/themeRuntime';
export type { ThemeMode, CustomTheme } from '../design/themeRuntime';

function saveCustomThemesToStorage(themes: CustomTheme[]): void {
  try {
    localStorage.setItem(CUSTOM_THEMES_KEY, JSON.stringify(themes));
  } catch {
    // storage full
  }
}

export function useTheme() {
  const [saved] = useState(readPreferences);
  const [mode, setModeState] = useState<ThemeMode>(saved.mode);
  const [systemTheme, setSystemTheme] = useState(saved.system);
  const [customThemes, setCustomThemes] = useState(saved.custom);
  const [accentColor, setAccentColorState] = useState(saved.accent);
  const palette = useMemo(() => resolvePalette(mode, systemTheme, customThemes, accentColor),
    [mode, systemTheme, customThemes, accentColor]);
  const { theme, resolvedThemeId } = palette;
  const isDark = theme === 'dark';
  useLayoutEffect(() => applyPalette(palette), [palette]);

  // Listen for system preference changes
  useLayoutEffect(() => {
    const mql = window.matchMedia(SYSTEM_QUERY);
    const handler = (e: MediaQueryListEvent) => {
      setSystemTheme(e.matches ? 'dark' : 'light');
    };
    mql.addEventListener('change', handler);
    document.dispatchEvent(new Event(THEME_READY));
    setSystemTheme(mql.matches ? 'dark' : 'light');
    return () => mql.removeEventListener('change', handler);
  }, []);

  const setMode = useCallback((next: ThemeMode) => {
    setModeState(next);
    try {
      localStorage.setItem(STORAGE_KEY, next);
    } catch {
      // ignore
    }
  }, []);

  const setAccentColor = useCallback((color: string | null) => {
    setAccentColorState(color);
    try {
      if (color) {
        localStorage.setItem(ACCENT_STORAGE_KEY, color);
      } else {
        localStorage.removeItem(ACCENT_STORAGE_KEY);
      }
    } catch {
      // ignore
    }
  }, []);

  const saveCustomTheme = useCallback(
    (ct: CustomTheme) => {
      setCustomThemes((prev) => {
        const filtered = prev.filter((t) => t.id !== ct.id);
        const updated = [...filtered, ct];
        saveCustomThemesToStorage(updated);
        return updated;
      });
    },
    [],
  );

  const deleteCustomTheme = useCallback(
    (themeId: string) => {
      if (themeId === mode) setMode('system');
      setCustomThemes((prev) => {
        const updated = prev.filter((t) => t.id !== themeId);
        saveCustomThemesToStorage(updated);
        return updated;
      });
    },
    [mode, setMode],
  );

  return {
    /** Resolved light/dark for backward compat. */
    theme,
    /** User's raw preference (may be 'system' or a fleet theme ID). */
    mode,
    /** Resolved fleet theme ID. */
    resolvedThemeId,
    /** Whether current theme is dark. */
    isDark,
    /** All available fleet theme IDs. */
    availableThemes: getFleetThemeIds(),
    /** User-saved custom themes. */
    customThemes,
    /** Change theme mode. */
    setMode,
    /** Current custom accent color. */
    accentColor,
    /** Set custom accent color. */
    setAccentColor,
    /** Save a custom theme. */
    saveCustomTheme,
    /** Delete a custom theme. */
    deleteCustomTheme,
  };
}
