import React from "react";
import { ACCENT_PRESETS } from "../design/accentPresets";
import { useThemeContext } from "../design/ThemeContext";
import { TouchButton } from "../primitives/TouchButton";
import {
  IO_WARN_THRESHOLD, IO_DANGER_THRESHOLD, LOAD_WARNING, LOAD_DANGER,
  STALE_READING_SECONDS, STALE_CLI_INVENTORY_SECONDS,
} from "../design/capacityThresholds";
import { ThemeSelector } from "./ThemeSelector";

const modes = [["system", "Auto"], ["light", "Warm Stone"], ["dark", "Graphite"]] as const;

function FleetThresholds() {
  return (
    <section aria-label="Fleet thresholds" className="settings-limits">
      <h4>Fleet thresholds</h4>
      <p>These readings explain when the dashboard flags capacity. A host health report takes priority over CPU and memory.</p>
      <dl>
        <div><dt>CPU or memory</dt><dd>Warning ≥ {LOAD_WARNING}%</dd><dd>Critical ≥ {LOAD_DANGER}%</dd></div>
        <div><dt>I/O pressure</dt><dd>Warning ≥ {IO_WARN_THRESHOLD}%</dd><dd>Critical ≥ {IO_DANGER_THRESHOLD}%</dd></div>
        <div><dt>Capacity</dt><dd>Stale after {STALE_READING_SECONDS} s</dd></div>
        <div><dt>CLI inventory</dt><dd>Stale after {STALE_CLI_INVENTORY_SECONDS.toLocaleString("en-US")} s</dd></div>
      </dl>
    </section>
  );
}

export function ThemeSettings() {
  const { mode, setMode, customThemes, accentColor, setAccentColor } = useThemeContext();

  return (
    <div className="section theme-settings">
      <h3 className="theme-settings__title">Theme Settings</h3>
      
      <div className="theme-settings__group">
        <h4 className="theme-settings__group-title">Appearance</h4>
        <div className="settings-modes" role="group" aria-label="Appearance">
          {modes.map(([id, label]) => (
            <button key={id} type="button" aria-pressed={mode === id} onClick={() => setMode(id)}>{label}</button>
          ))}
        </div>
        <p>Auto follows your device. All themes are available below.</p>
        <ThemeSelector currentMode={mode} onThemeChange={setMode} customThemes={customThemes} />
      </div>

      <div>
        <h4 className="theme-settings__group-title">Accent Color</h4>
        <div className="theme-settings__accent-list">
          <TouchButton
            className="theme-settings__default-accent"
            onClick={() => setAccentColor(null)}
            pressed={!accentColor}
          >
            Default
          </TouchButton>
          {ACCENT_PRESETS.map((preset) => (
            <button
              key={preset.name}
              onClick={() => setAccentColor(preset.value)}
              title={preset.name}
              aria-label={`${preset.name} accent`}
              aria-pressed={accentColor === preset.value}
              className={`theme-settings__accent-swatch theme-settings__accent-swatch--${preset.tone}`}
            />
          ))}
        </div>
      </div>
      <FleetThresholds />
    </div>
  );
}
