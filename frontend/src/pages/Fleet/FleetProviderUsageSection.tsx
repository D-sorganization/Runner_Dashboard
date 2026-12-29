import React, { useMemo } from "react";
import { Badge } from "../../primitives/Badge";
import {
  formatObservedSummary,
  formatPercent,
  formatScopeSummary,
  limitTone,
  normalizeProviderUsagePayload,
  type ProviderUsageRow,
} from "./providerUsage";
import "./providerUsage.css";

/**
 * Fleet Home 7-provider usage rows (#5222 slice 11, backed by #5221).
 *
 * Renders GET /api/usage independently of other Overview sources. Unknown plan
 * limits, unknown resets and unreadable run ledgers are explicitly labelled.
 */

export interface FleetProviderUsageSectionProps {
  payload: unknown;
  loading?: boolean;
  error?: string | null;
  onRetry?: () => void;
}

function meterFillClass(usedPercent: number): string {
  const tone = limitTone(usedPercent);
  if (tone === "danger") return "fleet-provider-usage__fill fleet-provider-usage__fill--danger";
  if (tone === "warning") return "fleet-provider-usage__fill fleet-provider-usage__fill--warning";
  return "fleet-provider-usage__fill";
}

function ProviderRow({ row }: { row: ProviderUsageRow }) {
  const width = row.usedPercent === null ? 0 : Math.min(100, Math.max(0, row.usedPercent));
  return (
    <div data-testid={`provider-usage-row-${row.provider}`} className="fleet-provider-usage__row">
      <div className="fleet-provider-usage__identity">
        <span className="fleet-provider-usage__name">{row.label}</span>
        <Badge size="sm" tone="neutral">{row.billing}</Badge>
      </div>
      <div className="fleet-provider-usage__meter-cell">
        {row.usedPercent !== null ? (
          <>
            <div className="fleet-provider-usage__meter-top">
              <span className="fleet-provider-usage__pct">{formatPercent(row.usedPercent)}</span>
              <span className="fleet-provider-usage__meta">Limit: {row.limitLabel}</span>
            </div>
            <div
              role="progressbar"
              aria-label={`${row.label} usage`}
              aria-valuemin={0}
              aria-valuemax={100}
              aria-valuenow={row.usedPercent}
              className="fleet-provider-usage__track"
            >
              <div className={meterFillClass(row.usedPercent)} style={{ width: `${width}%` }} />
            </div>
          </>
        ) : (
          <div className="fleet-provider-usage__meter-top">
            <Badge size="sm" tone="neutral">Limit: {row.limitLabel}</Badge>
          </div>
        )}
      </div>
      <div className="fleet-provider-usage__meta">{formatObservedSummary(row.observed)}</div>
      <div className="fleet-provider-usage__meta">Reset: {row.resetLabel}</div>
    </div>
  );
}

export function FleetProviderUsageSection({
  payload,
  loading = false,
  error = null,
  onRetry,
}: FleetProviderUsageSectionProps): React.ReactElement {
  const data = useMemo(() => normalizeProviderUsagePayload(payload), [payload]);
  const pending = loading && data.providers.length === 0;

  return (
    <div role="region" aria-label="Provider Usage" className="section section--stacked fleet-provider-usage">
      <div className="fleet-provider-usage__header">
        <h2 className="fleet-provider-usage__title">Provider Usage ({data.providers.length})</h2>
        <span className="fleet-provider-usage__subtitle">{formatScopeSummary(data.scope)}</span>
      </div>
      {error ? (
        <div role="alert" className="fleet-provider-usage__alert">
          <span>Failed to load provider usage: {error}</span>
          {onRetry ? (
            <button type="button" onClick={onRetry} aria-label="Retry" className="btn btn--small">
              Retry
            </button>
          ) : null}
        </div>
      ) : null}
      {pending ? (
        <div className="fleet-provider-usage__empty">Loading provider usage…</div>
      ) : data.providers.length === 0 ? (
        <div className="fleet-provider-usage__empty">No provider usage data reported</div>
      ) : (
        <div className="fleet-provider-usage__list">
          {data.providers.map((row) => (
            <ProviderRow key={row.provider} row={row} />
          ))}
        </div>
      )}
    </div>
  );
}

export default FleetProviderUsageSection;
