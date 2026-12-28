import React from "react";
import { Tooltip } from "../primitives/Tooltip";
import { useAppUpdateAvailable } from "../hooks/useAppUpdateAvailable";

export function AppUpdateBadge({
  variant = "desktop",
  onReload = () => window.location.reload(),
}: { variant?: "desktop" | "drawer"; onReload?: () => void }): React.ReactElement | null {
  if (!useAppUpdateAvailable()) return null;
  const isDrawer = variant === "drawer";
  const button = (
    <button
      type="button"
      className={isDrawer ? "mobile-shell__drawer-item shell-update-badge shell-update-badge--drawer" : "shell-action shell-update-badge"}
      data-testid="app-update-badge"
      aria-label="Reload to apply dashboard update"
      onClick={onReload}
    >
      <span className="shell-update-dot" aria-hidden="true" />
      <span className={isDrawer ? undefined : "shell-action__label"}>
        {isDrawer ? "Update ready — Reload" : "Update ready"}
      </span>
    </button>
  );
  return isDrawer ? button : <Tooltip content="A newer dashboard version is ready. Click to reload." placement="bottom">{button}</Tooltip>;
}
