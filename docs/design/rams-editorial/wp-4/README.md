# Overview pilot · WP-4

These captures use the same synthetic healthy sample and fixed clock in both themes.
The desktop footer mask hides the address. This is a local integration preview with
main at `fc0cb66ab` and the WP-3 startup changes at `01d17ab49`.
The only difference between each pair is the Overview pilot.

| Width | Warm Stone                                                      | Graphite                                                              |
| ----- | --------------------------------------------------------------- | --------------------------------------------------------------------- |
| 1440  | [Before](1440-stone-before.png) · [After](1440-stone-after.png) | [Before](1440-graphite-before.png) · [After](1440-graphite-after.png) |
| 1280  | [Before](1280-stone-before.png) · [After](1280-stone-after.png) | [Before](1280-graphite-before.png) · [After](1280-graphite-after.png) |
| 1180  | [Before](1180-stone-before.png) · [After](1180-stone-after.png) | [Before](1180-graphite-before.png) · [After](1180-graphite-after.png) |
| 390   | [Before](390-stone-before.png) · [After](390-stone-after.png)   | [Before](390-graphite-before.png) · [After](390-graphite-after.png)   |

Desktop shows runner counts, queued runs and success rate. The phone uses the mobile
machine feed and retains all four machine counters and filter controls. The queue
link opens Work. Age measures the last successful core refresh. Queue and rate show
a dash if missing or stale. The mobile header ages the last good reading even
when a request hangs. Ask is in the navigation bar on both sides.

Run the project dev server and point `DASHBOARD_URL` at it. Use
`npm run test:e2e -- --project=chromium-desktop fleet-overview-metrics`
to check the grid, typography, keyboard-accessible link, stale state and geometry.

## No completed runs

With two queued runs and no completions, the rate is unavailable. If every completed run failed, the rate is 0% and carries an alert.
Both sides use the same preview as above. The before view uses the pilot header from `1b231b8ef` to reproduce the rate bug.

- Stone, 1280 px · [Before](empty-1280-stone-before.png) · [After](empty-1280-stone-after.png)
- Graphite, 1440 px · [Before](empty-1440-graphite-before.png) · [After](empty-1440-graphite-after.png)
- Graphite, 390 × 844 · [Identical before and after](empty-390-graphite.png). The phone shows machine counts.
