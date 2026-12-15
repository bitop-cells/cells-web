# Cells portal

`cells-portal` serves a separate, read-only **My work** application for a
small group of named users. The existing workstation viewer and manager
remain loopback applications. Never forward either one to a public host.

The portal exposes a sign-in shell at `/` and `/work`. Only authenticated
sessions can read tasks. By default the portal registers no administration
routes. An explicit fleet mapping enables the separate Administration
workspace. In standard builds neither workspace accepts guest commands
or raw file requests. A browser cannot choose an owner or supply
an upstream identity. Files in the web distribution must be public assets.

**My work** opens on Overview. The map groups assigned Cells by agent.
Lines show ownership. Cells supports search and Agents shows quota usage,
including reservations without a confirmed sandbox assignment. Members
can see recent power state, generation and lease expiry. When a sample
is missing or stale, copy the Cell ID and ask the agent for `sandbox_status`.
The browser reads GET /api/workspace with the member session and CSRF
header. The portal calls GET /v1/workspace/observed with the member identity.
Deploy the controller first. Roll back the portal first. No host, guest
output or command access is included.
The portal checks the owner and session again before sending the result.
The view hides assignments if refreshing fails or data ages past 35 seconds.
Administration has a separate fleet overview, inventory and activity log.

**Agents** also reads `GET /api/workspace` with `X-Cells-View: streams`
and the same member session and CSRF protection. The gateway must pass
this header through unchanged. Omitting it selects the original inventory.
The portal rejects other values and duplicate headers. Both views use
`Cache-Control: no-store` and `Vary: x-cells-view`.
The upstream uses the member credential and the fixed `GET /v1/workspace/streams` path. Each project
shows a receipt, revision, expiry and total across its rules. A confirmed
receipt can have an unknown count. A zero is an observed idle project.
Neither grant controls nor endpoint details are exposed. Upgrade the
controller before the portal and roll back in reverse order. A missing
stream reading does not affect the inventory. No additional OIDC scope,
provider integration or runner permission is needed.

**Rollout order** matters. Deploy the controller first with the old roster.
Verify the member endpoint, then link only reviewed dedicated runners with
no task grant using `compute_owner`. Check the mapping before deploying
the portal. The existing exact workspace GET path serves both views.
Keep subpaths and controller endpoints off the public gateway.
An older upstream's refusal leaves compute unavailable and tasks accessible.
An owner mismatch closes the browser workspace. To roll back stream
visibility, revert the portal before the controller. Keep the inventory
route in place. Only when removing the entire member workspace should
you withdraw that route and remove the roster mapping before switching
to a controller that predates `compute_owner`.

**Tasks** groups the current page by what needs attention, what is in
progress and what finished. Choose a project in the sidebar or the phone
picker. By default search, project names and counts use the current page.
Filters persist while paging and reset on reload. Submission time includes
queueing. A successful result can still need attention if cleanup is uncertain.

**Search history** starts at the newest page and reads up to five
pages of summaries at a time. It uses the same owner-scoped task list
and opaque cursors. **Load older tasks** extends the search through
at most 20 pages or 2,000 summaries. Counts refer to loaded tasks.
The snapshot is collected across separate requests. Changes between
reads can make its rows differ in age. **Refresh history** starts over.
**Back to page** restores the original filters and live page.
While summaries stay fixed, session checks continue every 15 seconds.
An unsuccessful session check closes the history view. A local timer
also clears My work at the original session deadline, including offline.
Task detail still requires a separate authorized request.

## Runner policy in the disposable stack

