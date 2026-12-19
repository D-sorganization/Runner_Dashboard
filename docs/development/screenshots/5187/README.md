# PR #5187 Barb banner visual verification

Chromium/Playwright captures (`barb-<state>-<width>.png`) of the real
`BarbAuthorityBanner` component with the app `index.css` design tokens,
rendered in a temporary harness page (not committed) at desktop
1280x800 and phone 390x844:

- `healthy`: no banner (`role="alert"` count 0)
- `degraded`: banner shown
- `unavailable`: banner shown with the 503 error text

No horizontal overflow (`scrollWidth > clientWidth` was false) at
either width in any state. No hostnames or tailnet IPs are present.
