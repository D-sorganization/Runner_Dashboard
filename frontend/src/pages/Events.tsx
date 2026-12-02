/**
 * Events page (issue #863) — the dedicated event-log + alarm-center tab.
 *
 * Composes the durable feed (useFleetEvents) with the AlarmPanel (current
 * system state + active alarms) and the virtualized EventLog (scrollable,
 * filterable history). Mounted both as its own nav tab and — via the smaller
 * `OverviewEventSection` — on the Fleet/Overview screen.
 */

import { AlarmPanel } from "../components/AlarmPanel";
import { EventLog } from "../primitives/EventLog";
import { useFleetEvents } from "../hooks/useFleetEvents";
import { isa18OperatorAlerts, type Isa18OperatorAlarm } from "../lib/isa18Alarms";
import type { FleetAlert } from "../lib/fleetAlerts";

export interface EventsTabProps {
  /**
   * Optional rollup alerts from the Overview (machines offline, watchdog, …)
   * so the AlarmPanel shows the *unified* model. When omitted, only the
   * event-derived alerts are shown.
   */
  rollupAlerts?: ReadonlyArray<FleetAlert>;
  /**
   * Tier-2 ISA-18.2 operator alarms (#4857). Caller-supplied exactly like
   * rollupAlerts; they never carry an agent wake. No shell passes them yet —
   * a live feed needs the hub read surface the follow-up for #4857 will add.
   */
  isa18Alarms?: ReadonlyArray<Isa18OperatorAlarm>;
  onNavigate?: (alertId: FleetAlert["id"]) => void;
}

/** Rollup alerts + mapped ISA-18.2 operator alarms, merged into one list. */
function panelAlerts(
  rollup: ReadonlyArray<FleetAlert>,
  isa18Alarms: ReadonlyArray<Isa18OperatorAlarm>,
): FleetAlert[] {
  return [...rollup, ...isa18OperatorAlerts(isa18Alarms)];
}

/** Merge rollup + event-derived alerts, de-duplicated by id (rollup wins). */
function unifyAlerts(
  rollup: ReadonlyArray<FleetAlert>,
  derived: ReadonlyArray<FleetAlert>,
): FleetAlert[] {
  const byId = new Map<string, FleetAlert>();
  for (const a of derived) byId.set(a.id, a);
  for (const a of rollup) byId.set(a.id, a);
  return Array.from(byId.values());
}

export function EventsTab({ rollupAlerts = [], isa18Alarms = [], onNavigate }: EventsTabProps) {
  const { events, alerts: derivedAlerts, error } = useFleetEvents();
  const alerts = unifyAlerts(panelAlerts(rollupAlerts, isa18Alarms), derivedAlerts);

  return (
    <div className="events-tab">
      <AlarmPanel alerts={alerts} onNavigate={onNavigate} />
      <div>
        <h2 className="events-tab__title">
          Event log
        </h2>
        {error ? (
          <p className="events-tab__degraded">
            Live updates degraded: {error}. Showing retained history.
          </p>
        ) : null}
        <EventLog events={events} height={520} />
      </div>
    </div>
  );
}

/**
 * Compact Overview section: the alarm panel + a shorter event log, for the
 * Fleet/Overview screen. Reuses the same feed hook (DRY) so it always matches
 * the dedicated tab.
 */
export function OverviewEventSection({
  rollupAlerts = [],
  isa18Alarms = [],
  onNavigate,
}: EventsTabProps) {
  const { events, alerts: derivedAlerts } = useFleetEvents();
  const alerts = unifyAlerts(panelAlerts(rollupAlerts, isa18Alarms), derivedAlerts);

  return (
    <div className="overview-event-section">
      <AlarmPanel alerts={alerts} onNavigate={onNavigate} />
      <EventLog events={events} height={280} />
    </div>
  );
}

export default EventsTab;
