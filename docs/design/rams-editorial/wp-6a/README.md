# Phone navigation · WP-6a

Both sides use the same synthetic Fleet sample and a fixed clock. The integration
preview includes the Stone and Graphite themes, mobile status indicators,
Overview pilot and desktop rail. The desktop footer is masked.

| View      | Warm Stone                                                                  | Graphite                                                                  |
| --------- | --------------------------------------------------------------------------- | ------------------------------------------------------------------------- |
| 390 × 844 | [Before](390-light-before.png) · [After](390-light-after.png)               | [Before](390-dark-before.png) · [After](390-dark-after.png)               |
| More      | [Before](390-light-drawer-before.png) · [After](390-light-drawer-after.png) | [Before](390-dark-drawer-before.png) · [After](390-dark-drawer-after.png) |
| 1180      | [Before](1180-light-before.png) · [After](1180-light-after.png)             | [Before](1180-dark-before.png) · [After](1180-dark-after.png)             |
| 1280      | [Before](1280-light-before.png) · [After](1280-light-after.png)             | [Before](1280-dark-before.png) · [After](1280-dark-after.png)             |
| 1440      | [Before](1440-light-before.png) · [After](1440-light-after.png)             | [Before](1440-dark-before.png) · [After](1440-dark-after.png)             |

Work opens the queue directly. Ask opens the composer and the speech bubble
opens Barb. More locks the background and returns focus on close. The CPU
reading stays visible at the bottom of the phone. Run the interaction test with
`npm run test:e2e -- --project=chromium-iphone-12 mobile-bar.spec.ts`.

## Isolated change on main

These comparisons use only this branch against its base. The production build
keeps all six desktop captures identical to the baseline.

| Width | Baseline                                   | Phone bar branch                         |
| ----- | ------------------------------------------ | ---------------------------------------- |
| 390   | [Before](390-light-standalone-before.png)  | [After](390-light-standalone-after.png)  |
| 1280  | [Before](1280-light-standalone-before.png) | [After](1280-light-standalone-after.png) |
| 1440  | [Before](1440-light-standalone-before.png) | [After](1440-light-standalone-after.png) |
