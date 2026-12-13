# Personal Cells portal

`cells-portal` serves a separate, read-only **My work** application for a
small group of named users. The existing workstation viewer and manager
remain loopback applications. Never forward either one to a public host.

The portal exposes a sign-in shell at `/` and `/work`. Only authenticated
sessions can read tasks. The application has no admin, shell, raw file,
fleet inventory or write routes. A browser cannot choose an owner or supply
an upstream identity. Files in the web distribution must be public assets.

## Identity contract

Register one confidential Authentik application for the portal. The pilot
origin is `https://platform.cells.bitop.dev` and the exact callback is
`https://platform.cells.bitop.dev/auth/callback`. Use strict redirect matching. Leave
the route disabled until the application, identity mappings, private path
and release have passed review.

- Set a unique issuer for this provider. Discovery, authorization, token
  and JWKS endpoints must use HTTPS on the issuer's origin with no query
  or fragment. Discovery and token requests refuse redirects. Signing keys
  are loaded at startup and refreshed every five minutes. After 15 minutes
  without a successful refresh the portal refuses new logins. Overlap old
  and new keys during rotation. Restart after client secret changes.
- Enable authorization code, PKCE S256, client secret basic authentication
  and RS256 signing. The portal requests `openid profile`. Supply a stable
  `sub` and a signed `groups` array of strings in the **ID token**.
  Include the exact name `cells-users` only for users granted personal
  access. Admin and operator membership alone grants nothing.
