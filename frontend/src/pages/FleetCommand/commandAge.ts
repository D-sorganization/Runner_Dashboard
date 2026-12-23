import type { FlowMetricsRepoRow, FlowMetricsResponse } from "./types";

export function ageLimit(data: FlowMetricsResponse | null) {
  const hours = data?.pr_age_rule_hours;
  return hours != null && Number.isFinite(hours) && hours > 0 ? hours : 72;
}

const count = (value: number) => Number.isSafeInteger(value) && value >= 0;

function reviewAge(row: FlowMetricsRepoRow, hours: number) {
  const age = row.open_pr_age;
  // `error` joins four reads. A failed open-PR read reports a zero count, so a
  // positive count beside an error is still a measurement.
  if (!age || !count(age.count) || (row.error && age.count === 0)) {
    return { pending: null, overdue: null, breach: null };
  }
  const { count: pending, over_rule_hours: overdue, max_hours: max } = age;
  // The server counts breaches before rounding the displayed maximum.
  if (count(overdue) && overdue <= pending) {
    return { pending, overdue, breach: overdue > 0 };
  }
  // Older reports can supply only the maximum. Never invent an overdue count.
  if (pending === 0 && overdue == null) return { pending, overdue: 0, breach: false };
  const hasMax = Number.isFinite(max) && max >= 0;
  const breach = overdue == null && hasMax ? max > hours : null;
  return { pending, overdue: null, breach };
}

export function reviewRows(data: FlowMetricsResponse | null) {
  if (data?.available === false || !Array.isArray(data?.repos)) return [];
  // Both the summary links and the table require a complete row identity.
  if (data.repos.some(row => typeof row?.repo !== "string" || !row.repo.trim() ||
    !row.pr_cycle_time || !row.weekly_issue_burn)) return [];
  const hours = ageLimit(data);
  return data.repos.map((row, i) => ({ row, i, ...reviewAge(row, hours) }));
}
