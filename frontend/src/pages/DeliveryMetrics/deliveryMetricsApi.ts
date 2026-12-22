export interface DimensionBucket {
  key: string;
  prs: number;
  merged: number;
  median_ci_rounds: number | null;
}

export interface HourlyDelivery {
  hourly_buckets?: {
    hour_start: string;
    merges: number;
    median_cycle_seconds: number | null;
    stage_seconds?: Record<number, number | null>;
  }[];
  hourly_repos?: Record<string, Record<string, number>>;
}

export interface DeliveryMetricsSummary extends HourlyDelivery {
  since: string;
  until: string;
  repo_full: string | null;
  summary: {
    prs: number;
    merged: number;
    median_ci_rounds: number | null;
  };
  weekly_trends: { week_start: string; prs: number; merged: number; median_ci_rounds: number | null }[];
  groupings: {
    by_role: DimensionBucket[];
    by_agent: DimensionBucket[];
    by_model: DimensionBucket[];
  };
  pr_drill_down: PrRollupRow[];
}

export interface PrRollupRow {
  repo_full: string;
  number: number;
  html_url: string;
  ci_rounds_to_green: number | null;
  lead_time_seconds: number | null;
  ci_wait_seconds: number | null;
  rework_seconds?: number | null;
  role: string | null;
  agent: string | null;
  model: string | null;
  churn_flags: string[];
}

export interface WorkflowRunDrillDown {
  workflow_run_id: number;
  repo_full: string;
  html_url: string;
  jobs: {
    check_run_id: number;
    name: string;
    status: string;
    conclusion: string | null;
    details_url: string;
  }[];
}

export interface PullDrillDown {
  pull: { repo_full: string; number: number; title: string; author_login: string; html_url: string };
  check_runs: { name: string; status: string; conclusion: string | null; details_url: string }[];
  workflow_runs: WorkflowRunDrillDown[];
}

const XHR = { "X-Requested-With": "XMLHttpRequest" };

export function formatDuration(seconds: number | null | undefined): string {
  if (seconds == null) return "—";
  if (seconds < 60) return `${Math.round(seconds)}s`;
  if (seconds < 3600) return `${(seconds / 60).toFixed(1)}m`;
  return `${(seconds / 3600).toFixed(1)}h`;
}

function assertSummary(value: unknown): DeliveryMetricsSummary {
  const v = value as DeliveryMetricsSummary;
  if (
    !v?.summary ||
    !Array.isArray(v.weekly_trends) ||
    !Array.isArray(v.pr_drill_down) ||
    !v.groupings?.by_role
  ) {
    throw new Error("Invalid delivery metrics response");
  }
  return v;
}

export async function fetchMetricsSummary(repoFull: string | null): Promise<DeliveryMetricsSummary> {
  const path = "/api/v1/metrics/summary";
  const qs = repoFull ? "repo_full=" + encodeURIComponent(repoFull) : "";
  const response = await fetch(qs ? path + "?" + qs : path, { headers: XHR });
  if (response.status === 404) {
    const err = new Error("Delivery metrics are disabled on this node");
    (err as Error & { code?: string }).code = "disabled";
    throw err;
  }
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return assertSummary(await response.json());
}

export async function fetchPullDrillDown(repoFull: string, number: number): Promise<PullDrillDown> {
  const params = new URLSearchParams({ repo_full: repoFull, number: String(number) });
  const response = await fetch("/api/v1/metrics/pull?" + params.toString(), { headers: XHR });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  const body = (await response.json()) as PullDrillDown;
  if (!body?.pull || !Array.isArray(body.check_runs) || !Array.isArray(body.workflow_runs)) {
    throw new Error("Invalid pull drill-down response");
  }
  return body;
}

export function uniqueRepos(rows: PrRollupRow[]): string[] {
  return [...new Set(rows.map((r) => r.repo_full))].sort();
}

export function uniqueField(rows: PrRollupRow[], field: "role" | "agent" | "model"): string[] {
  const values = rows.map((r) => r[field]).filter((v): v is string => Boolean(v));
  return [...new Set(values)].sort();
}
