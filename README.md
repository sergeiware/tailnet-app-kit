# tailnet-app-kit

Shared code for internal web apps served only through `tailscale serve`: the member helpers that
give an app its security headers, `/healthz` and loopback bind; the generators for its systemd user
unit, health timer, macOS LaunchDaemons and portal registry row; the health probe; the Serve route
writer; and the conformance check.

An app commits one declaration, `webapp.toml`, with only values that are the same on every host:

```toml
id = "fleet-ops"
title = "Fleet operations"
short_name = "Fleet ops"
health = "/healthz"
dependencies = ["pr-cache"]
theme_color = "#0f172a"
background_color = "#0f172a"
start = ["uv", "run", "fleet-ops", "serve"]
health_failures_before_restart = 3
poll_interval_seconds = 30
max_backoff_seconds = 300
```

Each host keeps a private binding file with the values that name a host, a path or a port:

```toml
[host.example-host]
state_root = "~/.local/state/tailnet-app-kit"
registry = "/srv/portal/apps.yaml"

[[app]]
app = "fleet-ops"
port = 8520
machines = ["example-host"]
repo_path = "/srv/fleet-ops"
alert_command = "/usr/local/bin/alert"
```

## Start a new app from the template

The package carries a copier template (`copier.yml` and `template/`) that creates a conforming
app: `webapp.toml`, `icons/app.svg` with its generated icons, a FastAPI server and a Vite page built
on this kit with live refresh, the app's own tests, and `docs/procedures/<id>-deploy.md`.

```sh
copier copy --data app_id=example-app --data port=8520 <path-or-url-of-tailnet-app-kit> example-app
cd example-app
npm install
npm run build
uv sync
uv run pytest
npm test
```

`app_id` must be a lowercase slug (`^[a-z][a-z0-9-]{1,30}$`) and `port` an integer from 1024 to
65535; any other value fails the render naming it. The port goes into the deploy procedure's host
binding row and the Vite dev proxy, never into `webapp.toml`. The rendered app pins
`tailnet-app-kit` and `@tailnet-app-kit/core` to `kit_tag` from `kit_repository`; answer
`kit_path` with a local checkout to depend on that instead. Among the rendered tests, one starts
the app on a free port behind a stand-in for Serve under `/<id>/` and runs `tailnet-app-kit check`
against it, and the repo clauses are marked, so `tailnet-app-kit check --repo` passes on a fresh
render.

The render test renders the template, installs and builds the app, runs its Python and JavaScript
tests and `check --repo`, and checks that a bad id or port is refused. It needs Node, npm and uv,
and the JavaScript half installed in the package:

```sh
npm ci
uv run pytest tests/test_template.py
```

## Commands

