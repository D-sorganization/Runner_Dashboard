/**
 * The desktop top bar must not push the page wider than the window (#1713):
 * at 800px its fixed-size actions made the whole page scroll sideways.
 */
import { readFileSync } from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

const css = readFileSync(path.join(__dirname, "../../index.css"), "utf8");
const barbCss = readFileSync(path.join(__dirname, "../BarbSidebar.css"), "utf8");

function rule(selector: string): string {
  const start = css.indexOf(`${selector} {`);
  expect(start, `${selector} rule exists`).toBeGreaterThanOrEqual(0);
  return css.slice(start, css.indexOf("}", start));
}

describe("desktop top bar (#1713)", () => {
  it("lets the actions shrink and wrap instead of overflowing", () => {
    const actions = rule(".desktop-shell__actions");
    expect(actions).toMatch(/flex:\s*0 1 auto/);
    expect(actions).toMatch(/flex-wrap:\s*wrap/);
    expect(actions).toMatch(/min-width:\s*0/);
  });

  it("keeps the top bar itself within the window", () => {
    expect(rule(".desktop-shell__topbar")).toMatch(/min-width:\s*0/);
  });

  it("lets a wrapped action row expand the top bar vertically at every desktop width", () => {
    const topbar = rule(".desktop-shell__topbar");
    expect(topbar).toMatch(/height:\s*auto/);
    expect(topbar).toMatch(/min-height:\s*52px/);
    expect(topbar).toMatch(/flex:\s*0 0 auto/);
  });
});

describe("identity banner wraps inside the top bar (#5215)", () => {
  it("wraps the display name instead of clipping it with an ellipsis", () => {
    const user = rule(".shell-session-identity__user");
    expect(user).not.toMatch(/white-space:\s*nowrap/);
    expect(user).not.toMatch(/text-overflow:\s*ellipsis/);
    expect(user).toMatch(/overflow-wrap:\s*anywhere/);
  });

  it("lets the hint paragraph wrap rather than overflow the banner box", () => {
    const hint = rule(".shell-session-identity__hint");
    expect(hint).toMatch(/white-space:\s*normal/);
    expect(hint).toMatch(/overflow-wrap:\s*anywhere/);
  });
});

describe("Ask Barb drawer clears the measured top bar (#5215)", () => {
  it("declares a static default for the published top bar height", () => {
    // DesktopShell.tsx republishes the measured height on this same element; the
    // declared default keeps the var resolvable before layout and in jsdom.
    expect(rule(".desktop-shell")).toMatch(/--desktop-topbar-height:\s*52px/);
  });

  it("offsets the drawer by the published height instead of a fixed inset", () => {
    expect(barbCss).toMatch(/inset:\s*var\(--desktop-topbar-height\)/);
    expect(barbCss).not.toMatch(/inset:\s*52px/);
  });
});
