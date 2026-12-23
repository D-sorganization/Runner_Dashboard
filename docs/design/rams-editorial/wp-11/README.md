# Machine inventory

The same synthetic sample and fixed clock are used throughout. The phone link
previously opened the general Fleet view. The sidebar footer is masked.

| Width | Warm Stone                                                      | Graphite                                                      |
| ----- | --------------------------------------------------------------- | ------------------------------------------------------------- |
| 390   | [Before](390-light-before.png) · [After](390-light-after.png)   | [Before](390-dark-before.png) · [After](390-dark-after.png)   |
| 1180  | [Before](1180-light-before.png) · [After](1180-light-after.png) | [Before](1180-dark-before.png) · [After](1180-dark-after.png) |
| 1280  | [Before](1280-light-before.png) · [After](1280-light-after.png) | [Before](1280-dark-before.png) · [After](1280-dark-after.png) |
| 1440  | [Before](1440-light-before.png) · [After](1440-light-after.png) | [Before](1440-dark-before.png) · [After](1440-dark-after.png) |

Run `npm run test:e2e -- --project=chromium-desktop machine-inventory.spec.ts`
to exercise expansion, menus, phone navigation and the 760px breakpoint.
