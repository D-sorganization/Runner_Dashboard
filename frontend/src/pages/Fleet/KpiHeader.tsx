import "./overviewMetrics.css";

export interface KpiHeaderProps {
  total: number;
  online: number;
  busy: number;
  offline: number;
  /** Legacy single gate; the per-source flags below win when they are set. */
  ready?: boolean;
  /** The `/api/runners` sample answered, so runner counts are real (#5297). */
  runnersReady?: boolean;
  /** The `/api/stats` sample answered, so queue and rate are real (#5297). */
  statsReady?: boolean;
  stats?: Record<string, unknown>;
  ageMinutes?: number;
  stale?: boolean;
}

export function KpiHeader({
  total, online, busy, offline, ready = true, runnersReady, statsReady, stats, ageMinutes, stale,
}: KpiHeaderProps) {
  const runnersAnswered = runnersReady ?? ready;
  const statsAnswered = statsReady ?? ready;
  const queued = stats?.queued ?? stats?.queued_count;
  const count = statsAnswered && !stale && !stats?.stale && typeof queued === "number" &&
    Number.isSafeInteger(queued) && queued >= 0 ? queued : null;
  const rate = stats?.success_rate;
  const completed = stats?.runs_completed;
  const sampled = typeof completed === "number" && Number.isSafeInteger(completed) && completed > 0;
  // /api/stats returns 0 for empty windows. Older rate-only payloads omit the denominator.
  const percent = statsAnswered && !stale && !stats?.stale && (completed === undefined || sampled) &&
    typeof rate === "number" && rate >= 0 && rate <= 100
    ? rate : null;
  const metrics: [string, number | string | null, boolean?, boolean?][] = [
    ["Total", total, false, runnersAnswered],
    ["Online", online, false, runnersAnswered],
    ["Busy", busy, false, runnersAnswered],
    ["Offline", offline, offline > 0, runnersAnswered],
  ];
  if (stats) {
    metrics.push(["Queued", count, false, statsAnswered], ["Success Rate", percent === null ? null : percent + "%",
      percent !== null && percent < 70 && sampled, statsAnswered]);
  }
  const age = ageMinutes == null ? "Unavailable" : ageMinutes === 0 ? (stale ? "<1m" : "Just now") : ageMinutes + "m";
  return (
    <div className="fleet-metrics" role="region" aria-label="Fleet summary">
      <div className="fleet-readouts">
        <h1>{stats ? "Overview" : "Machines"}</h1>
        <a href="/work" aria-live="polite" aria-atomic="true">
          <span>Action queue</span>{" "}<u>
          {stats ? (count === null ? "Unavailable" : count + " queued") : "View queue"}</u>
        </a>
        <div data-alert={stale}>
          <span>Updated</span>
          {stale ? "Stale · " + age : age}
        </div>
      </div>
      <dl>
        {metrics.map(([label, value, alert, answered]) => (
          <div key={label} data-alert={answered && !!alert}>
            <dt>{label}</dt>
            <dd>{answered ? value ?? "—" : "—"}</dd>
          </div>
        ))}
      </dl>
    </div>
  );
}
