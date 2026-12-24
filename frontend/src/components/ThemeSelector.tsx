/**
 * ThemeSelector — dropdown component for fleet-wide theme switching.
 *
 * Displays all fleet themes grouped by category with color
 * preview swatches. Supports system preference auto-detection.
 *
 * Addresses: Runner_Dashboard#618 (Color Theme Management)
 */
import React, { useCallback, useState, useRef, useEffect } from 'react';
import {
  FLEET_THEMES,
  getFleetThemesByCategory,
  getFleetThemeDisplayName,
  isFleetThemeDark,
  type FleetThemeId,
} from '../design/fleetThemes';
import type { CustomTheme, ThemeMode } from '../hooks/useTheme';
import { GearGlyph, MoonGlyph, SunGlyph } from '../pages/decompIcons';

interface ThemeSelectorProps {
  currentMode: ThemeMode;
  customThemes?: readonly CustomTheme[];
  onThemeChange: (mode: ThemeMode) => void;
}

const CATEGORY_LABELS: Record<string, string> = {
  standard: 'Standard',
  neutral: 'Neutral',
  nature: 'Nature',
  editor: 'Editor / IDE',
  office: 'Office',
  accessibility: 'Accessibility',
};

function themeLabel(id: ThemeMode) {
  // Retain the distinct pre-editorial graphite palette and its saved identifier.
  if (id === 'dark') return 'Graphite';
  if (id === 'light') return 'Warm Stone';
  if (id === 'graphite') return 'Graphite Classic';
  return getFleetThemeDisplayName(id);
}

function ThemeSwatch({ themeId }: { themeId: FleetThemeId }) {
  const def = FLEET_THEMES[themeId];
  if (!def) return null;
  const { bg, accent, text, border } = def.colors;
  return (
    <div
      style={{
        display: 'flex',
        gap: '2px',
        marginLeft: 'auto',
        flexShrink: 0,
      }}
    >
      {[bg, accent, text, border].map((color, i) => (
        <span
          key={i}
          style={{
            width: '12px',
            height: '12px',
            borderRadius: '3px',
            backgroundColor: color,
            border: '1px solid rgba(128,128,128,0.3)',
          }}
        />
      ))}
    </div>
  );
}

