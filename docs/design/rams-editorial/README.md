# Runner Dashboard · Rams editorial baseline

[Roadmap #5232](https://github.com/D-sorganization/Runner_Dashboard/issues/5232) · WP-1

[Stone](dashboard-design-1440-light.png) · [Graphite](dashboard-design-1440-dark.png) · [Palette](palette-colors-1440.png) · [Palette in context](dashboard-with-palette-sheet-1440.png)

[Prototype archive](prototype.zip) contains the original Markdown specification and standalone
HTML from the design handoff. Keep them outside the application build. The four PNGs are
unaltered design references. Product names and example values in them are illustrative.

## Semantic usage

[Tokens](tokens.json) uses light and dark keys. Prefix each property with `--` for CSS.
Panel corrections take precedence over the prototype. The queued line uses `#975f39` on
Stone. Graphite amber uses `#161615` ink. Status colors differ by theme.

| Purpose                        | Pairing and behavior                                                                                                                                   |
| ------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Page, table, recessed controls | Use `bg`, `sf` and `plate` with `ink` or `ink2`. Reserve `ink3` text for canvas and card.                                                              |
| Structure                      | Use 1px `rule` dividers and 2px `ink` section headers. Only floating overlays take a shadow.                                                           |
| Keyboard and status            | Outline with `ink`. Pair solid or hollow dots with text. Use `ink3` or stronger for the hollow ring. Honor reduced motion.                             |
| Pending                        | Neutral `plate` with `ink` for counts above zero. Use `acc` with `acc-ink` only on breach. Name the failing condition.                                 |
| Stale and paused               | Show “Stale” with the last successful sample time in `acc-text`. Use neutral “Paused” for operator intent. Never infer pause from missing data.        |
| Operational status             | Pair `noc-*` with icon and label on canvas or card only. Keep these colors out of charts and off Stone plates.                                         |
| Chart                          | Draw on `bg`. Slate, moss and plum come first. Use ochre and terracotta only for fourth and fifth healthy series. Directly label dashed p95 or errors. |
| Geometry                       | Match solid ceiling, dashed available and square fills in legends. Use `ink` for labels. Grid lines and translucent fills are decorative.              |
| Cycle stages                   | Preserve stage IDs 1–7, with direct labels and seven values on keyboard focus or tap. Show missing samples as gaps. Measured zero stays zero.          |
| Updates                        | Announce a changed state or count once. Keep unchanged polls silent and reserve space for values with tabular numerals.                                |

## React inventory

Routes below use live component names. Fallbacks describe the target when a source is missing.
The prototype's seven-stage durations and six product KPIs have no one-to-one telemetry contract.

| Reference area  | Route and component                                          | Source and units                                                    | Missing data                                                                   |
| --------------- | ------------------------------------------------------------ | ------------------------------------------------------------------- | ------------------------------------------------------------------------------ |
| Header and KPIs | `/fleet` · OverviewPage → FleetStatusBanner                  | runners.status, busy, stats.queued (counts), stats.success_rate (%) | Fleet Unknown or dash. The current queued fallback conflates missing and zero. |
| Active streams  | `/fleet` · FleetHostLanesSection                             | hosts[].\_sampled_at (UTC), repos[].lanes[].status                  | No sample since hub start. Keep Unattributed visible.                          |
| Inventory       | `/fleet#machines` · FleetCapacityTiles, FleetMachinesSection | nodes[].system.cpu.percent and memory.percent (%)                   | Unknown when stale or missing                                                  |
| Phone           | `/fleet` · Fleet/Mobile, RunnerCard                          | nodes[].online (flag), system.uptime_seconds (s)                    | Capacity shows Unknown. Card bars currently default to zero.                   |
| Queue           | `/work` · Queue                                              | queued and in_progress runs (counts)                                | Loading or source error                                                        |
| Plots           | `/fleet/insights` · Analysis                                 | workflow timeseries, p50_queued and p95_queued (seconds)            | Keep null samples. Leave the seven-stage chart unpopulated until mapped.       |
| Inspector       | `/fleet/operations#deploy` · Operations                      | deployment/git-drift.is_drifted (flag)                              | Unknown deployment state                                                       |
| Attention       | `/staff/fleet-command` · FlowMetricsPanel                    | open_pr_age.max_hours (h), over_rule_hours (count)                  | Source unavailable                                                             |
| Triage          | `/work/remediation` · RemediationPRsSubTab                   | /api/prs (PR list)                                                  | Surface the fetch error                                                        |
| Staff drawer    | `/` · StaffConsole                                           | staff inbox counts (items)                                          | Distinguish unavailable from empty                                             |
| Preferences     | `/settings#theme` · ThemeSettings                            | runner-dashboard:theme-mode (local preference)                      | Follow system unless a saved theme applies                                     |

## Thresholds and fixtures

- OverviewPage marks telemetry stale at 60 seconds without success. Fleet capacity expires
  after 120 seconds and CLI inventory after 1,800 seconds (`fleetCapacity.ts`).
  Host lanes consume the backend stale flag and last sample independently.
- Capacity fallback warns at 75% peak CPU or RAM and reaches red at 90%.
  IO pressure uses 20% and 50%. With completed runs, `fleetAlerts.ts` warns below
  70% success and escalates below 40%.
- Dispatch policy defaults are 20 queued runs, 50 queued jobs or 600 seconds p95 wait
  (inclusive, `backend/dispatch_queue_delay.py`). Policy defaults to disabled and shadow
  mode. Respect effective configuration. These values alone do not signal a live breach.
  Fleet Command uses the server PR age rule, defaulting to over 72 hours.

## Reproduce

From the repository root with dependencies and Playwright Chromium installed, start
`npm run dev -- --host 127.0.0.1 --port 5173 --strictPort`. In a second terminal run

```sh
npm test -- --run frontend/src/design/ frontend/src/hooks/__tests__/useTheme.test.ts
DASHBOARD_URL=http://127.0.0.1:5173 npm run test:e2e -- --project=chromium-desktop rams-baseline
```

Playwright freezes the clock, intercepts API calls and captures the actual Fleet page
at 1440, 1280, 1180 and 390×844. Each case attaches a masked overview.png and checks
page width and serious or critical axe findings across the full document.
The healthy case checks focus in both themes and verifies stable desktop controls at the stale cutoff.
[WP-1 baseline](baseline/) and [WP-2 comparisons](wp-2/) use synthetic healthy fixtures.
Cases cover healthy, two queued, paused lane, 14-minute-old telemetry and a 30% success
rate with 95% CPU. Mobile currently renders capacity and runner status only. Pending
and paused therefore have the same phone rendering as healthy. The floating action
button can obscure a runner badge. Track those layout gaps in WP-6.