- Set a short ID token lifetime. The portal verifies signature, issuer,
  the single client audience, authorized party when present, nonce, issue
  time, expiration and the access token hash when present. Keep clocks
  synchronized. See [OpenID Connect Core](https://openid.net/specs/openid-connect-core-1_0.html#IDTokenValidation)
  and the [openidconnect client](https://docs.rs/openidconnect/4.1.0/openidconnect/).
- Map each subject explicitly to a distinct provisioned controller principal
  of kind `user`, role `member` and quota zero. Each needs its own dedicated
  portal client identity for that owner and the matching private controller
  pins. Never reuse a personal workstation credential or administrator key.
  Register the member with the controller issuer and roster in a separate
  authorized rollout. Never reassign a member principal to a different
  account. The principal owns historical reports even after a login change.

## Configuration

The following example describes the server contract. It contains illustrative
hostnames, subject identifiers and filesystem paths. The JSON file must be
outside the web distribution, as must the client secret and member credentials.
Never place credential contents in Git, arguments or environment variables.

```json
{
  "origin": "https://platform.cells.bitop.dev",
  "issuer": "https://login.bitop.dev/application/o/cells/",
  "client_id": "example-client-id",
  "client_secret_file": "/run/secrets/portal/client-secret",
  "dist": "/srv/cells/dist",
  "listen": "127.0.0.1:7850",
  "members": [
    {
      "sub": "example-immutable-subject",
      "principal": "member-one",
      "dir": "/run/secrets/cells/member-one"
    }
  ]
}
```

Use a canonical HTTPS origin without a trailing slash. The issuer must match
the provider's discovery document exactly, including any trailing slash.
For an issuer using a private CA, an optional `issuer_ca_file` may reference
an absolute path to a single PEM CA certificate. It adds trust to the issuer
client only. The controller retains separate pinned hybrid mutual TLS.

The member directory contains `key.der`, `cert.der`, `ca.der`, `server.der`
and `rotation.json` in the private API client format. Mount it read-only,
accessible only to the portal account. Configure 1–32 members. The server
rejects duplicate subjects, principals or credential directories. It verifies
each member against `/v1/me` before listening and at sign-in. The
controller must bind `task_owner` to that principal on both identity and
task responses. The portal verifies this value before removing it from the
task response and sending the result to the browser.

## Build and verify

Run from this checkout with its sibling cells-core and UI prerequisites.
Use a fresh output directory so the workstation viewer keeps its own build.

```sh
cargo build --locked --release --bin cells-portal
npm run build -- --mode portal --outDir /absolute/new-portal-dist
cargo test --locked --bin cells-portal
./check
```

The Rust fixture exercises discovery, a signed authorization code flow, PKCE,
state, nonce, wrong issuer, invalid audience, signature tampering, denied
membership, replay, owner separation, session expiry and CSRF protection.
It generates its own temporary signing key. It never contacts a real issuer
or controller. The full check also covers the frontend using local fixtures.

A private launch after provisioning uses the matching distribution path in
the JSON configuration and the dedicated controller API IP and port.

```sh
CELLS_PORTAL_CONFIG=/run/config/portal.json \
CELLS_API_ADDRESS=192.0.2.10:7446 \
target/release/cells-portal
```

## Operating boundaries

- The HTTP listener defaults to `127.0.0.1:7850`. Place it behind an
  approved HTTPS terminator preserving the exact external Host, including
  any non-default port. Restrict ingress to that trusted path. Ignore
  forwarded identity headers. Protect the private hop and keep credentials
  and callback query strings out of access logs. The portal serves only
  `work.html` and regular build files under `assets/`. Mount the distribution
  read-only with no symlinks. `/healthz` reports process health. `/readyz`
  checks discovery freshness and probes one member's upstream identity,
  caching the probe for 15 seconds. It returns 204 or 503.
- Use one process and one replica. Login flows are browser-bound, single
  use and expire after five minutes. Opaque, host-only, Secure, HttpOnly,
  SameSite=Lax cookies identify in-memory sessions. Sessions expire by ID
  token expiration or 30 minutes, whichever comes first. Pending logins
  and active sessions each have a 512-entry cap. New login attempts can
  displace the oldest pending attempt. Active sessions stay intact. Apply ingress request
  limits, especially to login. A restart invalidates all sessions.
- `GET /api/session` returns a principal, session CSRF token and
  `admin: false`. Personal reads use `GET /api/tasks`, `GET /api/tasks/before/{cursor}`
  and `GET /api/tasks/{task_id}`. Search and counts apply to the current
  page. A direct link uses `/work#task/{task_id}`. Task IDs are 32 lowercase hex characters.
  The UI sends `X-Cells-CSRF` on reads to detect an account change in a
  different tab. Sign-out uses `POST /auth/logout` with a same-origin
  Origin header and the matching CSRF token. It revokes the portal session.
  A separate Authentik SSO session may still allow automatic sign-in.
- Authentik groups are checked at sign-in. Changes take effect at the next
  login. For urgent revocation, remove the mapping and restart the portal,
  or revoke the dedicated controller identity. Keep the existing private
  controller, worker links, object store and databases off public routes.

## Private Linux package

Release packaging is separate from the controller. From cells-web, use a
reviewed Linux amd64 release binary built with the sibling core checkout,
then stage into a fresh directory outside the repositories.

```sh
deploy/stage-portal.sh /absolute/linux/cells-portal /absolute/new-stage
docker build --platform linux/amd64 --network none --pull=false \
  --provenance=false --sbom=false -f deploy/portal.Dockerfile \
  -t bitop-cells-portal:local /absolute/new-stage
python3 -B deploy/test_portal_release.py
```

The runtime image contains only the portal, libraries, CA bundle and
personal assets under `/usr/share/cells-web/dist`. Run as UID/GID 10001,
read-only, with no Linux capabilities. The package test uses temporary
signing keys and Python cryptography 50.0.1.

After release approval, verify that the private registry image contains
the reviewed binary and assets. Record the exact digest reference under
`ghcr.io/ncecere/bitop-cells-portal`. Use `deploy/portal_release.py` with
`--stage`, `--image`, full Git revisions `--core` and `--web`, and a fresh
`--release` file. The offline signer uses `--sign-with` pointing to a
directory with mode 0600 Ed25519 and ML-DSA-65 DER key files named
`ed25519.key` and `ml-dsa-65.key` and a `public` directory containing
their corresponding .pub files. The verifier uses `--verify-with` pointing
to independently pinned public keys and the expected inputs. Both
signatures cover the platform, image digest, revisions, binary and asset
hashes with a portal-specific prefix. The tool makes no registry calls.
Check the image digest and extract the staged files independently before
verification. Never include signing material in the build context.
