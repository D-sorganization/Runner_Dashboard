/**
 * Operator-facing ISA-18.2 alarms (#4857). Tier-2 only: no agent wake.
 * AlarmPanel renders the FleetAlert this returns.
 */
import { alertContentHash, type FleetAlert } from "./fleetAlerts";

export interface Isa18OperatorAlarm {
  incidentId: string;
  repo: string;
  kind: string;
  detail: string;
}

export function isa18OperatorAlerts(alarms: readonly Isa18OperatorAlarm[]): FleetAlert[] {
  if (alarms.length === 0) return [];
  const title =
    alarms.length === 1
      ? `ISA-18.2 ${alarms[0].kind.replace(/_/g, " ")}`
      : `${alarms.length} ISA-18.2 operator alarms`;
  const detail = alarms.map((alarm) => `${alarm.repo} ${alarm.kind}: ${alarm.detail}`).join("; ");
  // Contextually typed: the id must exist in the AlertId union — no cast.
  const base: Omit<FleetAlert, "contentHash"> = {
    id: "isa18-operator",
    level: "warning",
    title,
    detail,
  };
  return [{ ...base, contentHash: alertContentHash(base) }];
}
