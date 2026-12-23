import { useCallback, useState } from "react";
import "./triage.css";
import { Badge } from "../../primitives/Badge";
import { BottomSheet } from "../../primitives/BottomSheet";
import { TouchButton } from "../../primitives/TouchButton";
import type { ProviderRegistry } from "../../lib/useProviderRegistry";
import { providerSortIndex } from "../../lib/remediationProviders";
import type { AgentProvider, ProviderAvailability } from "./mobileTypes";
import { getProviderLabel } from "./mobileTypes";

interface ActionSheetProps {
  isOpen: boolean;
  onClose: () => void;
  itemTitle: string;
  itemHtmlUrl: string;
  recommendedProviderId: string;
  providers: Record<string, AgentProvider>;
  availability: Record<string, ProviderAvailability>;
  registry: ProviderRegistry | null;
  onDispatch: (providerId: string) => void;
  dispatching: boolean;
}

export function ActionSheet({
  isOpen,
  onClose,
  itemTitle,
  itemHtmlUrl,
  recommendedProviderId,
  providers,
  availability,
  registry,
  onDispatch,
  dispatching,
}: ActionSheetProps) {
  const [showAgentPicker, setShowAgentPicker] = useState(false);

  const handleOpenDesktop = useCallback(() => {
    window.open(itemHtmlUrl, "_blank", "noopener,noreferrer");
    onClose();
  }, [itemHtmlUrl, onClose]);

  const sortedProviders = Object.entries(providers)
    .filter(
      ([id]) => !registry || registry.byDashboardId(id)?.enabled !== false,
    )
    .map(([id, p]) => ({
      id,
      label: p.label ?? id,
      available: availability[id]?.available ?? false,
    }))
    .sort((a, b) => {
      if (a.available !== b.available) return a.available ? -1 : 1;
      const ai = providerSortIndex(registry, a.id);
      const bi = providerSortIndex(registry, b.id);
      if (ai !== -1 && bi !== -1) return ai - bi;
      if (ai !== -1) return -1;
      if (bi !== -1) return 1;
      return a.label.localeCompare(b.label);
    });

  return (
    <>
      <BottomSheet
        isOpen={isOpen && !showAgentPicker}
        onClose={onClose}
        title={itemTitle}
      >
        <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
          <TouchButton
            aria-label={`Fix this failed run with ${getProviderLabel(providers, recommendedProviderId)}`}
            data-testid="fix-failed-run"
            data-recommended={Boolean(availability[recommendedProviderId]?.available)}
            disabled={
              dispatching || !availability[recommendedProviderId]?.available
            }
            onClick={() => onDispatch(recommendedProviderId)}
            variant="primary"
            style={{ width: "100%", minHeight: 48, fontSize: 15 }}
          >
            {dispatching
              ? "Fixing failed run..."
              : `Fix this failed run (${getProviderLabel(providers, recommendedProviderId)})`}
            {!dispatching && availability[recommendedProviderId]?.available && <small>RECOMMENDED</small>}
          </TouchButton>

          <TouchButton
            aria-label="Pick a different agent"
            disabled={dispatching}
            onClick={() => setShowAgentPicker(true)}
            variant="default"
            style={{ width: "100%", minHeight: 48 }}
          >
            Pick agent...
          </TouchButton>

          <TouchButton
            aria-label="Open on desktop in new tab"
            onClick={handleOpenDesktop}
            variant="default"
            style={{ width: "100%", minHeight: 48 }}
          >
            Open on desktop
          </TouchButton>
        </div>
      </BottomSheet>

      <BottomSheet
        isOpen={isOpen && showAgentPicker}
        onClose={() => setShowAgentPicker(false)}
        title="Pick agent"
      >
        <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
          {sortedProviders.map(({ id, label, available }) => (
            <TouchButton
              key={id}
              aria-label={`Dispatch ${label}`}
              disabled={dispatching || !available}
              onClick={() => {
                setShowAgentPicker(false);
                onDispatch(id);
              }}
              variant={id === recommendedProviderId ? "primary" : "default"}
              style={{
                width: "100%",
                minHeight: 44,
                display: "flex",
                justifyContent: "space-between",
                alignItems: "center",
              }}
            >
              <span>{label}</span>
              <Badge tone={available ? "success" : "danger"} size="sm">
                {available ? "Ready" : "Unavailable"}
              </Badge>
            </TouchButton>
          ))}
        </div>
      </BottomSheet>
    </>
  );
}