In the [administration lab](README.md#verify-administrator-quotas), sign in
as a platform administrator and open **Overview → Runner policy**.
Select the runner and check its owner, network approval, reservations
and configured maximum. An operator or personal account cannot see the
panel. The standard portal omits the panel and its route.

1. Choose a quota between one and the configured maximum. It must cover
   every current reservation, including stopped Cells and uncertain launches.
2. Select **Pause new allocations** to prevent new launches without
   stopping existing Cells. Clear it to resume admission.
3. Select **Review change** and check the runner and the previous and
   proposed settings. **Cancel** sends nothing. **Confirm change** sends
   one request. An expired view or a change to usage or revision requires
   a fresh review.
4. If the reply is missing, refresh and read **Change history**. Compare
   the actor, revision, time and values with the current settings. A new
   page checks for earlier attempts on that login. The portal keeps the
   count in memory. It stores no policy data or request in the browser.
5. To undo an edit, choose **Restore** on the relevant event and review
   the proposed settings again. A restore creates a new revision. It
   cannot reduce the quota below today's reservations.

This experiment requires the controller and portal `policy` features and
`VITE_CELLS_POLICY=1` in the UI. The fixture uses a separate 32-byte
`policy-portal.key` beside the portal configuration and in the controller
state directory. The controller also requires the manager principal in
`policy-admins.json`. Leave those files out of standard installations.
The portal checks the signed groups, explicit admin grant, manager
identity, same origin, current login and CSRF token. It consumes the
review before dispatch. Signing out cannot undo an update already sent.

## One approved Cell action

Only the [disposable stack](README.md#verify-approved-cell-actions) enables
this experiment. The ordinary portal has no member power controls. The
test compiles the controller, supervisor, launcher and portal with
`lifecycle` and builds the UI with `VITE_CELLS_LIFECYCLE=1`. It creates
a separate 32-byte `lifecycle-portal.key` for that run, outside the UI
assets. Do not reuse the shell, preview or sign-in credentials.

In **My work**, open an assigned Cell and look for **Cell actions**.
An approval applies to one agent, Cell, generation and action. Select
**Review stop** or **Review start** to inspect the effect. Choose
**Cancel** to go back or confirm to send one request. **Review deletion**
also requires the exact Cell name. Only a stopped Cell can be deleted.
Stopping retains the disk, quota slot and expiry. Starting advances
the generation without extending the lease.

The test portal uses `GET` and `POST /api/workspace` with the existing
origin, session and CSRF checks and `X-Cells-View: lifecycle`. A GET
only lists offers. The portal signs a confirmation for that login and
checks the session again before returning the receipt. It never accepts
a user-supplied runner, owner or host. Signing out cancels a pending
confirmation from that login where possible. Another login for the
same member can still use an unclaimed approval until withdrawal or
expiry. Signing out cannot undo a command already dispatched.

If the result is uncertain, use **Refresh inventory** and ask the agent
to check `sandbox_status`. Never repeat the confirmation to find out
whether it succeeded. A missing Cell alone cannot prove deletion.

## Cell activity in the disposable stack

Build the supervisor, worker link, controller and portal with `insights` and the UI with
`VITE_CELLS_INSIGHTS=1` only in the [isolated test](README.md#verify-cell-activity).
Open an assigned Cell in **My work**. **Operation log** lists up to 20
recent operations by its agent, newest first. Each time records the
original request, with the most recent state beside it. Confirmation means that
the worker replied. It says nothing about a command's exit code.
Commands, file names, output and host details stay private.

**Resource use** shows CPU seconds accumulated since this boot, memory
in MiB and the number of operating system tasks on the worker for that
Cell. The panel needs a running inventory observation with the same
generation and lease. It refreshes about every ten seconds while open.
The browser hides measurements at lease expiry or after 15 seconds and
hides the log on a failed refresh or after 25 seconds. A missing reading
leaves the log available. Zero is a measurement.

The browser uses `GET /api/workspace` with its personal session, CSRF
header, `X-Cells-View: insights` and one `X-Cells-Cell` ID. The portal
uses the member credential, checks the selected ID, owner and timestamps,
then checks the session again. There is no guest session or fleet
credential involved. The standard build keeps this selector disabled.

## One-use snapshots in the disposable stack

Only the lab builds the portal with `previews` and its browser bundle
with `VITE_CELLS_PREVIEWS=1`. It uses the same personal session, CSRF
token and linked runner as the workspace. The default build and public
gateway remain unchanged. Keep the existing OIDC issuer, scopes and
roles. Do not enable workspace writes on the live gateway.

**Cells** lists offers via `GET /api/workspace` with the exact
`X-Cells-View: previews` header. An explicit click sends one same-origin
POST with that header and only the preview ID in the JSON body. The
portal rechecks the session after reading the request and again before
returning the image. No retries or identity parameters are accepted.
The panel only displays the bounded RGB PNG for the matching assignment
and generation. Closing the panel, losing the session or reaching expiry
clears it. A member who already saw the image may have saved a copy.

See [Verify member app snapshots](README.md#verify-member-app-snapshots)
for prerequisites and the remaining renderer limitations.

## Browser access in the disposable stack

The optional `member` feature and `VITE_CELLS_MEMBER=1` enable **Agent
access** in the **Cells** view. The standard build omits the panel and
the selector. [Run the test](README.md#verify-browser-access) only with
disposable data. Keep the pilot workspace read-only.

The portal and controller share an independent 32-byte test key. Store
the portal copy as `member-portal.key` next to the private configuration
outside the served tree, mode 0600. The launcher and browser never get
this key. The browser uses the same origin, CSRF token and workspace
path with `X-Cells-View: access`. The portal signs each typed operation
for one personal credential and an independent, per-login nonce.
Logout or login replacement invalidates the session locally before the
portal attempts cleanup. A second sign-in as the same member cannot take
over an attached offer.

Use **Browse files** for read-only access to the guest's `/work`. A
**Terminal** grant also opens a root shell in the Cell. The browser
renders terminal characters and limited styles as inert text. After an
interrupted connection, choose **Resume terminal** in the same login.
Check the current shell before typing more. The portal cannot reconstruct
all scrollback or prove that an earlier command had no effect.

Choose **Close session** to end the grant. Leaving the page only closes
the local view. The guest enforces the original deadline even if the
controller cannot reach it. Revocation prevents further delivery but
cannot recall displayed bytes or undo input. Independent detached jobs
can outlive a shell, so use a fresh VM and verify its teardown.

## Identity contract

Register the portal as a confidential client with your OpenID Connect (OIDC) provider. The pilot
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

The portal trusts one configured issuer. When moving to another issuer,
review every subject mapping and restart the portal before reopening access.
A subject identifier from a different issuer can belong to a different person.
Keep all controller identities and fleet permissions separate from browser sign-in.

## Configuration

The following example describes the server contract. It contains illustrative
hostnames, subject identifiers and filesystem paths. The JSON file must be
outside the web distribution, as must the client secret and member credentials.
Never place credential contents in Git, arguments or environment variables.

```json
{
  "origin": "https://cells.example.org",
  "issuer": "https://id.example.org/tenants/engineering",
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

## Optional Administration workspace

Leave `fleet` absent on personal accounts. If every member omits it, both
`/admin` and `/api/admin/*` return 404. To enable access for one approved
person, add a `fleet` object inside that person's existing member mapping.
This example uses illustrative values.

```json
{
  "sub": "immutable-subject",
  "principal": "example-work",
  "dir": "/run/members/example-work",
  "fleet": {
    "role": "operator",
    "principal": "example-fleet",
    "dir": "/run/managers/example-fleet",
    "journal": "/var/lib/cells/journals/example-fleet"
  }
}
```

The portal checks the signed ID token and the exact subject mapping on
login. All users need `cells-users`. Additional groups must match the
configured role exactly. A missing or mismatched group leaves only My work.

| Additional group | Configured role | Fleet permissions |
|---|---|---|
| `cells-operators` | `operator` | Inventory, metrics, activity, create, start, stop and delete across the fleet |
| `cells-admins` | `admin` | The same permissions plus host drain, resume and read-only service inventory |

Use a unique controller `user` with role `manager`, a quota of 1–8 and
a dedicated read-only credential mount for each person. Both groups use
these bounded manager credentials. Never mount an unrestricted controller
operator key. The controller must authorize the distinct fleet principal
and records that principal on mutations. The member identity continues to
scope all task history. Store each manager's write-once request journal on
a separate persistent directory accessible to the portal UID, mode 0700,
outside the distribution and credential mounts. Keep it across restarts.
Reconcile uncertain requests against the journal, controller and owning
host before clearing the reminder. Never replay journal entries.

Authorized users can open the Bitop Cells menu to switch between My work
and Administration. Direct navigation without a fleet session redirects
to `/work` when the feature is enabled. Each fleet API call requires the
session cookie and matching `X-Cells-CSRF`. The server verifies the manager
with the controller and restricts operation lookups to the same actor.
The only routes under `/api/admin` are GET for `me`, `overview`,
`cells/{id}`, `cells/{id}/metrics`, `operations/{key}` and `services`, plus
same-origin POST to `actions` with a 4096-byte limit. The server checks
the target and session again before dispatch. Host admission and service
inventory require the admin role even on direct API calls. Viewing
services neither fetches guest content nor spends an agent's request.
The Services table shows the port approved for each task's single
`GET /`. It accepts ports from 1024 to 65535 and has no port controls.

Recent requests filters the newest 20 fleet operations available in the
overview. It counts agent GETs (`task-service`) and operator fetches
(`fetch`) separately, including operations for Cells that have since
expired. Counts describe recorded attempts. An unconfirmed operation
may have reached the guest. The console hides these counts and records
if either read fails, fleet inventory is incomplete or either snapshot
is stale. Refresh services reads both sources again.

The existing fleet overview already includes these operation summaries
for fleet operators, administrators and local viewers and managers. A
summary can identify the submitting agent, host, Cell and operation.
It excludes the task ID, task owner and response body. Only portal
administrators and paired local managers see the Services page, including
the approved port, remaining access and expiry. My work keeps its separate
member scope.

### Upgrading service ports

Keep current grants on port 8080 during the rollout. Upgrade the controller
first, then the portal, local consoles and MCP submitters and executors.
Verify the existing inventory before enabling any plan on a different
port. Earlier consoles reject the whole inventory if a single row has
another port. Earlier controllers reject a grant file containing such a
plan. Before rolling back, stop new submissions, let affected tasks finish
or cancel them, confirm cleanup and report delivery, and remove those
grants before reverting any component.

Before enabling remote ingress, verify an isolated role matrix, a
dedicated writable journal, a signed portal image and role-specific
OIDC group mappings. Keep the local listeners private. Allow only the
exact admin routes through a reviewed HTTPS gateway. Remove the mapping
and restart to revoke active access, then revoke the associated credential.

## Build and verify

Run from this checkout with its sibling cells-core and UI prerequisites.
Use a fresh output directory so the workstation viewer keeps its own build.

```sh
cargo build --locked --release --bin cells-portal
npm ci --ignore-scripts --no-audit --no-fund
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
  token expiration or 30 minutes, whichever comes first. Account lookup
  time counts toward both deadlines. Pending logins
  and active sessions each have a 512-entry cap. New login attempts can
  displace the oldest pending attempt. Active sessions stay intact. Apply ingress request
  limits, especially to login. A restart invalidates all sessions.
- `GET /api/session` returns a principal, session CSRF token and
  `expires_in` in seconds, `fleet_role` (null, operator or admin), and an
  `admin` flag true only for an administrator. Personal reads use `GET /api/tasks`, `GET /api/tasks/before/{cursor}`
  and `GET /api/tasks/{task_id}`. Search and counts cover the current
  page or the loaded history. A direct link uses `/work#task/{task_id}`.
  Task IDs are 32 lowercase hex characters.
  The UI sends `X-Cells-CSRF` on reads to detect an account change in a
  different tab. Sign-out uses `POST /auth/logout` with a same-origin
  Origin header and the matching CSRF token. It revokes the portal session.
  A separate session at your identity provider may still allow automatic sign-in.
- Signed group claims are checked at sign-in. Changes take effect at the next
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
portal assets under `/usr/share/cells-web/dist`. Run as UID/GID 10001,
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
