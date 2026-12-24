/**
 * The three-pane console must not crush the conversation column on narrower
 * windows (#1712 follow-up): at 800px wide it rendered one word per line.
 */
import { readFileSync } from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

const css = readFileSync(path.join(__dirname, "../desktop.css"), "utf8");
const pageCss = readFileSync(path.join(__dirname, "../../Staff/StaffPage.css"), "utf8");

describe("desktop console responsive layout", () => {
  it("overlays the context pane on the conversation's right edge on medium widths (#1718)", () => {
    // Dropping it into a second grid row squeezed it under the roster and scrolled the page sideways.
    const block = css.split("@media (max-width: 1280px)")[1] ?? "";
    expect(block).toMatch(/\.staff-console,\s*\.staff-console--no-context\s*\{[^}]*grid-template-columns:\s*minmax\(200px, 260px\) minmax\(0, 1fr\)/);
    expect(block).toMatch(/\.staff-console__context\s*\{[^}]*position:\s*absolute/);
    expect(block).not.toMatch(/\.staff-console__context\s*\{[^}]*grid-column:\s*1 \/ -1/);
    expect(css).toMatch(/\.staff-console\s*\{[^}]*position:\s*relative/);
  });

  it("gives the docked and overlay panes a shared 44px close control", () => {
    const context = readFileSync(path.join(__dirname, "../context.css"), "utf8");
    const rules = (css + context).match(/\.staff-console__context-close\s*\{[^}]*\}/g);
    expect(rules).toHaveLength(1);
    expect(rules?.[0]).toContain("display: inline-flex");
    expect(rules?.[0]).toContain("width: 44px");
    expect(rules?.[0]).toContain("height: 44px");
  });

  it("stacks every pane in one column on narrow widths", () => {
    const block = css.split("@media (max-width: 900px)")[1] ?? "";
    expect(block).toMatch(/\.staff-console,\s*\.staff-console--no-context\s*\{[^}]*grid-template-columns:\s*minmax\(0, 1fr\)/);
  });

  it("fills the flexed app region and bounds internally scrolling columns", () => {
    expect(css).toMatch(/\.staff-console\s*\{[^}]*height:\s*100%/);
    expect(css).toMatch(/\.staff-console\s*\{[^}]*min-height:\s*0/);
    expect(pageCss).toMatch(/\.staff__content\s*\{[^}]*flex:\s*1/);
    expect(pageCss).toMatch(/\.staff__content\s*\{[^}]*min-height:\s*0/);

    expect(css).toMatch(/\.staff-console__roster\s*\{[^}]*min-height:\s*0/);
    expect(css).toMatch(/\.staff-console__roster\s*\{[^}]*overflow-y:\s*auto/);

    expect(css).toMatch(/\.staff-console__main\s*\{[^}]*min-height:\s*0/);
    expect(css).toMatch(/\.staff-console__main\s*\{[^}]*overflow:\s*hidden/);

    expect(css).toMatch(/\.staff-console__context\s*\{[^}]*min-height:\s*0/);
    expect(css).toMatch(/\.staff-console__context\s*\{[^}]*overflow-y:\s*auto/);
  });
});

