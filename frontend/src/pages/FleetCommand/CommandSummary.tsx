import { useEffect, useState } from "react";
import { useVisibilityInterval } from "../../hooks/useVisibilityInterval";
import { apiRequest } from "../../lib/api";
import { normalizeHostLanesPayload } from "../Fleet/hostLanes";
import { useResource, type Resource } from "./fleetApi";
import { ageBreach, ageLimit } from "./commandAge";
import type { FlowMetricsResponse } from "./types";
import "./commandSummary.css";

const loadLanes = (signal: AbortSignal) =>
  apiRequest<{ hosts?: unknown[] }>("/api/coordination/host-lanes", { signal });
const count = (n: number) => Number.isSafeInteger(n) && n >= 0;

function sampledAge(times: (string | undefined)[], now: number) {
  const oldest = Math.min(...times.map(t => Date.parse(t ?? "")));
  if (!Number.isFinite(oldest) || oldest > now) return "unknown";
  const minutes = Math.floor((now - oldest) / 60000);
  return (minutes === 0 ? "<1" : minutes) + "m ago";
}

export function CommandSummary({ flow }: { flow: Resource<FlowMetricsResponse> }) {
  const lanes = useResource(loadLanes, "command-hosts");
  const [now, setNow] = useState(Date.now);
  useVisibilityInterval(() => setNow(Date.now()), 30_000);
  const { hosts } = normalizeHostLanesPayload(lanes.data);
  const reporting = hosts.filter(host => host.online && !host.stale);
  const stale = hosts.filter(host => host.stale);
  const paused = reporting.length ? reporting.flatMap(host => host.repos).flatMap(repo => repo.lanes)
    .filter(lane => lane.status.toLowerCase() === "paused").length : null;
  const age = sampledAge(stale.map(host => host.sampledAt), now);
  const data = flow.data;
  const rows = data?.available === false ? [] : data?.repos ?? [];
  const rule = ageLimit(data);
  const affected = rows.map((row, i) => ({ row, i })).filter(({ row }) => ageBreach(row, rule));
  const complete = rows.length > 0 && data?.complete !== false &&
    rows.every(row => !row.error && count(row.open_pr_age?.count));
  const [lastReport, setLastReport] = useState<string>();
  useEffect(() => {
    if (complete && data?.generated_at) setLastReport(data.generated_at);
  }, [complete, data?.generated_at]);
  const pending = complete ? rows.reduce((total, row) => total + row.open_pr_age.count, 0) : null;
  const known = complete && rows.every(({ open_pr_age: a }) =>
    a.count === 0 || count(a.over_rule_hours) || (Number.isFinite(a.max_hours) && a.max_hours >= 0));
  const attention = known || affected.length ? affected.length : null;
  const breach = affected.length > 0;

  return (
    <section className="command-summary" aria-label="Command summary">
      <header>
        <h3>Review queue</h3>
        <button type="button" disabled={flow.loading || lanes.loading} onClick={() => {
          setNow(Date.now());
          flow.reload();
          lanes.reload();
        }}>Refresh summary</button>
      </header>
      <dl>
        <div data-breach={breach}><dt>Open PRs</dt><dd>{pending ?? "—"}</dd></div>
        <div><dt>Age limit</dt><dd>{rule}h</dd></div>
        <div><dt>Reporting hosts</dt><dd>{hosts.length ? reporting.length : "—"}</dd></div>
        <div><dt>Paused lanes</dt><dd>{paused ?? "—"}</dd></div>
      </dl>
      <div className="command-signals">
        <span className="command-pending" data-breach={breach && pending !== null}>Pending {pending ?? "unknown"}</span>
        <span data-state="paused">Paused {paused ?? "unknown"}</span>
        {lastReport && !flow.loading && (flow.error || flow.unavailable) &&
          <span data-state="stale">PRs stale · last sample {sampledAge([lastReport], now)}</span>}
        {stale.length > 0
          ? <span data-state="stale">Stale · {stale.length > 1 ? "oldest" : "last"} sample {age}</span>
          : <span>{hosts.length ? "Stale 0" : "Stale unknown"}</span>}
      </div>
      <div className="command-attention" data-breach={breach}>
        <strong role="status" aria-live="polite" aria-atomic="true" data-state="attention">
          Attention {attention ?? "unknown"}
        </strong>
        {breach && <span>Repositories with PRs over {rule}h</span>}
        {affected.map(({ row, i }) => <a key={row.repo} href={"#command-age-" + i}>Review {row.repo}</a>)}
        {!complete && !flow.loading && <span>{rows.length ? "Partial report" : "PR data unavailable"}</span>}
      </div>
    </section>
  );
}
