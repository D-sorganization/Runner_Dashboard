// Synthetic values only. Keep each non-nominal scenario independent.
export function overviewResponses(
  state: "healthy" | "pending" | "stale" | "paused" | "breach",
): Record<string, unknown> {
  const stale = state === "stale";
  const passed = state === "breach" ? 3 : 10;
  const timestamp = stale ? "2026-01-01T11:46:00Z" : "2026-01-01T11:59:55Z";
  const system = {
    timestamp,
    cpu: { percent: state === "breach" ? 95 : 23 },
    memory: { percent: 45 },
    uptime_seconds: 7200,
  };
  const lane = {
    agent: "Example lane",
    session: "A",
    status: state === "paused" ? "Paused" : "Running",
  };
  return {
    "/api/events": { events: [] },
    "/api/runners": [{ id: 1, name: "Example", status: "online", busy: false }],
    "/api/stats": {
      queued: state === "pending" ? 2 : 0,
      runs_completed: 10,
      runs_success: passed,
      success_rate: passed * 10,
    },
    "/api/fleet/nodes": { nodes: [{ name: "Sample", online: true, system }] },
    "/api/coordination/host-lanes": {
      hosts: [
        {
          host: "Sample",
          online: !stale,
          stale,
          _sampled_at: timestamp,
          repos: [{ repo: "Example", lanes: [lane] }],
        },
      ],
    },
  };
}
