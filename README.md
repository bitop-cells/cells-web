# Bitop Cells console

For self-hosting, [install the controller](https://docs.cells.bitop.dev/docs/operators/installation),
[register a worker](https://docs.cells.bitop.dev/docs/operators/hosts) and
[configure browser sign-in](https://docs.cells.bitop.dev/docs/operators/identity).
The optional [My work portal](PORTAL.md) shows a member's assigned Cells,
leases, private connections and task history. It uses OIDC for sign-in.
Explicit fleet grants
enable [Administration](PORTAL.md#optional-administration-workspace) on
that server. Building locally leaves all live routes unchanged.

The single-user administration console is **loopback-only**.
Run the viewer or explicitly enable a separate named manager process. React,
TypeScript, TanStack Query and Zod run in the browser. Rust/Axum serves
the Vite build and makes narrowly scoped reads over pinned, hybrid TLS 1.3.
Keep cells-core checked out next to this repository.

## Run the viewer on a trusted workstation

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

The viewer process requires a viewer role on startup. It accepts no browser-supplied
upstream address or identity. It exposes only viewer info, overview and
per-Cell metrics. No external font, script or image services are needed.
Local processes on the same system can read this information; the Host and
browser checks are not user authentication. **Do not port-forward, reverse
proxy or publish this preview.** Shared access requires per-user identity
and authorization first.

## Pair a local manager

This mode requires the updated controller and an individually provisioned
human manager credential. See the [API role policy](https://github.com/bitop-cells/cells-docs/blob/main/API.md).
Managers can change or delete other people's Cells and control host admission.
Give this role only to people trusted with the whole fleet. No guest shell,
exec or arbitrary command forwarding is available. The local viewer remains
read-only even if management runs alongside it.

Run from this repository with a built UI and an interactive terminal. Choose
one credential directory per process. Keep the journal private and outside
the served build and source tree. The example uses a documentation address.

```sh
mkdir -m 700 -p "$HOME/.local/state/cells/alice"
CELLS_MANAGER_DIR=/absolute/path/to/api-alice \
CELLS_MANAGER_PRINCIPAL=alice \
CELLS_JOURNAL_DIR="$HOME/.local/state/cells/alice" \
CELLS_API_ADDRESS=192.0.2.10:7446 cargo run --locked
```

Open exactly http://127.0.0.1:7841 on the same trusted computer. The
server verifies the configured name, human manager role and cap using
the pinned private API. It rejects operator, service, runner and viewer
credentials. Use the terminal code within two minutes. Five failed attempts
invalidate the code. Press Enter in that terminal to revoke the active session
and issue a fresh code. Keep the terminal private and open.

The code pairs one tab for 30 minutes. The browser keeps the session token
in memory and uses an explicit authorization header. Refreshing loses the
token. Use Sign out or the terminal to revoke it server-side. Local writes
also require the exact Origin and console header. This assumes a trusted
workstation and local browser. Never publish, tunnel or proxy either port.
No shared login or identity provider is configured.

### Confirm and recover actions

- Create a Cell from the header. Review the size, image, network, lease and
  initial state. Open the Cell or host detail tab to change its state.
  Stop before deleting and type the full ID. Every Cell state change includes
  the reviewed generation. A start changes generation and preserves expiry.
- The console checks current inventory before submission. Host admission
  needs only that host's known drain state. If fleet inventory is incomplete,
  search for a full Cell ID to query its owner. Only a verified target with
  a known generation can be managed. Creation stays disabled until the fleet
  inventory is available. Host actions have no generation fence.
  Coordinate maintenance with other managers.
- The browser saves the pending request ID locally. The server writes and
  syncs a new owner-only journal file named by that ID before dispatch.
  It records time, principal, method, path and lifecycle parameters. Presence
  means intent only. No file is replayed automatically.
- On timeout or conflict, use **Check status** and refresh inventory. A
  missing operation, disconnected host or unconfirmed result does not prove
  failure. After reload, pair again as the same user. If browser storage
  was cleared, recover the ID from the journal and ask a trusted CLI
  operator to run `cells-ctl operation REQUEST_ID` and check the owning host.
  Acknowledge reconciliation only after verifying the outcome. Keep unresolved
  files and apply your retention policy to resolved ones.

## What the console shows

- **Services** lists private task service permissions for paired managers
  and portal fleet administrators. The console checks every five seconds
  while open. It shows the Cell, host, approved port, remaining permission
  and expiry. Each service plan pins a single port from 1024 to 65535
  for one `GET /` per task. The caller cannot change the port or path.
  A consumed request may have failed. Refreshing never probes a guest.
  A failed refresh hides access state and a denial clears the list.
- Available capacity across accepting hosts vs. the configured pool, not
  CPU utilization. Resource views show unreserved resources and admission
  state separately. Incomplete inventory is not an empty result.
- Expand Hosts in the sidebar to browse by region, zone and pool. Select a
  resource to open a tab. The bottom task drawer shows the most recent
  20 operation summaries; its expanded state is saved locally.
- Inventory refreshes every ten seconds in a foreground tab. The overview
  plots up to 15 minutes of CPU and memory reservations sampled in this
  tab, including host overhead. There is no invented history on reload.
  Running Cell metrics refresh every five seconds. CPU time is cumulative.
- Press Cmd/Ctrl+K to jump to a resource. In viewer mode, use Plan Cell to check a size
  against the latest snapshot and copy a CLI command. Nothing is provisioned
  until an operator actually runs it. No background writes or automatic
  retries of lifecycle operations.

## Offline browser regression check

After building, run `python3 tests/console.py` with Python Playwright and
its Chromium installed. It intercepts every request against a reserved test
origin and loads assets from the build directory. No controller, viewer or
credentials are needed. This covers both roles, mobile confirmations, partial
inventory, expiry, and recovery without replay after a lost reply.

## Isolated management integration test

Run this optional test from cells-web after installing the UI dependencies.
It uses Python cryptography 50, Playwright with Chromium, and a local Docker
Unix socket. Leave loopback ports 5432 and 7841 free. Set
`CELLS_TEST_PG_IMAGE` to a trusted, locally available PostgreSQL 18 image
that runs as postgres and supports `ssl_groups='X25519MLKEM768'`. The test
was verified with the CloudNativePG PostgreSQL 18.6 image and OpenSSL 3.5.
It never pulls an image.

```sh
npm run build
cargo build --locked
(cd ../cells-controller && cargo build --locked --features pg)
(cd ../cells-agent && cargo build --locked --bin cells-link)
(cd ../cells-mcp && cargo build --locked)
CELLS_TEST_PG_IMAGE=your-local-image-id python3 -B tests/stack.py
```

The test generates temporary identities, starts an isolated database,
controller, agent link and paired console, and simulates the worker at its
Unix socket. Chromium exercises a capacity refusal with a one-Cell quota,
then create, start, stop, delete, drain, resume and sign-out. It checks
journal entries, audit transitions and released reservations before teardown.
It uses no fleet credentials and boots no VMs.

By default it also exercises MCP discovery, identity rejection, read-only
placement, quota and a drained worker. Set `CELLS_TEST_MCP=0` to run the
console portion without the cells-mcp sibling.

### Verify local forwarding and one-use previews

From this directory run `CELLS_TEST_PG_IMAGE=your-local-image-id ./check forward`.
Use the Docker and browser prerequisites above and keep cells-cli and
cells-runtime beside the other checkouts. This builds the CLI, controller,
worker link and console offline. It uses a temporary operator identity and
a simulated VM supervisor. The HTTP server runs on loopback inside a
separate container with external networking disabled.

The test checks two authorized reads, invalid credentials and paths, browser
cookie refusal, single use and plain text rendering. A simulated restart
during a fetch must prevent delivery. Stopping the service before the next
read must prevent dispatch. PostgreSQL must record exactly four successful
fetches, including the withheld response, and no assignments after deletion.
Run this separately from `./check stack` because they use the same ports.

#### Exercise a service inside Firecracker

To check a real HTTP service, use the [Firecracker lab prerequisites](#verify-agent-terminals-in-firecracker).
Also cache the pinned `CURL` image from `tests/firecracker/prepare.py`.
Prepare a fresh lab with the extra test client, then run the forward check
with the lab path set. Omitting the path selects the container fixture.

```sh
python3 -B tests/firecracker/prepare.py --with-forward \
  --stage "$worker" --receipt "$receipt" --public "$public" \
  --boot "$boot" --registry "$registry" --output "$lab"
CELLS_TEST_FIRECRACKER="$lab" ./check forward
```

Only this mode attaches the microVM to a TAP inside the disposable Linux
host. The operator terminal starts a fixed Perl service in Ubuntu. The
host has no external network, default route or IP forwarding. The test
uses curl with the worker's arguments and checks each request received
by the application. It sends the four kinds of HTTP checks above, renders
a reviewed document with the CLI's offline viewer, halts the guest between
a fetch and delivery, and checks the original listener again after reboot.
A new listener must still reach the new generation.

The lab uses an ARM64 guest with a test configuration and simulated
placement. It does not change production ARM64 admission, which requires
networking off. The host already runs the client unprivileged on the
private network, so this test omits systemd and namespace entry. The TAP
lives until the outer host shuts down. Scratch disk removal is real.
Service unit receipts come from the fixture.

### Exercise a reusable MCP sandbox

After building the management integration dependencies, run the following
with a trusted local PostgreSQL image. The fixture supplies a dedicated
temporary quota-one runner and private journal.

```sh
(cd ../cells-mcp && cargo build --locked --features sandbox)
CELLS_TEST_PG_IMAGE=your-local-image-id CELLS_TEST_SANDBOX=1 python3 -B tests/stack.py
(cd ../cells-mcp && cargo build --locked)
```

A scripted MCP client starts PostgreSQL inside a network-disabled container,
transfers SQL and a small Perl app, and starts a frontend and API on
loopback. The PostgreSQL image needs Perl and IO::Socket::INET. After
reconnecting through a new MCP process the client chooses the next insert
from a query result and checks the rendered order count changes from one
to two. It handles a failed insert and tests stop/start,
stale-generation rejection and deletion. The controller, ledger, encrypted
link and SQL are real. VM lifecycle and disk receipts are simulated.
The fixture can run alongside the task and portal tests below using the
sandbox build, which includes the workspace feature.

### Verify agent terminals in isolation

Use a native Linux builder matching Docker's architecture, the cached
Cargo dependencies and the same local PostgreSQL image and hybrid curl
as the combined test. The image must have `setsid`, `sh` and `stty`.
Stage only the test tree. Never install `tty-lab` on a worker.

```sh
lab=$(mktemp -d)
python3 -B tests/prepare_terminal.py "$lab/source"
triple=$(rustc -vV | sed -n 's/^host: //p')
(cd "$lab/source/cells-runtime" && CARGO_TARGET_DIR="$lab/target" \
  RUSTFLAGS="-C target-feature=+crt-static" cargo build --frozen \
  --target "$triple" --bin tty-lab)
chmod 755 "$lab/target/$triple/debug/tty-lab"
CELLS_TEST_TERMINAL_GUEST="$lab/target/$triple/debug/tty-lab" ./check terminal
```

On a Mac, run the build step inside a Linux build container and pass
the absolute path of the resulting Linux executable to `./check terminal`
on the Mac. Remove the disposable build tree after the test. Run only
one stack at a time.

The test uses a real MCP launcher, controller, PostgreSQL, encrypted
link, managed terminal dispatch and guest shell. A private Unix listener
answers the Firecracker handshake. A network-disabled, unprivileged
container provides a temporary store and PTY. VM lifecycle and network
approval are simulated. The test loses replies, reconnects, resizes the
window, interrupts a running job and verifies output byte for byte.
It also withdraws approval in its disposable roster and checks that the
runner can still stop and delete the Cell. The normal stack continues
to test the 24-tool pilot build.

### Verify agent terminals in Firecracker

Use a Mac with nested virtualization support, the macOS SDK, local Docker
Desktop and the PostgreSQL and hybrid curl prerequisites above. This lab
boots a private Linux KVM host in memory. Firecracker runs as an
unprivileged user inside it. Neither machine has an external network
interface, shared directory or persistent disk. Run only one stack at a
time. Use a private working directory outside the checkouts.

Start with a trusted ARM64 worker release directory, its signed receipt,
the separately pinned **public** keys, and the four boot files named in
`boot.sha256`. The preparation script verifies both signatures and all
four hashes. It uses the release kernel, Firecracker, BusyBox, guest
modules, CA bundle and Ubuntu disk. It replaces init and the guest helper
in a disposable initrd built from the current sibling sources. The test
supervisor uses the actual managed configuration builder and dispatcher.
Keep the lab private. Its derived artifacts are unsuitable for installation.

Cache the pinned ARM64 Rust image from `tests/firecracker/prepare.py`
and a matching Linux Cargo registry with `cache`, `index` and `src`
before preparation. Builds have networking disabled. Supply only the
registry directory. Run the following from cells-web with the paths set.

```sh
python3 -B tests/firecracker/prepare.py --stage "$worker" --receipt "$receipt" \
  --public "$public" --boot "$boot" --registry "$registry" --output "$lab"
CELLS_TEST_FIRECRACKER="$lab" ./check terminal
python3 -B tests/terminal_idle.py "$lab"
```

Choose a new absolute path for `lab` and leave `CELLS_TEST_TERMINAL_GUEST`
unset. Rebuild after a source change. The first test passes terminal
requests over real vsock, checks Ctrl-C against a plain foreground job,
restarts on the same scratch disk and verifies its removal. The second
waits 128 seconds without sending a terminal request, checks job cleanup
and reopens the operator terminal. Allow about three minutes for it.
Both tests use fixture scheduling, membership and unit management.
They do not enroll a worker, open a project connection or test fleet
deployment. Remove the private lab directory after the runs.

### Verify member app snapshots

Use the [Firecracker prerequisites](#verify-agent-terminals-in-firecracker)
with a new private output directory. Install Pillow in the Playwright
environment and cache the exact ARM64 Playwright image named in
`tests/preview/renderer.py`. The test does not pull images.

```sh
python3 -B tests/firecracker/prepare.py --with-previews \
  --stage "$worker" --receipt "$receipt" --public "$public" \
  --boot "$boot" --registry "$registry" --output "$lab"
CELLS_TEST_FIRECRACKER="$lab" ./check previews
```

The test uses disposable member accounts, signed OIDC login, a real
controller, PostgreSQL, an encrypted worker link and an isolated Ubuntu
VM. The worker simulates scheduling and service units. A fixed service
checks every guest request. Chromium checks two different responses,
one-use access, owner isolation, withdrawal, expiry and teardown.
No application listener is exposed outside guest loopback.

The renderer is **lab-only**. Each render runs a fresh, unprivileged
container without networking, host mounts or credentials. The Docker
profile prevents the inner Chromium sandbox, so this fixture uses
`--no-sandbox` inside that container. Use only the supplied test data.
JavaScript and external fetches are disabled. The bridge accepts a fixed
number of RGB scanlines and builds a new PNG. A production renderer
needs its own reviewed sandbox, resource controls and release process.

### Verify browser access

Use the [Firecracker prerequisites](#verify-agent-terminals-in-firecracker)
and the same disposable PostgreSQL image and hybrid curl as the combined
stack. Set a new private output directory for `lab`.

```sh
python3 -B tests/firecracker/prepare.py --with-member \
  --stage "$worker" --receipt "$receipt" --public "$public" \
  --boot "$boot" --registry "$registry" --output "$lab"
CELLS_TEST_FIRECRACKER="$lab" ./check member
```

This builds the optional member portal, controller and launcher and uses
a private test key, a signed OIDC fixture and an Ubuntu Firecracker guest.
The guest filesystem, vsock, shell and job control are real. Worker
placement, inventory and service units are simulated. The test discards
its credentials and VM. The prepared boot assets stay in `lab`.

Keep these builds separate from the deployed portal. The
[access guide](PORTAL.md#browser-access-in-the-disposable-stack) explains
the login and cleanup boundaries.

### Verify Cell activity

Set the PostgreSQL image and hybrid curl from the
[combined stack](#verify-the-combined-compute-stack). Run `./check insights`
to build a temporary member portal with the activity panel. Two signed
OIDC sessions use the real controller, PostgreSQL and encrypted worker
link. The simulated worker supplies known readings, a failed measurement,
a delayed reply and a change of assignment during a read.

For two boots with real process counters, prepare a new
[Firecracker fixture](#verify-agent-terminals-in-firecracker).

```sh
python3 -B tests/firecracker/prepare.py --with-insights \
  --stage "$worker" --receipt "$receipt" --public "$public" \
  --boot "$boot" --registry "$registry" --output "$lab"
CELLS_TEST_FIRECRACKER="$lab" ./check insights
```

The test host runs the worker's `stats` command. Its diskless Linux
environment has no systemd. A test helper verifies the active Firecracker
process and substitutes its CPU time, resident memory and thread count
for the service's cgroup readings. Placement, commands and file transfers
use the fixture. See the [portal guide](PORTAL.md#cell-activity-in-the-disposable-stack)
for the data the member can see.

### Verify approved Cell actions

Use the PostgreSQL image and hybrid curl from the
[combined stack](#verify-the-combined-compute-stack) and the prerequisites
for the [Firecracker fixture](#verify-agent-terminals-in-firecracker).
Choose an unused output directory. This variant needs 8 GiB for the
outer VM and enough free memory for the database, builds and browser.

```sh
python3 -B tests/firecracker/prepare.py --with-lifecycle \
  --stage "$worker" --receipt "$receipt" --public "$public" \
  --boot "$boot" --registry "$registry" --output "$lab"
CELLS_TEST_FIRECRACKER="$lab" ./check lifecycle
```

This test starts a temporary controller and portal with a fresh proof
key. A dedicated runner launches an isolated Ubuntu Cell on ARM64.
Two signed-in members see different approvals. The test interrupts
preflight with logout and revocation, races two confirmations, checks
the retained disk across restart and withholds one real stop reply.
The member must type the Cell name before deleting it.

The Linux VM runs the managed supervisor and nested Firecracker with
no external network. A test service manager launches the real process
and supplies its state. Disk preparation uses a test filesystem image.
The host verifies process exit and scratch removal. This setup does not
test a physical worker's service manager or storage hardware. The
[portal guide](PORTAL.md#one-approved-cell-action) describes the boundary.

### Verify administrator quotas

Use the PostgreSQL image and hybrid curl from the
[combined stack](#verify-the-combined-compute-stack) and run `./check policy`.
The test creates its own identities, policy key, portal and database.
It checks membership, administrator and operator roles, a stale review,
conflicting launch admission and recovery after a lost response. This
first phase uses a simulated worker. No existing roster is needed.

To test existing allocations on a real guest, prepare the same offline
ARM64 lab as for [approved Cell actions](#verify-approved-cell-actions).
Use the resulting directory for the second phase.

```sh
CELLS_TEST_FIRECRACKER="$lab" ./check policy
```

The ordinary runner writes a marker in an isolated Ubuntu Cell. An
administrator pauses new allocations, then the controller restarts.
The test checks that the runner can still use, stop, restart and delete
the Cell. It checks admission again with the slot free, then restores
the original settings through a new review. The guest runs Firecracker
with a simulated service manager. No pilot worker participates.
See [Runner policy](PORTAL.md#runner-policy-in-the-disposable-stack).

### Verify an offline development image

First follow the [Firecracker prerequisites](#verify-agent-terminals-in-firecracker)
and [build the pinned development disk](https://github.com/bitop-cells/cells-runtime/tree/main/managed/development).
Set `image` to the directory containing the two verified outputs. Use a
new private `lab` path and leave `CELLS_TEST_TERMINAL_GUEST` unset.
Run these commands from `cells-web` with the other paths set as above.

```bash
(
  set -euo pipefail
  python3 -B tests/firecracker/prepare.py --with-lifecycle --development "${image:?}" \
    --stage "${worker:?}" --receipt "${receipt:?}" --public "${public:?}" \
    --boot "${boot:?}" --registry "${registry:?}" --output "${lab:?}"
  CELLS_TEST_FIRECRACKER="$lab" ./check development
)
```

The fixture verifies the signed worker inputs and compares the padded
Ubuntu drive with the base recorded by the recipe. Only a fresh scratch
disk changes. The development fixture rejects networking and other
optional feature combinations. Prepare a separate standard lab for them.

Allow several minutes. The launcher uses the standard 24 tools to
start an isolated Ubuntu `nano` Cell, format and test Go code offline,
then run the compiled binary again on the same disk after restart.
The next Cell must start with the tools and an empty project and build
cache. Both deletions must leave no supervisor entry, assignment or
unreleased reservation. The test substitutes placement and the unit
manager, and requires no enrollment or live account.

### Verify reusable launch templates

Follow the [combined stack prerequisites](#verify-the-combined-compute-stack)
and prepare the ordinary [ARM64 lifecycle fixture](#verify-agent-terminals-in-firecracker)
with `--with-lifecycle`. Leave `--development` unset. Run this from
the web checkout.

```sh
CELLS_TEST_FIRECRACKER="${lab:?}" ./check templates
```

Only the test controller and launcher enable `templates`. A temporary
runner catalog selects private ARM64 Ubuntu. The test checks the
architecture and quota before launch, loses a successful response at the
MCP client, restarts the controller, then finds the Cell from an empty
local journal using its request ID. Restart keeps the first file and
lease. A second launch gets a clean workspace. The fixture verifies disk
and unit removal and zero outstanding assignments or quota charges.
The microVM, encrypted worker link and PostgreSQL ledger are real.
Placement reports and the systemd unit manager are simulated.

### Verify a private dependency cache

Use the same prerequisites and ordinary ARM64 lifecycle fixture as
[the template check](#verify-reusable-launch-templates). Rebuild the fixture
after changing the serial bridge. In this checkout run the following.

```sh
CELLS_TEST_FIRECRACKER="${lab:?}" ./check cache
```

The test enables `cache` on the launcher only. It copies the pinned
Ubuntu `wc` binary from one guest, deletes the source and grants another
runner approval for the same bytes. That runner must get a miss and can
remove only its own copy. A third guest receives the file despite a lost
reply on each of the two writes. The test checks the journal, guest bytes,
word count, cleanup receipts and the released PostgreSQL reservations.
The VM, supervisor logic, file transport, controller and launcher run in
the lab. Placement and the systemd unit manager are simulated. No pilot
endpoint or external guest network is needed.

### Verify a persistent volume

Use the [combined stack prerequisites](#verify-the-combined-compute-stack)
and the signed inputs from the [ARM64 guest setup](#verify-agent-terminals-in-firecracker).
Choose a fresh private `lab` path. Run from `cells-web` with
`CELLS_TEST_TERMINAL_GUEST` unset.

```bash
(
  set -euo pipefail
  python3 -B tests/firecracker/prepare.py --with-lifecycle --with-volumes \
    --stage "${worker:?}" --receipt "${receipt:?}" --public "${public:?}" \
    --boot "${boot:?}" --registry "${registry:?}" --output "${lab:?}"
  CELLS_TEST_FIRECRACKER="$lab" ./check volumes
)
```

This variant requires its own receipt. It cannot use forwarding, a
development root or a standard lifecycle fixture. The test creates a
separate 64 MiB disk on each RAM-only worker. One guest holds the mount
busy and then blocks scratch shutdown. A second test waits for a real
lease to expire and interrupts a running guest to verify quarantine.

The authenticated test checks placement, runner isolation, competing
attachments, reconnect, retained file hashes, fresh scratch and cleanup.
It uses a real controller, PostgreSQL, launcher, encrypted link and
Firecracker guests. The lab substitutes placement reports and a local
child supervisor for systemd. Persistence ends with the outer test VM.
No public endpoint or live worker is involved.

### Verify agent snapshots and clones

Follow the [volume lab prerequisites](#verify-a-persistent-volume).
Use a fresh private `lab` path. The snapshot fixture requires its
own receipt, a 4 GiB RAM filesystem and the separate volume fixture.

```bash
(
  set -euo pipefail
  python3 -B tests/firecracker/prepare.py --with-lifecycle --with-volumes --with-snapshots \
    --stage "${worker:?}" --receipt "${receipt:?}" --public "${public:?}" \
    --boot "${boot:?}" --registry "${registry:?}" --output "${lab:?}"
  CELLS_TEST_FIRECRACKER="$lab" ./check snapshots
)
```

The test writes different markers to scratch and the mounted volume.
It rejects saving an attached volume, detaches the drive, saves the
stopped Cell, deletes the source and launches two copies in sequence.
It checks that the first clone's writes stay private and that the
original volume marker returns only after a separate attachment.

The test also alters one byte in the saved image, refuses a first boot
after copying and withholds successful save, launch and delete replies
from the launcher. It checks the ledger after controller restarts,
races saves against the same revision and verifies teardown. Recovery
assumes the controller received the worker's reply. The outer host is
disposable and substitutes local process management and placement reports.

### Verify shared team budgets

Use the [combined stack prerequisites](#verify-the-combined-compute-stack)
and two different offline Firecracker fixtures. Prepare a standard
[ARM64 lifecycle fixture](#verify-agent-terminals-in-firecracker) with
`--with-lifecycle` and a separate [snapshot fixture](#verify-agent-snapshots-and-clones).

```bash
(
  set -euo pipefail
  CELLS_TEST_FIRECRACKER="${lifecycle_lab:?}" ./check budgets
  CELLS_TEST_FIRECRACKER="${snapshot_lab:?}" ./check budget-snapshots
)
```

The first check runs two concurrent, independently authenticated requests
for the last GiB of scratch. A simulated worker exercises resource
overrides, site filters, membership boundaries and network approvals.
The ARM64 phase stops a real guest, restarts the controller and boots
the guest again. The second member can allocate only after verified
deletion. The second check repeats the snapshot test with two individual
slots and a one-GiB team scratch limit. It verifies both clone reservations
against their original launch keys. Each run uses its own PostgreSQL
database and test credentials. The controller's
[budget feature](https://github.com/bitop-cells/cells-controller#shared-team-budgets-in-a-disposable-installation)
is disabled by default.

### Verify the three-Cell application

Use the [combined stack prerequisites](#verify-the-combined-compute-stack)
on an ARM64 Mac with local Docker Desktop and Linux AMD64 support. Prepare
the [two offline PostgreSQL archives](https://github.com/bitop-cells/cells-mcp/tree/main/sdk/sample)
on the client. Keep `CELLS_APP_BUNDLE` set. Provide the unpadded Ubuntu
Base 24.04.5 AMD64 archive used by `cells-runtime/managed/prepare.sh`,
the local ARM64 Rust image pinned in [prepare.py](tests/firecracker/prepare.py)
and a trusted registry directory containing `cache`, `index` and `src`
for the locked runtime. Leave the controller and worker ports free.

```sh
CELLS_TEST_APP_REGISTRY="/path/to/registry" \
CELLS_TEST_APP_UBUNTU="/path/to/ubuntu-base-24.04.5-base-amd64.tar.gz" \
./check project-app
```

The [test](tests/project_app/fixture.py) checks the Ubuntu digest,
imports an untagged test image and runs the ordinary Python application
through a signed controller and three network-disabled containers.
It checks every upload offset, the restricted database role, a changed
row, blocked links, an established stream during withdrawal and recovery
from four dropped replies. The production DNS helper and project policy
run with a test adapter substituting Unix sockets for vsock. Placement,
worker capacity and VM identities are simulated. This is a private
application test with no public ingress and no Firecracker boot.

### Verify recurring checks after disconnect

Use the [SDK prerequisites](#verify-python-and-typescript-clients) and
the isolated ARM64 lifecycle fixture. Run
`CELLS_TEST_FIRECRACKER=/absolute/path/to/lab ./check schedules`.
Keep the guest lab free of other builds and guest suites during the run.

The test uses one private Ubuntu Cell. It drops a start response, closes
the clients and compares guest writes, PostgreSQL receipts and runner
events across a controller restart. A second series tests cancellation.
The suite damages a worker result after real execution, checks that no
later run starts, and verifies that a stopped Cell prevents admission.
The original runner deletes the Cell and reads its historical receipt.
The ordinary `./check stack` covers disabled builds.

### Verify private runner event delivery

Use the [SDK prerequisites](#verify-python-and-typescript-clients) and a
fresh isolated lifecycle fixture built from the matching core sources.
Run `CELLS_TEST_FIRECRACKER=/absolute/path/to/lab ./check events`.

The signed clients first compare interleaved operations from three
simulated runners to the PostgreSQL activity log. The check drops a page
in each SDK, reads the same history with the worker offline, and checks
that neither an owner nor another runner can use a foreign feed. It then
follows one real ARM64 guest across controller restarts, two boots and
verified removal. Withdrawal closes access from an existing launcher.
The replacement feed starts empty. The ordinary `./check stack` also
checks that standard builds leave the endpoint and tool disabled.

### Verify Python and TypeScript clients

With a matching `cells-mcp` checkout, Python 3.9 or later, Node 22 and
the ordinary isolated ARM64 lifecycle lab, run
`CELLS_TEST_FIRECRACKER=/absolute/path/to/lab ./check sdk`. Use the same
PostgreSQL image and hybrid TLS client as the other signed suites.
First run `./sdk/check` in cells-mcp to validate both installable packages.

The SDK check runs both clients against one disposable, quota-one
runner. Each launches a Cell directly and loses a separate successful
reply through a test-only stdio relay. The other SDK recovers by the
original request ID. The suite checks the guest boot, a UTF-8 transfer,
lease and generation across controller and guest restarts, rejection of
a stale command and release of the original reservation. Placement
inspection is simulated. The VM commands and transfers are real.

### Verify an agent handoff

Use the ordinary isolated `--with-lifecycle` Firecracker fixture, the
PostgreSQL test image and the hybrid TLS client described above. Run
`CELLS_TEST_FIRECRACKER=/absolute/path/to/lab ./check handoff`. Use a
fresh test ledger. The check creates disposable identities for a member,
the original runner and two independent agent launchers. Keep the
standard stack and other signed suites stopped while it owns the ports.

The sender starts a job in memory. The recipient accepts an offer,
reconnects after a controller restart and challenges the same process.
The test checks its boot ID, process identity, heartbeat, original lease
and single quota charge. It also interrupts an agent before a reply,
tests stale requests and withdrawal during worker activity, and verifies
disk removal, unit removal and released ownership. Placement reports
are simulated. Command execution uses the offline ARM64 guest.

### Verify project-specific credentials

Use the [stack prerequisites](#verify-the-combined-compute-stack) and
[signed ARM64 inputs](#verify-agent-terminals-in-firecracker) on the
Apple silicon lab machine. Use a fresh private output directory.

```bash
(
  set -euo pipefail
  python3 -B tests/firecracker/prepare.py --with-lifecycle \
    --stage "${worker:?}" --receipt "${receipt:?}" --public "${public:?}" \
    --boot "${boot:?}" --registry "${registry:?}" --output "${lab:?}"
  CELLS_TEST_FIRECRACKER="$lab" ./check project-reader
)
```

The first phase issues disposable client identities, uses a simulated
multi-Cell worker and checks the private API and one-tool launcher.
The test covers a sibling project, a same-named project on another
runner, a lost issuance reply, competing withdrawals, expiration and
retirement. The second phase boots one real offline Firecracker Cell
twice. The reader keeps access across controller and guest restart.
Deleting the Cell must deny the reader before the project changes
revision. Cleanup verifies disk and unit removal, released quota and
withdrawn grants. The standard stack uses its existing launcher.

### Verify a one-use synthetic check

Use the [stack prerequisites](#verify-the-combined-compute-stack), the
[signed ARM64 inputs](#verify-agent-terminals-in-firecracker) and an
unused private `lab` directory. Run from this repository on the
Apple silicon lab machine. Keep existing fixtures separate.

```bash
(
  set -euo pipefail
  python3 -B tests/firecracker/prepare.py --with-lifecycle --with-secrets \
    --stage "${worker:?}" --receipt "${receipt:?}" --public "${public:?}" \
    --boot "${boot:?}" --registry "${registry:?}" --output "${lab:?}"
  CELLS_TEST_FIRECRACKER="$lab" ./check secrets
)
```

The test creates temporary identities, an independent ledger and two
diskless outer hosts in sequence. It first checks the fixed verifier
directly. Then a linked member approves work for a named runner over
mutual TLS. The test exercises the MCP tools, revocation, expiry,
controller restart, conflicting requests, a lost reply and a malformed
receipt. It checks the ledger, journals, serial output and halted
scratch disks for a synthetic marker. Each Cell must release its unit,
disk and reservation.

Only the test supervisor generates the value. The test never needs an
external secret provider, a public endpoint or a live worker.

### Verify the combined compute stack

For one repeatable run, set `CELLS_TEST_PG_IMAGE` as above and
`CELLS_TEST_HYBRID_CURL` to the absolute path to a curl with TLS 1.3 and
X25519MLKEM768 support. With Cargo dependencies cached, run
`./check stack`. The command builds the controller, link, web binaries
and MCP with `sandbox,probe` under `target/stack`, then runs Chromium with a
temporary frontend export. Existing debug clients and `dist` stay intact.
The first build takes longer. Subsequent runs reuse the isolated target.

This includes task submission, portal, sandbox and compute coverage with
direct HTTPS checks. The test restarts its own controller to withdraw
internet and project approvals. It checks that a linked runner can still
disconnect an existing project after withdrawal. It exercises real
PostgreSQL and container processes, with simulated VM networking.
The stream checks compare idle, active, missing and mismatched worker
readings, including a fresh agent after project approval is removed.
The pinned archive and large-transfer fixtures remain separate.

Run `./check relay` separately with the same local PostgreSQL image.
It starts two real encrypted worker links with simulated supervisors.
It verifies that a split stream is counted once and that a missing,
mismatched or contradictory reply cannot become a zero count. The stack
and relay suites share ports and each needs its own database lifetime.

Set `CELLS_TEST_COMPUTE=1` with the sandbox build to exercise two
dedicated runners and three simultaneous Cells. This option runs on its
own or alongside `CELLS_TEST_SANDBOX=1`. The controller, PostgreSQL and
MCP clients are real. An in-memory worker simulates the guests. The test
opens fresh journals, looks up a launch by its original request ID,
checks cross-runner denial and verifies that retries cannot repeat commands
or create extra Cells. It checks the ledger again after deletion.

### Include a pinned project

After the builds above, use a workspace-enabled MCP binary for this run.

```sh
(cd ../cells-mcp && cargo build --locked --features workspace)
CELLS_TEST_PG_IMAGE=your-local-image-id CELLS_TEST_PROJECT=1 python3 -B tests/stack.py
(cd ../cells-mcp && cargo build --locked)
```

The test uses a second isolated container per job with no network or host
mounts. It exercises a pinned Git snapshot, an offline PostgreSQL fixture,
chunked uploads and downloads, duplicate refusal and status after restart.
A loopback relay drops encrypted replies after both source chunks and
one artifact chunk. The test checks the exact upload operation count,
the new artifact request key, and the recovered bytes.
A failing shell script exercises a verbose log, early exit, stdin closure,
a damaged download and incomplete deletion evidence. Containers supply
the test dependencies and simulate guest operations. Standard microVM
images still need their own acceptance run.

Add `CELLS_TEST_LARGE_PROJECT=1` alongside `CELLS_TEST_PROJECT=1` for a
maximum chunk-count run. It sends 171 upload and 684 download requests,
checks all four digests and verifies quota release. The fixture caches
each exported file inside the simulator to avoid timing Docker startup
for every chunk. Its latency does not predict real VM or WAN performance.

### Verify durable tasks and personal login

Build the management integration dependencies above, including the portal.
Use a private temporary build directory so the local console stays intact.

```sh
(cd ../cells-mcp && cargo build --locked --features workspace)
cargo build --locked --bin cells-portal
export CELLS_TEST_DIST="$(mktemp -d)"
npm run build -- --outDir "$CELLS_TEST_DIST"
CELLS_TEST_PG_IMAGE=your-local-image-id CELLS_TEST_TASKS=1 CELLS_TEST_PORTAL=1 python3 -B tests/stack.py
(cd ../cells-mcp && cargo build --locked)
```

Use the sibling cells-mcp checkout containing `observe-offline.sh` and
`verify-offline.sh`. This test creates disposable identities for two
owners and five agents. The first owner has four pinned projects with
separate submitters, runners and private journals. The service fixture
requires Perl with IO::Socket::INET in the PostgreSQL image. It performs
one HTTP GET over loopback on the approved port 3001 inside a
network-disabled container. It rejects port overrides (including 8080),
checks the audit transitions, then cancels a fresh task with unused access.
The manager checks unused, consumed and withdrawn permissions throughout.
The worker and private TAP are simulated.
Submission exits before the executor starts. The fixture checks queued
cancellation, replay, scope, event history, paging and verified deletion.
Chromium follows a signed code flow via an isolated HTTPS issuer and
private test ingress. It checks wrong-group refusal, the saved report,
direct cross-owner denial and sign-out. It also tests the workspace
switcher, actor-specific journals, operator Cell creation and deletion,
rejected operator drain, and admin drain and resume. The guest is simulated. This
does not provision or verify a live OIDC provider, routing or a microVM.

To add a real planner workload to that isolated run, first follow the
[signed planner verification](https://github.com/bitop-cells/cells-mcp#offline-planner)
with runner `work-runner`. Set `CELLS_TEST_PLANNER` to the absolute verified
bundle directory and `CELLS_TEST_PLANNER_SHA256` to the approved
`plan_sha256`. The fixture creates a separate disposable submitter and
runner. It requires Linux amd64 execution support in Docker. Only this
application test enables execution on the isolated worker's work volume.
The fixture checks the pinned plan, verified upload chunks, the placement
report and cleanup. Do not point it at a live project or journal.

Host details show the Cells allocation on every worker. An optional hardware
reading shows online CPU count, usable memory in GiB and the primary NVMe
size in decimal TB. These numbers include capacity outside the Cells pool.
Older workers omit this reading. A missing or invalid reading leaves the
allocation and admission status visible.