export const ThemeSelector: React.FC<ThemeSelectorProps> = ({
  currentMode,
  customThemes = [],
  onThemeChange,
}) => {
  const [isOpen, setIsOpen] = useState(false);
  const dropdownRef = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const categories = getFleetThemesByCategory();
  // Match the runtime's first palette for each ID. Older saves can lack a name.
  const saved = new Map<string, string>();
  for (const { id, name } of customThemes) {
    if (saved.has(id)) continue;
    const label = typeof name === 'string' ? name.trim() : '';
    saved.set(id, label || `Saved theme ${saved.size + 1}`);
  }

  // Close on click outside
  useEffect(() => {
    const handler = (e: MouseEvent) => {
      if (dropdownRef.current && !dropdownRef.current.contains(e.target as Node)) {
        setIsOpen(false);
      }
    };
    document.addEventListener('mousedown', handler);
    return () => document.removeEventListener('mousedown', handler);
  }, []);

  const handleSelect = useCallback(
    (mode: ThemeMode) => {
      onThemeChange(mode);
      trigger.current?.focus();
      setIsOpen(false);
    },
    [onThemeChange],
  );

  const currentLabel: React.ReactNode =
    currentMode === 'system' ? (
      <>
        <GearGlyph size={12} /> System
      </>
    ) : (
      saved.get(currentMode) ?? themeLabel(currentMode)
    );

  return (
    <div
      ref={dropdownRef}
      id="theme-selector"
      onKeyDown={(event) => {
        if (isOpen && event.key === 'Escape') {
          event.stopPropagation();
          setIsOpen(false);
          trigger.current?.focus();
        }
      }}
      onBlur={(event) => {
        if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget)) setIsOpen(false);
      }}
      style={{ position: 'relative', display: 'inline-block' }}
    >
      <button
        id="theme-selector-toggle"
        ref={trigger}
        aria-expanded={isOpen}
        aria-controls={isOpen ? "theme-selector-dropdown" : undefined}
        className="btn"
        onClick={() => setIsOpen(!isOpen)}
        title="Change theme"
        style={{
          gap: '6px',
          minWidth: '120px',
          justifyContent: 'space-between',
        }}
      >
        <span style={{ fontSize: '13px' }}>{currentLabel}</span>
        <span style={{ fontSize: '10px', opacity: 0.6 }}>
          {isOpen ? '▲' : '▼'}
        </span>
      </button>

      {isOpen && (
        <div
          id="theme-selector-dropdown"
          style={{
            position: 'absolute',
            top: 'calc(100% + 4px)',
            right: 0,
            width: '280px',
            maxHeight: '420px',
            overflowY: 'auto',
            background: 'var(--bg-card)',
            border: '1px solid var(--border)',
            borderRadius: '10px',
            boxShadow: '0 12px 40px rgba(0,0,0,0.3)',
            zIndex: 9999,
            padding: '6px 0',
          }}
        >
          {/* System option */}
          <button
            id="theme-option-system"
            aria-pressed={currentMode === 'system'}
            onClick={() => handleSelect('system')}
            style={{
              ...optionStyle,
              background:
                currentMode === 'system'
                  ? 'var(--bg-hover)'
                  : 'transparent',
              fontWeight: currentMode === 'system' ? 600 : 400,
            }}
          >
            <span>
              <GearGlyph size={12} /> System
            </span>
          </button>

          {saved.size > 0 && (
            <div role="group" aria-label="Saved themes">
              {Array.from(saved, ([id, label]) => (
                <button
                  key={id}
                  type="button"
                  aria-label={`Select saved theme ${label}`}
                  aria-pressed={currentMode === id}
                  onClick={() => handleSelect(id)}
                  style={{ ...optionStyle, background: currentMode === id ? 'var(--bg-hover)' : 'transparent' }}
                >
                  {label}
                </button>
              ))}
            </div>
          )}

          {/* Fleet themes by category */}
          {Object.entries(categories).map(([category, themeIds]) => (
            <React.Fragment key={category}>
              <div
                style={{
                  padding: '8px 14px 4px',
                  fontSize: '10px',
                  fontWeight: 600,
                  textTransform: 'uppercase',
                  letterSpacing: '0.5px',
                  color: 'var(--text-muted)',
                }}
              >
                {CATEGORY_LABELS[category] ?? category}
              </div>
              {themeIds.map((id) => (
                <button
                  key={id}
                  aria-pressed={currentMode === id}
                  id={`theme-option-${id}`}
                  title={`Switch to ${themeLabel(id)} theme`}
                  aria-label={`Select ${themeLabel(id)} theme`}
                  onClick={() => handleSelect(id)}
                  style={{
                    ...optionStyle,
                    background:
                      currentMode === id
                        ? 'var(--bg-hover)'
                        : 'transparent',
                    fontWeight: currentMode === id ? 600 : 400,
                  }}
                >
                  <span
                    style={{
                      display: 'inline-flex',
                      alignItems: 'center',
                      gap: '6px',
                    }}
                  >
                    {isFleetThemeDark(id) ? <MoonGlyph size={12} /> : <SunGlyph size={12} />}
                    {themeLabel(id)}
                  </span>
                  <ThemeSwatch themeId={id} />
                </button>
              ))}
            </React.Fragment>
          ))}
        </div>
      )}
    </div>
  );
};

const optionStyle: React.CSSProperties = {
  display: 'flex',
  alignItems: 'center',
  width: '100%',
  padding: '7px 14px',
  border: 'none',
  cursor: 'pointer',
  fontSize: '13px',
  color: 'var(--text-primary)',
  transition: 'background 0.1s',
  textAlign: 'left',
};