| Command | What it does |
|---|---|
| `tailnet-app-kit generate --declaration webapp.toml --binding web-apps.toml --machine example-host --out DIR` | Writes the unit, the health service and timer, both LaunchDaemons and the registry row. A second run changes no byte. |
| `tailnet-app-kit serve apply --app fleet-ops --binding web-apps.toml --machine example-host` | Adds the app's `/<id>` route through tailscaled's LocalAPI with a conditional write, under a host-wide lock. |
| `tailnet-app-kit serve remove --app fleet-ops --binding web-apps.toml --machine example-host` | Removes the route the same way. |
| `tailnet-app-kit registry apply --app fleet-ops --binding web-apps.toml --machine example-host` | Adds or replaces the app's row in the portal registry file named by the host's `registry` key, under the same host lock. Other rows keep their content and order, and a second run changes no byte. Exits 2 when the file is not a list of rows, holds a duplicate id or path, or the app's checkout declares another id; 3 when another row owns the app's path; and 4 when the lock is held. The file keeps its mode. |
| `tailnet-app-kit registry remove --app fleet-ops --binding web-apps.toml --machine example-host` | Removes the app's row the same way. |
| `tailnet-app-kit health-probe --app fleet-ops --binding web-apps.toml --machine example-host` | Probes `/healthz`, counts consecutive failures, restarts the app and alerts once per failure streak. |
| `tailnet-app-kit icons [--check] [--dir APP]` | Generates the icon set from `icons/app.svg` beside it with the `@vite-pwa/assets-generator` `minimal-2023` preset: `favicon.ico` (48 px), `favicon.svg`, `apple-touch-icon.png` (180 px), PWA icons at 64, 192 and 512 px and a 512 px maskable icon. `--check` regenerates into a temporary directory and exits 1 naming each committed file that differs or is missing. It runs the npm package's `tailnet-app-kit-icons`, so the app needs `@tailnet-app-kit/core` installed; the generated icons are committed, so a serving host needs no Node. |
| `tailnet-app-kit check --repo --binding web-apps.toml --machine example-host` | Runs the app's own test suite with the `tailnet_app_kit.pytest_plugin` plugin and writes `repo-receipt.json`. A test marked `@pytest.mark.tailnet_app_kit_clause("WA-5")` proves that clause; a repo clause with no marked test fails. `--test-command` runs another suite instead, such as vitest with the package's reporter ([Repo clauses in a Node app](#repo-clauses-in-a-node-app)). |
| `tailnet-app-kit check --host --app fleet-ops --binding web-apps.toml --machine example-host` | Runs the host clauses on the serving host and writes `host-receipt.json`. WA-13 passes when the registry file holds the generated row and the shell, found through the live Serve route `/`, lists the app as healthy in its `/api/apps`. |
| `tailnet-app-kit check https://example-host.tailnet.example/fleet-ops/ --out conformance.json` | Fetches both receipts through the app's route, runs the remote clauses, writes `remote-receipt.json` beside the record, then the record with one merged result per clause WA-1 to WA-16, and judges WA-17. |

`serve apply` and `serve remove` exit 3 when another upstream owns the path or the port, 4 when the
host lock is held, 5 when the Serve config changed outside the command, 6 when the write or its
check failed and the command undid its own field, 7 when that undo failed, and 8 when the LocalAPI
socket is missing or not writable.

`check --host` currently uses systemd user units only; it has no launchd or other service-manager
check path. Its restart and forced-crash probes share one lock per user unit, using the existing
file-lock mechanism. Only these disruptive probes hold the lock. Another check waits up to
60 seconds; `--lock-timeout SECONDS` changes that bound. A timeout fails the probes without
changing the unit. A unit already down when the probes begin stays down and fails the check.
Before each restart or forced crash, the check runs `systemctl --user reset-failed <id>.service`
so repeated checks do not exhaust the unit's start limit. Each probe restores an active unit
in a `finally` guard if it leaves the unit down, including on a Python exception or keyboard
interrupt. A failed recovery fails the check and prints the unit and the repair commands:
`systemctl --user reset-failed <id>.service && systemctl --user start <id>.service`.
The guard cannot run after an uncatchable process kill or host shutdown.

## Deploying the portal shell

The portal shell is the one app served at the root route `/`. Its binding row sets
`root = true`, and its declaration's `id` is `portal`:

```toml
[[app]]
app = "portal"
port = 8501
machines = ["example-host"]
repo_path = "/srv/portal"
alert_command = "/usr/local/bin/alert"
root = true
```

`serve apply` and `serve remove` then write and remove `/` instead of `/<id>`, and `check --host`
judges WA-2 and WA-9 against `/`. Validation refuses `root` on any other app's row, so a member app
can never take over the root route. If a gateway on the host stands before the shell, name its loopback
port with `front_port` in the same row: `/` then maps to the gateway, while the unit and the health
probe keep `port`. Only the HTTPS listener on port 443 is read or written, so a `/` on another
listener stays as it is. The shell serves the registry itself, so `generate` writes no
registry row for it.

To check an app served at `/` from outside its host, supply its declared id:

```bash
tailnet-app-kit check https://example-host.tailnet.example/ --app portal --out conformance.json
```

Without `--app`, the URL must still name a `/<id>/` path. For a pathed URL, an explicit
`--app` must match the path's id; a mismatch exits 2. WA-4 checks assets under the site's
base path (`/` or `/<id>/`), and local assets must answer 200. WA-12 reports that same
prefix and still refuses explicit ports except on loopback hosts. Redirects and sign-ins
still fail WA-3, and `/healthz` must name the supplied app.

## Retiring and re-enabling an app

Setting `enabled = false` in an app's binding row retires it: the deploy disables and masks
`<id>.service`, removes its `/<id>` route with `serve remove` and its registry row with
`registry remove`. A masked
unit cannot start, so before re-enabling a retired app run `systemctl --user unmask <id>.service`,
then set `enabled = true` and deploy again.

## In a FastAPI app

```python
from fastapi import FastAPI
from tailnet_app_kit.member import attach_member, run_member

app = FastAPI()
attach_member(app, "webapp.toml")

if __name__ == "__main__":
    run_member(app)
```

`run_member` refuses any bind address that is not loopback. The FastAPI half needs the `fastapi`
extra: `uv add "tailnet-app-kit[fastapi]"`.

`attach_member` also refuses, with 403, the requests a hostile web page could send to the app:

- a request whose `Host` is not a name of the app, which stops DNS rebinding. Allowed names are
  loopback, any IP address, this machine's tailnet name (asked from tailscaled, full or short) and
  the names in `TAILNET_APP_ALLOWED_HOSTS`, separated by commas.
- a write or a websocket from another site. A browser's `Sec-Fetch-Site: same-origin` passes, and
  so does an `Origin` that is an allowed name. A program that sends neither header passes.

Behind a proxy that rewrites `Host` but keeps the public `Origin`, set `TAILNET_APP_ALLOWED_HOSTS`
to the public name in the app's binding `environment` if its pages open websockets or must work in
browsers that do not send `Sec-Fetch-Site`. An app that is not a member can use the same check:
`app.add_middleware(tailnet_app_kit.request_guard.RequestGuard, allowed_hosts=[...])`.

## In a Node server

The npm package `@tailnet-app-kit/core` is the JavaScript half, built from the same repository.
Its header and field values come from `js/contract.json`, which is rendered from the Python
`contract` module (`python -m tailnet_app_kit.jscontract js/contract.json`) and tested against it.

```js
import { createServer } from "node:http";
import { listenMember, memberHandler } from "@tailnet-app-kit/core/member";

const server = createServer(memberHandler("webapp.toml", appHandler));
await listenMember(server);
```

`memberHandler` answers `/healthz` and the receipts route, sends the security headers on every
response (an error the handler throws becomes a 500 that still carries them) and writes the pid
file. `healthHandler` and `securityHeaders` are exported on their own too. `listenMember` refuses
any bind address that is not loopback.

## Repo clauses in a Node app

A Node app proves its repo clauses with vitest. Mark each test with the clauses it proves through
`clauses(...)` from `@tailnet-app-kit/core/vitest-reporter`:

```js
import { test } from "vitest";
import { clauses } from "@tailnet-app-kit/core/vitest-reporter";

test("every response carries the security headers", clauses("WA-5"), async () => {
  // ...
});
```

Then point `check --repo` at vitest with the package's reporter:

```sh
tailnet-app-kit check --repo --binding web-apps.toml --machine example-host \
  --test-command "npx vitest run --reporter=default --reporter=@tailnet-app-kit/core/vitest-reporter"
```

The reporter writes the same report as the pytest plugin, so a clause passes only when every test
marked for it passed. A skipped marked test counts as a failure. An app with both a Python and a
Node suite runs both in one `--test-command`; a failure on either side fails the clause.

## In a Vite frontend

```js
// vite.config.js
import { memberConfig } from "@tailnet-app-kit/core/vite";

export default memberConfig({ apiPort: 8520 });
```

`memberConfig` reads `webapp.toml` and sets `base: "/<id>/"`. Its build emits
`manifest.webmanifest` from the declaration (`name`, `short_name`, `start_url: "."`,
`scope: "."`, `display: "standalone"`, the two colours and the icons), copies the committed icon
set from `icons/`, and adds the manifest, icon and `theme-color` tags to `index.html`. It
registers no service worker and fails the build if a service-worker plugin sits beside it, if a
declaration key is missing or invalid, or if an icon was never generated. `apiPort` proxies
`/<id>/api` and `/<id>/healthz` to the API server in development, without the prefix.

## Live data

`attach_live` serves a view's data from one cached reader, so the number of open tabs never
changes how often the upstream is read:

```python
from tailnet_app_kit.live import CachedReader, attach_live

attach_live(app, CachedReader(read_prs, interval_seconds=30))
```

`GET /api/events` is a `text/event-stream` that sends a `state` event after each new read of the
cache, a `: ping` comment at least every 15 s in between, and an `upstream-error` event, keeping
the stream open, when the read raises. `GET /api/state`
answers the same payload (`data`, `version`, `age_seconds`) for the poll fallback, or 503 with
`stale: true` when the read fails; `?refresh=1` re-reads at once, and concurrent refreshes share
one read.

In the browser, `createLiveClient` from `@tailnet-app-kit/core/client` follows that stream:

```js
import { createLiveClient, formatAge } from "@tailnet-app-kit/core/client";

const live = createLiveClient({
  pollIntervalSeconds: 30,
  maxBackoffSeconds: 300,
  onChange: ({ data, stale, ageSeconds }) => render(data, stale, formatAge(ageSeconds)),
});
live.start();
```

It resolves `api/events` and `api/state` against the page's base URL, so they carry the `/<id>/`
prefix. While the stream is down it polls `api/state` every `pollIntervalSeconds` and reopens the
stream on each poll, returning to SSE as soon as it answers. When a read fails it keeps the last
data, marks it stale and retries after 1, 2, 4 ... seconds up to `maxBackoffSeconds`. `refresh()`
fetches at once and resets the age. Pass the declaration's `poll_interval_seconds` and
`max_backoff_seconds`.

Apps carry no refresh button. The client refetches once, even when `visibilitychange`, `pageshow`
(restored from the back-forward cache) and `online` fire together after a return, and replaces the
data in place so scroll position and open items stay. After every return or `refresh()` it
dispatches a `tailnet:refresh` event on `window` (`REFRESH_EVENT`), so an app with its own cache,
such as react-query, can invalidate it.

`attachPullToRefresh` from `@tailnet-app-kit/core/pull` adds the pull-down gesture for the
installed app only (standalone display mode); in a browser tab it does nothing, because the browser
has its own. It refetches data and never reloads the page. Real iPhone behaviour is unconfirmed.

`createUpdateGate` from `@tailnet-app-kit/core/update` holds a waiting service-worker update (use
`registerType: "prompt"`) until nothing is focused, no form is marked `data-unsaved`, no dialog is
open, and the page is hidden or just opened. It saves the path and scroll position first and
`restorePlace()` puts them back after the reload. After 10 minutes of waiting it calls `onNotice`
so the app can show a "New version ready" line.
