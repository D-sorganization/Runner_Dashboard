/**
 * SettingsPage — the consolidated Settings area (#1338, SC-G6 owner decisions).
 *
 * One page with anchored sections instead of one nav tab per setting. Each
 * section is addressable as `/settings#<id>`; the retired per-tab routes
 * redirect to those anchors (see `routing.ts`). Section content supplies its
 * own heading, so the wrapper only names the region and anchors it.
 */
import React, { Suspense, useEffect } from "react";
import "./settings.css";
import { ThemeSettings } from "../../components/ThemeSettings";
import { VaultPanel } from "../../components/VaultPanel";
import { useBreakpoint } from "../../hooks/useBreakpoint";
import { SkeletonCard } from "../../primitives/Skeleton";
import { CredentialsMobile } from "../Credentials";
import { CredentialsPage } from "../CredentialsPage";
import { LinearSetup } from "../LinearSetup";
import { LocalAppsPage } from "../LocalApps";
import { PrincipalsTab } from "../Principals";
import PushSettings from "../PushSettings";

const LazyHostSettingsPanel = React.lazy(() =>
  import("./HostSettingsPanel").then(({ HostSettingsPanel }) => ({ default: HostSettingsPanel })),
);

export interface SettingsSection {
  id: string;
  title: string;
  render: (isMobile: boolean) => React.ReactNode;
}

/** Sections in display order. Ids are the URL anchors. */
const SETTINGS_SECTIONS: readonly SettingsSection[] = [
  {
    id: "credentials",
    title: "Credentials",
    // Small screens keep the dedicated mobile credentials view.
    render: (isMobile) => (isMobile ? <CredentialsMobile /> : <CredentialsPage />),
  },
  { id: "linear-setup", title: "Linear Setup", render: () => <LinearSetup /> },
  { id: "notifications", title: "Notifications", render: () => <PushSettings /> },
  { id: "principals", title: "Principals", render: () => <PrincipalsTab /> },
  { id: "theme", title: "Theme", render: () => <ThemeSettings /> },
  { id: "local-tools", title: "Local Tools", render: () => <LocalAppsPage /> },
  { id: "vault", title: "Secure Vault", render: () => <VaultPanel /> },
  { id: "host-settings", title: "Host settings", render: () => (
    <Suspense fallback={<SkeletonCard />}>
      <LazyHostSettingsPanel />
    </Suspense>
  ) },
];

function scrollToHash(): void {
  if (typeof window === "undefined" || typeof document === "undefined") return;
  const target = window.location.hash.replace(/^#/, "");
  if (!target) return;
  const reduced = window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches;
  document.getElementById(target)?.scrollIntoView({ behavior: reduced ? "instant" : "smooth" });
}

export function SettingsPage(): React.ReactElement {
  const breakpoint = useBreakpoint();
  const isMobile = breakpoint !== "lg" && breakpoint !== "xl";

  useEffect(() => {
    scrollToHash();
    window.addEventListener("hashchange", scrollToHash);
    return () => window.removeEventListener("hashchange", scrollToHash);
  }, []);

  return (
    <div className="settings-page">
      <nav
        aria-label="Settings sections"
        style={{ display: "flex", flexWrap: "wrap", gap: "0.75rem", marginBottom: "1rem" }}
      >
        {SETTINGS_SECTIONS.map((section) => (
          <a
            key={section.id}
            href={`#${section.id}`}
            style={{ color: "var(--text-link, #58a6ff)", fontSize: "0.875rem" }}
            title={`Jump to ${section.title} settings`}
            aria-label={`Jump to ${section.title} settings`}
          >
            {section.title}
          </a>
        ))}
      </nav>
      {SETTINGS_SECTIONS.map((section) => (
        <section
          key={section.id}
          id={section.id}
          aria-label={section.title}
          style={{ marginBottom: "1.5rem" }}
        >
          {section.render(isMobile)}
        </section>
      ))}
    </div>
  );
}

export default SettingsPage;
