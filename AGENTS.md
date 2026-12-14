# Console

Trace role and session checks from the Rust routes through `ui/session.ts` to the UI. Verify incomplete inventory, uncertain replies and narrow layouts for management changes.

Keep `cells-core` beside this checkout. Use Node 22, `npm ci --ignore-scripts` and Python Playwright with Chromium. Use `./check fast` while iterating and `./check` before handoff.

Use intercepted responses for UI tests. See the README for `./check stack` with disposable clients and a local database. Keep the viewer read-only and preserve the compact admin layout.
