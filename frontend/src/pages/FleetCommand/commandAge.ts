import type { FlowMetricsRepoRow, FlowMetricsResponse } from "./types";

export function ageLimit(data: FlowMetricsResponse | null) {
  const hours = data?.pr_age_rule_hours;
  return hours != null && Number.isFinite(hours) && hours > 0 ? hours : 72;
}

export function ageBreach(row: FlowMetricsRepoRow, hours: number) {
  const age = row.open_pr_age;
  return !row.error && !!age && age.count > 0 && (age.over_rule_hours > 0 || age.max_hours > hours);
}
