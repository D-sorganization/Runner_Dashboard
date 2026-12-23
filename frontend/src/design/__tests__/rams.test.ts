import { describe, expect, it } from "vitest";
import tokens from "../../../../docs/design/rams-editorial/tokens.json";

function luminance(hex: string) {
  expect(hex).toMatch(/^#[\da-f]{6}$/);
  const [r, g, b] = [1, 3, 5].map((start) => {
    const v = parseInt(hex.slice(start, start + 2), 16) / 255;
    return v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

function check(foreground: string, surface: string, minimum = 4.5) {
  const a = luminance(foreground);
  const b = luminance(surface);
  expect(
    (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05),
    foreground + " on " + surface,
  ).toBeGreaterThanOrEqual(minimum);
}

describe.each(["light", "dark"] as const)("Rams %s", (theme) => {
  const t = tokens[theme];
  it("keeps warning labels, pills and focus rings legible", () => {
    check(t["acc-ink"], t.acc);
    expect(t["acc-text"]).toBe(t.acc);
    expect(t["noc-warn"]).toBe(t.acc);
    for (const surface of [t.bg, t.sf, t.plate, t["tip-bg"]]) {
      for (const color of [t.ink, t.ink2, t["acc-text"]]) check(color, surface);
      check(t.ink3, surface, 3);
    }
    for (const surface of [t.bg, t.sf]) {
      for (const color of [
        t.ink3,
        t["noc-ok"],
        t["noc-alt"],
        t["noc-info"],
        t["noc-danger"],
      ])
        check(color, surface);
    }
  });

  it("keeps the triage left bar and solid-ink recommended action legible", () => {
    // WP-12 (#5256): the 3px left bar is an essential graphic on the card,
    // and the recommended action inverts to solid ink with paper-coloured text.
    check(t.acc, t.sf, 3);
    check(t.bg, t.ink);
  });

  it("preserves the seven-stage order, opacities and essential strokes", () => {
    const light = theme === "light";
    expect([t["chart-fill-activity"], t["chart-fill-stage"]]).toEqual(
      light ? [0.22, 0.34] : [0.25, 0.32],
    );
    expect([
      t["st-1"],
      t["st-2"],
      t["st-3"],
      t["st-4"],
      t["st-5"],
      t["st-6"],
      t["st-7"],
    ]).toEqual(
      light
        ? [
            "#3a5a68",
            "#a39a8e",
            "#6c9a9b",
            "#c45c48",
            "#857282",
            "#6b8255",
            "#c2a96e",
          ]
        : [
            "#6f96a8",
            "#9e958a",
            "#89b8b8",
            "#e07b67",
            "#b09bad",
            "#95ad7c",
            "#d4bc84",
          ],
    );
    for (const color of [
      t["ch-primary"],
      t["ch-secondary"],
      t["ch-ceiling"],
      t["ch-available"],
      t["series-a"],
      t["series-b"],
      t["series-c"],
      t["series-avg"],
    ])
      check(color, t.bg, 3);
  });
});
