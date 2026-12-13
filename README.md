# Bitop Cells console

Single-user, **loopback-only viewer** for the private management API. React,
TypeScript, TanStack Query and Zod run in the browser. Rust/Axum serves
the Vite build and makes narrowly scoped reads over pinned, hybrid TLS 1.3.
Keep cells-core checked out next to this repository.

## Run on a trusted workstation

Use Node 22.12+ and npm 11, a current Rust toolchain, and a viewer directory
provisioned by the offline issuer. Do not use operator credentials. Keep
ca.der, cert.der, key.der, server.der and rotation.json outside this tree.

```sh
npm ci --ignore-scripts
npm test
npm run build
cargo test --locked
cargo clippy --locked --all-targets -- -D warnings
CELLS_VIEWER_DIR=/absolute/path/to/api-viewer \
CELLS_API_ADDRESS=192.0.2.10:7446 cargo run --locked
```

Replace the example IP with the routed private API address. Open
http://127.0.0.1:7840 (exact Host required). Rebuild after UI changes;
reload the page to pick up new assets.

The server requires a viewer role on startup. It accepts no browser-supplied
upstream address or identity. It exposes only viewer info, overview and
per-Cell metrics. No external font, script or image services are needed.
Local processes on the same system can read this information; the Host and
browser checks are not user authentication. **Do not port-forward, reverse
proxy or publish this preview.** Shared access requires per-user identity
and authorization first.

## What the console shows

- Available capacity across accepting hosts vs. the configured pool, not
  CPU utilization. Individual cards show unreserved resources and admission
  state separately. Incomplete inventory is not an empty result.
- The sidebar groups reporting hosts by region, zone and pool. Select a
  resource to open a tab. The bottom task drawer shows the most recent
  20 operation summaries; its expanded state is saved locally.
- Inventory refreshes every ten seconds in a foreground tab. The overview
  plots up to 15 minutes of CPU and memory reservations sampled in this
  tab, including host overhead. There is no invented history on reload.
  Running Cell metrics refresh every five seconds. CPU time is cumulative.
- Press Cmd/Ctrl+K to jump to a resource. Use Plan Cell to check a size
  against the latest snapshot and copy a CLI command. Nothing is provisioned
  until an operator actually runs it. No background writes or automatic
  retries of lifecycle operations.
