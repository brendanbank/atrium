# Published image and the host extension contract

Atrium is consumed as a **base Docker image**: a host project lives in its own
repo, `FROM`s the published atrium image, and adds bespoke functionality
through declared extension points without editing atrium files. This document
describes what gets published, where, how it's tagged, and the contract a host
app implements.

**Fast on-ramp for new hosts**:

```sh
npx @brendanbank/create-atrium-host casa-del-leone
cd casa-del-leone && cp .env.example .env && make dev-bootstrap
```

`make dev-bootstrap` here is the **host's own** target (emitted by the
scaffolder: clean + up + migrate + seed admin + seed bundle, no
1Password dependency). Atrium parent's `Makefile` happens to define a
target with the same name as an operator-laptop convenience for
working on atrium itself; it's not intended for host repos and pulls
secrets from a `1Password atrium dev` vault item that hosts won't
have. Same name, different contracts — run it from the host repo
directory.

The scaffolder ([`packages/create-atrium-host`](../packages/create-atrium-host/))
emits a working repo wired against the published image and the host SDK
packages. Use it for any vanilla host shape; drop down to the manual
walkthrough below only for non-default layouts (multiple host packages,
custom alembic shape, retrofit of an existing app).

For a worked example that exercises every extension point, see
[`examples/hello-world/`](../examples/hello-world/). For a step-by-step
walkthrough of standing up a fresh host project from nothing — including
the retrofit playbook for moving an existing app onto atrium — see
[`new-project/`](new-project/) ([`README.md`](new-project/README.md) for
humans, [`SKILL.md`](new-project/SKILL.md) for AI agents). For the
"I want X — which API gives me that?" map across every registry hook
and backend extension point, see
[`host-integration-patterns.md`](host-integration-patterns.md). For the
live-reload, GHCR pull access, and security-CI configuration that
host integrations converge on, see
[`host-dev-recipe.md`](host-dev-recipe.md). For the per-release
extension surface (which versions added which registry hooks, when the
SSE wire format changed, when something was soft-deprecated), see
[`compat-matrix.md`](compat-matrix.md). For the stability classification
of the Mantine theme tokens host bundles inherit (which `--mantine-*`
custom properties atrium commits to keeping stable, which are
override-friendly through `BrandConfig`, and which are internal), see
[`theme.md`](theme.md). For the shared `common.*` i18n key set host
bundles can read via `__atrium_t__`, see
[`host-i18n.md`](host-i18n.md).

---

## Image catalogue

| Image                       | Built from                | Roles                                                    |
|-----------------------------|---------------------------|----------------------------------------------------------|
| `ghcr.io/<org>/atrium`      | `Dockerfile` `runtime`    | api, worker, **and** the SPA static-file server (one image, one process per role) |

The same image runs both the FastAPI ASGI app and the APScheduler worker —
the host's compose overrides the CMD per service:

- api: `uvicorn app.main:app --host 0.0.0.0 --port 8000` (image default)
- worker: `python -m app.worker`

The api process serves both atrium's HTTP routes and the prebuilt SPA from
`/opt/atrium/static` via Starlette `StaticFiles` (with React-Router-style
fallback to `index.html`). One origin, one process — no separate nginx /
web container is needed.

**Breaking change in v0.10**: prior releases published `atrium-backend` and
`atrium-web` as two separate images. They have been merged into a single
`atrium` image. The frontend nginx layer is gone; FastAPI serves the SPA
itself. Update your compose / Dockerfiles per the patterns below.

## Tagging scheme

The image is published **only** on a `vX.Y.Z` git tag. One tag push produces
these registry tags:

- `X.Y.Z` — fully pinned
- `X.Y` — auto-uptake patch releases
- `X` — auto-uptake minor releases
- `latest`

There is **no** rolling `edge` tag and **no** per-commit `sha-…` tag. Master
commits are not published — every published artifact corresponds to a
deliberate version bump. Pin to `X.Y` in production for patch uptake; pin to
`X.Y.Z` for fully deterministic deploys.

The image is built for `linux/amd64` and `linux/arm64`.

### Tags are mutable; digests are not

Even `X.Y.Z` is a **moving pointer**. A tag names one version of atrium's
own code, but the image under it also contains a Debian userland that keeps
accruing CVEs after release day. So `publish-images.yml` re-publishes the
current release tag **every Monday** (05:00 UTC): same source, rebuilt
against today's Debian archive, and the `X.Y.Z` / `X.Y` / `X` / `latest`
tags all move onto the new digest.

Concretely: `v0.28.0` shipped `openssl 3.5.6`, Debian released `3.5.7` a few
days later, and every consumer of the immutable-looking `0.28.0` tag kept
pulling the vulnerable build until it was rebuilt (issue #239).

What this means for a host project:

- **Pin to a tag, not a digest**, unless you have a specific reason to
  freeze bit-for-bit. A `FROM ghcr.io/<org>/atrium@sha256:…` never picks up
  a security rebuild, and no alert in this repo will tell you that.
- **Re-pull on deploy.** `docker compose pull` before `up -d`; a cached
  local `0.28.0` is not necessarily the current `0.28.0`.
- **Don't add your own `apt-get upgrade`** on top of the base image. It
  papers over a stale base for one build and then rots the same way. If a
  rebuild looks overdue, say so on the atrium issue tracker instead.

Two CI guards keep this honest, because the failure mode is a rebuild that
*looks* like it worked: the publish job fails if the image it just pushed
still has upgradable Debian packages (a warm buildx cache would otherwise
restore the old `apt-get upgrade` layer), and `security.yml` Trivy-scans the
**published** tag weekly — the artifact consumers pull, not a freshly built
one.

## Using atrium as a base image

A host project's `Dockerfile` (one image extending atrium with both backend
and frontend host bits baked in):

```dockerfile
# Build the host SPA bundle.
FROM node:26-alpine AS frontend-builder
WORKDIR /app
RUN npm install -g pnpm@10.33.1
COPY frontend/package.json frontend/pnpm-lock.yaml* ./
RUN pnpm install --frozen-lockfile
COPY frontend/ ./
RUN pnpm build

# Extend atrium with the host backend package + the built bundle.
ARG ATRIUM_IMAGE=ghcr.io/<org>/atrium:1
FROM ${ATRIUM_IMAGE}

USER root
COPY ./host_app /opt/host_app
RUN /opt/venv/bin/python -m ensurepip --upgrade \
 && /opt/venv/bin/python -m pip install --no-cache-dir /opt/host_app
# Bundle lands at /opt/atrium/static/host/main.js — set
# system.host_bundle_url=/host/main.js so atrium dynamic-imports it on boot.
COPY --from=frontend-builder /app/dist /opt/atrium/static/host
USER app
```

Don't list atrium's own runtime stack (FastAPI, SQLAlchemy, fastapi-users,
Alembic, ...) in the host package's dependencies; the image already pins
them, and pip will happily re-resolve them. In particular, never depend
on `fastapi-users[sqlalchemy]` or `fastapi-users-db-sqlalchemy`: that
adapter pins `sqlalchemy<2.1`, so pip would quietly downgrade the
image's SQLAlchemy 2.1 to 2.0. Atrium ships its own adapter
(`app.auth.db.SQLAlchemyUserDatabase`) instead.

A host project's `docker-compose.yml`:

```yaml
services:
  api:
    image: ghcr.io/your-org/host-app:1.0.0   # built from your Dockerfile above
    environment:
      ATRIUM_HOST_MODULE: host_app.bootstrap
      DATABASE_URL: mysql+aiomysql://app:secret@mysql/app
      JWT_SECRET: ${JWT_SECRET}
    ports:
      - "8000:8000"
    depends_on: [mysql]

  worker:
    image: ghcr.io/your-org/host-app:1.0.0
    command: ["python", "-m", "app.worker"]
    environment:
      ATRIUM_HOST_MODULE: host_app.bootstrap
      DATABASE_URL: mysql+aiomysql://app:secret@mysql/app
      JWT_SECRET: ${JWT_SECRET}

  mysql:
    image: mysql:8.4
    environment:
      MYSQL_DATABASE: app
      ...
```

Add an edge proxy (Caddy, nginx, Cloudflare, your VM's existing terminator)
in front of the api for TLS in production. The api speaks plain HTTP on
:8000 by design — no built-in TLS.

See [Operational notes](#operational-notes) for the full env-var split between
build-time secrets, runtime env vars, and the `app_settings` table.

---

## Backend extension contract

Atrium imports a single host module on startup, named by the
`ATRIUM_HOST_MODULE` environment variable:

```bash
ATRIUM_HOST_MODULE=host_app.bootstrap
```

The module exports two optional callables:

```python
# host_app/bootstrap.py
from fastapi import FastAPI

from app.host_sdk.worker import HostWorkerCtx

def init_app(app: FastAPI) -> None:
    """Called once during create_app(), after every atrium router is
    included and before the ASGI app starts serving."""
    from .router import router
    app.include_router(router)

def init_worker(host: HostWorkerCtx) -> None:
    """Called once during worker startup, after register_builtin_handlers()
    and before scheduler.start().

    ``host`` exposes:
      - ``host.scheduler`` — the APScheduler instance for recurring
        ``add_job(...)`` ticks.
      - ``host.register_job_handler(kind=..., handler=..., description=...)``
        — the typed equivalent of importing the internal
        ``app.jobs.runner.register_handler``. Atrium logs the
        registration and warns on duplicate ``kind`` registrations.
        Pass ``max_attempts=N`` (since 0.31) to opt the kind into
        runner-level retries with backoff.
    """
    from .handler import my_handler

    host.register_job_handler(
        kind="my_kind",
        handler=my_handler,
        description="Drain my_kind scheduled_jobs rows",
    )
    host.scheduler.add_job(my_tick, "interval", seconds=60)
```

**Ordering guarantees**:

- Atrium's routers, namespaces, and built-in handlers are all registered
  *before* the host module is imported, so `init_app` and `init_worker`
  can read atrium state safely.
- `init_app` runs **before** the SPA static mount is attached, so a host
  router registered at `/api/foo` (or anywhere else) wins over the static
  catch-all.
- ImportError at startup is intentionally loud — the operator opted in
  by setting the env var, so a typo or missing dep should fail startup
  rather than silently launch atrium without the host.
- A module that defines neither callable is allowed (import side-effects
  alone are sufficient); atrium logs `host.init_app.absent` /
  `host.init_worker.absent` in that case.

### What the host can register

Through the registries atrium already exposes:

- **Routers** — `app.include_router(my_router)` from `init_app`.
  The host's router prefix MUST start with `/api/...` so the SPA owns
  un-prefixed URL space (atrium issue #89). The matching frontend
  fetches use `/api/<your-name>/...`. Atrium does NOT auto-prefix host
  routers — the host owns its full path.
- **App-config namespaces** — `register_namespace("my_ns", MyModel, public=False)`
  from `app.services.app_config`. Reaches the admin UI at
  `/admin/app-config` automatically. **Call this at module-import
  time** (top-level of `bootstrap.py`), not inside `init_app`:
  atrium's worker process also imports the bootstrap module but
  doesn't run `init_app`, and `NAMESPACES` lives in a module-level
  dict that's per-process. A namespace registered inside `init_app`
  raises `KeyError` from any `get_namespace(session, "my_ns")` in
  worker-registered handlers.
- **Job handlers** — `host.register_job_handler(kind="my_kind",
  handler=handler, description="...")` from `init_worker(host)`. The
  runner dispatches `scheduled_jobs` rows to registered handlers;
  unknown `job_type` values are cancelled with a loud `last_error`
  rather than retried indefinitely. A handler that raises has its
  work rolled back and the row marked FAILED — one try by default,
  or `max_attempts=N` (since 0.31) for retries at 60s / 5min / 15min,
  with `app.jobs.runner.PermanentJobError` as the "don't bother
  retrying" signal. Atrium logs every registration
  (`host.job_handler.registered`) and warns on duplicate `kind`
  registrations (`host.job_handler.duplicate`). Importing the
  internal `app.jobs.runner.register_handler` directly still works
  but is no longer the recommended path.
- **APScheduler jobs** — `host.scheduler.add_job(...)` from
  `init_worker(host)`.

### Permission seeding

Two ways, same logic. Both live in `app.auth.rbac_seed`. Atrium auto-grants
every newly seeded permission to `super_admin` (matching the seed pattern in
its own `0001_atrium_init`); unknown role codes in `grants` are skipped with
a warning.

**Migration form** (recommended for static permissions):

```python
# host_app/alembic/versions/0001_my_init.py
from alembic import op
from app.auth.rbac_seed import seed_permissions_sync

def upgrade() -> None:
    op.create_table("my_thing", ...)
    seed_permissions_sync(
        op.get_bind(),
        ["my.read", "my.write"],
        grants={"admin": ["my.write"]},
    )
```

**Runtime form** (for permissions discovered at startup, e.g. plugin-loaded):

```python
# host_app/bootstrap.py
async def _seed():
    async with get_session_factory()() as session:
        await seed_permissions(
            session,
            ["my.read", "my.write"],
            grants={"admin": ["my.write"]},
        )
        await session.commit()
```

The atrium lifespan is a single context manager; calling
`app.add_event_handler("startup", _seed)` from `init_app` works in current
FastAPI but emits a deprecation warning. **Use the migration form** unless
you need runtime discovery — it sidesteps the lifespan-vs-events conflict
and matches the schema-shaped nature of permissions.

### Personal Access Tokens (PATs)

PATs are enabled by default in atrium (`pats.enabled = True`). Host
apps don't have to do anything to support them: your routes get the
same `request.user` and the same `require_perm(...)` checks regardless
of whether the caller authenticated via the cookie + 2FA flow or via a
`Authorization: Bearer atr_pat_…` header. The PAT middleware mounts
upstream of the route handlers and sets the same `Principal` on the
request scope — `principal.auth_method` is `"pat"` (or
`"service_account_pat"`) when you want to branch, but you usually
shouldn't have to.

PATs respect host-registered permissions automatically. Any permission
seeded via `seed_permissions_sync` / `seed_permissions` (above) appears
in the user's scope picker on **Profile → Tokens** as soon as the user
holds it, and a super-admin granted `auth.pats.admin_read` sees every
host permission show up in the **Admin → Tokens** filters. There's no
host-side wiring step — registering the permission is the integration.

The audit + rate-limit infrastructure is platform-owned too: PAT
creation, rotation, revocation, and use are recorded in `audit_log`,
with use-events sampled at the rate set by
`pats.use_audit_sample_rate`. Per-token rate limits default to 600
req/min and are tunable through `/admin/app-config`. PAT-authed
requests are subject to maintenance mode like every other request —
this is by design (see issue #112 §13). If a host app needs an
automated caller to keep working during maintenance, add the path to
`MaintenanceMiddleware`'s allow-list rather than working around the
PAT layer.

---

## Frontend extension contract

Atrium exposes six registries for the SPA. The host populates them at
runtime by serving a JS bundle that atrium dynamically imports on boot.

### How the loader works

1. Set `system.host_bundle_url` via the admin UI (or write directly to
   `app_settings`). Example: `/host/main.js`. The admin API only accepts
   a same-origin path (`/...`, no scheme, no `//`): the bundle runs as
   JavaScript in every browser, super_admins included, so an admin must
   not be able to point it at a server they control. A dev-server URL
   such as `http://localhost:5174/main.js` still works when written
   directly (the hello-world `seed_host_bundle` script does this), and
   is left alone by later admin saves that don't change it.
2. On SPA boot, atrium fetches `/app-config`, reads `host_bundle_url`,
   and `await import(url)` before mounting React.
3. The host bundle's import-time side-effects call
   `window.__ATRIUM_REGISTRY__.register*` to populate the registries.
4. Atrium mounts React; `<App />` reads `getRoutes()`, `<AppLayout />`
   reads `getNavItems()`, `<AdminPage />` reads `getAdminTabs()`,
   `<HomePage />` reads `getHomeWidgets()` — all populated.

Bundle-load failure is non-fatal: the SPA still renders, just without the
host extensions. The error is logged so a fat-fingered URL is findable in
the browser console.

The host bundle is served from atrium's own static mount — copy the built
`dist/` into `/opt/atrium/static/host/` in your Dockerfile, and the api
container serves it at `/host/...` (same origin as the SPA, so no CORS).

### The registries

```ts
// All seven render-time registries plus the SSE event tap, exposed
// on window.__ATRIUM_REGISTRY__:
registerHomeWidget({ key, render })           // Card on the home page.
registerRoute({ key, path, element,           // Adds a <Route> in the
                requireAuth?, layout? })       //   app router.
registerNavItem({ key, label, to, icon?,      // Sidebar link.
                  condition? })
registerNavGroup({ key, label, icon?,         // Collapsible top-level
                   condition?, order?,        //   sidebar parent (sibling
                   children })                //   of Home / Notifications /
                                              //   Settings / Admin).
registerAdminTab({ key, label, icon?,         // Sidebar entry inside
                   perm?, section?,           //   the Admin (default)
                   order?, render })          //   or Settings group.
registerProfileItem({ key, slot?,             // Card on /profile.
                      condition?, render })
registerNotificationKind({ kind, render,      // Per-kind rendering for
                           title?, href? })   //   the bell + inbox.
subscribeEvent(kind, handler)                 // Tap into atrium's
                                              //   SSE stream; handler
                                              //   receives {kind,payload}.
```

- `registerRoute`'s `requireAuth` defaults to `true`; `layout` defaults to
  `'shell'` (wraps in atrium's `AppLayout`). Set `layout: 'bare'` for a
  full-bleed page (e.g. a public landing).
- `registerNavItem`'s `condition: ({ me }) => boolean` lets host nav items
  appear conditionally (e.g. only for users holding a particular
  permission).
- `registerNavGroup` bundles several top-level routes under one
  collapsible parent in the main sidebar — sibling of Home /
  Notifications / Settings / Admin. Each child is a nav-only leaf
  `{ key, label, to, icon?, condition?, order? }` whose route is
  registered separately via `registerRoute`. The group itself accepts
  an optional `condition` that hides the whole group + every child in
  one shot. Empty groups (children empty, or all gated out) hide
  themselves. Available since atrium 0.26. For grouping admin/settings
  tabs *inside* the Admin/Settings buckets use `registerSettingsGroup`
  instead.
- `registerAdminTab`'s `perm` filters the tab on `me.permissions` — users
  who lack the code never see the tab in the markup. The optional
  `section: 'admin' | 'settings'` (default `'admin'`) picks which
  sidebar group the tab lives in; `'settings'` lands in the Settings
  parent that hides itself when no host has registered into it.
  `order` is a sort weight inside the chosen group (lower → higher
  in the list); the route ends up at `/<section>/<key>`.
- `registerProfileItem`'s `slot` (default `'after-roles'`) picks where the
  card lands in the `/profile` stack; the host owns the chrome — atrium
  drops the rendered element straight in without wrapping.
- `registerNotificationKind` is keyed on the notification `kind` string
  (not a `key`). `render(n)` is invoked for the detail-modal body;
  `title(n)` is the compact summary atrium uses for the bell list /
  inbox row line and the modal title; `href(n)` deep-links the row
  click into the host's UI (atrium hands the string to react-router
  `navigate`, so keep it relative to the SPA root). `render` is the
  only required field — atrium falls back to the kind code +
  `JSON.stringify(payload)` when no renderer is registered, so kinds
  without renderers keep working.
- `subscribeEvent(kind, handler)` taps atrium's single
  `EventSource('/notifications/stream')`. The handler fires whenever a
  matching notification lands and receives `{ kind, payload }` —
  exactly the row's typed body, the same shape `registerNotificationKind`'s
  renderer sees. Returns an `unsubscribe` function; host bundles
  usually subscribe once at import time and never unsubscribe (the
  connection stays open while the user is logged in). The typical
  use is host-side React Query invalidation:
  ```ts
  reg.subscribeEvent('booking.created', () => {
    queryClient.invalidateQueries({ queryKey: ['bookings'] });
    queryClient.invalidateQueries({ queryKey: ['calendar'] });
  });
  ```
  One connection per tab is shared between atrium's bell and every
  host subscriber — there is no second `EventSource` to manage. The
  bell still refetches on every event regardless of kind, so the
  helper is purely for **selective** host invalidation; subscribing
  is optional.

Same key (or `kind`) registered twice → last write wins, with a
`console.warn` collision notice. `subscribeEvent` is a different
shape (no key, returns an unsubscribe handle) and follows
register-once-then-stay semantics — a duplicate subscription with
the same handler reference is a silent no-op.

### Runtime version detection (`window.__ATRIUM_VERSION__`)

Available since atrium 0.14.0. The running backend's version string
(e.g. `"0.14.0"`) is mirrored onto `window.__ATRIUM_VERSION__` from
the `/app-config` boot fetch — *before* the host bundle is imported,
so import-time code can branch on it.

```ts
declare global {
  interface Window {
    __ATRIUM_VERSION__?: string;
  }
}

if (window.__ATRIUM_VERSION__ && satisfies(window.__ATRIUM_VERSION__, '>= 0.14.0')) {
  reg.subscribeEvent('booking.created', invalidate);
} else {
  console.warn('[host] atrium', window.__ATRIUM_VERSION__, 'lacks SSE invalidation; falling back to focus polling');
}
```

The defensive Proxy on `window.__ATRIUM_REGISTRY__` already turns
calls to missing methods into no-ops, so version-gating is for
*observability* (logging the version on bundle init) and for branching
on intended fallbacks — not for safety. The field is `undefined` on
atrium images that predate 0.14.0; treat it as best-effort.

For the per-release extension-surface delta (which versions added which
registry hooks, when wire formats changed, when anything was
soft-deprecated), see [`compat-matrix.md`](compat-matrix.md).

### Building the host bundle

The host's frontend is a separate Vite project that emits a single ES
module. Browsers can't resolve bare module specifiers like `import 'react'`
without an import map, so the bundle has to either ship its own React or
piggy-back on atrium's via an import map. The recommended path is the
**self-contained bundle** with the helpers from
[`@brendanbank/atrium-host-bundle-utils`](https://github.com/brendanbank/atrium/tree/master/packages/host-bundle-utils)
— simpler, no atrium-side changes required, ~100 KB gzipped.

Three atrium-published packages remove the boilerplate:

- `@brendanbank/atrium-host-types` — TypeScript declarations for
  `AtriumRegistry`, `UserContext`, `AtriumNotification`, `AtriumEvent`,
  the per-slot option-bag types, and the `window.React` /
  `window.__ATRIUM_REGISTRY__` / `window.__ATRIUM_VERSION__` globals.
  Types-only; bundlers strip it from the production output.
- `@brendanbank/atrium-host-bundle-utils` — runtime helpers
  (`makeWrapperElement`, `mountInside`), a Vite preset
  (`hostBundleConfig`), the shared-i18n helper
  (`__atrium_t__`, see [`host-i18n.md`](host-i18n.md)), and React
  hooks (`useMe`, `usePerm`, `useRole`, `useAtriumLocation`,
  `<AtriumProvider>`) on three
  subpath exports (`.`, `./vite`, `./react`). Re-exports the types
  from `@brendanbank/atrium-host-types` so a host adding only one
  dep still gets the declarations.
- `@brendanbank/atrium-test-utils` — vitest helpers for unit-testing
  host bundles. `mockAtriumRegistry({ me })` installs a recording
  fake on `window`, `renderWithAtrium(ui)` wraps
  `@testing-library/react`'s `render` with a fresh QueryClient +
  AtriumProvider, and `fireAtriumEvent(kind, payload)` dispatches
  synthetic SSE events to handlers registered via the fake. Replaces
  the hand-rolled `vi.fn()` mocks every host used to write — see the
  package's [`README`](https://github.com/brendanbank/atrium/tree/master/packages/test-utils)
  for the worked example.

All three packages are published on **the public npm registry**
(npmjs.org) and versioned in lockstep with the atrium image — pin
`^0.15` for "compatible with atrium 0.15.x". No `.npmrc`, no auth
token, no PAT; `pnpm add @brendanbank/atrium-host-bundle-utils` Just
Works. (Versions before 0.15.1 lived on GitHub Packages and required
a token — see [issue #70](https://github.com/brendanbank/atrium/issues/70).
If you adopted atrium pre-0.15.1, drop any `@brendanbank:registry=…`
line from your `.npmrc` when bumping.)

Publishes from CI are authenticated via npm Trusted Publishing
(OIDC) — no long-lived `NPM_TOKEN` is stored in the atrium repo.
Each tarball carries a signed provenance attestation tying it to
the exact commit + workflow run.

**Vite config — one function call:**

```ts
// vite.config.ts
import { hostBundleConfig } from '@brendanbank/atrium-host-bundle-utils/vite';

export default hostBundleConfig({ entry: 'src/main.tsx' });
```

The factory returns a complete library-mode config: emits a single
`dist/main.js` that atrium's loader dynamic-imports, inlines imported
`.css` via runtime `<style>` tags (`vite-plugin-css-injected-by-js`),
and defines `process.env.NODE_ENV` so the externalised React +
TanStack Query references resolve. Pass `extraConfig` to layer
plugins on top.

`vite-plugin-css-injected-by-js` is an optional peer dep of
`@brendanbank/atrium-host-bundle-utils` — install it as a
devDependency in the host's `frontend/package.json`. The
scaffolder-emitted template lists it; a fresh `vite.config.ts` that
imports `hostBundleConfig` without it fails the first `pnpm build`
with `Cannot find package 'vite-plugin-css-injected-by-js'`.

**Bundle entry — ~10 lines of registration calls:**

```tsx
// main.tsx — see examples/hello-world/frontend/src/main.tsx
import {
  type AtriumRegistry,
  makeWrapperElement,
} from '@brendanbank/atrium-host-bundle-utils';
import { MyWidget } from './MyWidget';

const reg = window.__ATRIUM_REGISTRY__ as AtriumRegistry;
reg.registerHomeWidget({
  key: 'my-card',
  render: () => makeWrapperElement(<MyWidget />),
});
```

Bundle React, ReactDOM, Mantine, TanStack Query, everything inside
the host's subtree. The host bundle's exports are atrium-React
elements (created via `window.React.createElement`) that own a single
`<div>` wrapper each; `makeWrapperElement` does the dual-tree mount
internally. **Two React trees coexist in the DOM** — atrium's React
owns the shell + the wrapper element; the host's React owns the
subtree.

This sidesteps the "two Reacts, one tree" hook-dispatcher trap:
atrium's reconciler only ever calls the wrapper element's `ref`
callback, never the host's component functions. Hooks inside the
host subtree run under the host's React (the one rendering them), so
state, context, and queries all behave normally.

**Tabler icons (and other hooks-free components)** *can* be passed
directly to atrium's `window.React.createElement` — they're plain SVG
output with no hook calls, so atrium's reconciler can render them
without the wrapper trick. The example does this for nav-item /
admin-tab icons.

**Permission gating + user context — `@brendanbank/atrium-host-bundle-utils/react`:**

```tsx
import { AtriumProvider, useMe, usePerm } from '@brendanbank/atrium-host-bundle-utils/react';

function CommissionsPage() {
  const { data: me, isLoading } = useMe();
  const hasPerm = usePerm();
  if (isLoading) return <Loader />;
  if (hasPerm('commission.view.all')) return <Admin />;
  return <SelfCommissions userId={me?.id} />;
}

function App() {
  return (
    <QueryClientProvider client={hostQueryClient}>
      <AtriumProvider>
        <CommissionsPage />
      </AtriumProvider>
    </QueryClientProvider>
  );
}
```

`useMe()` returns the typed `UserContext` shape — id, email,
full_name, roles, permissions, impersonating_from. Single TanStack
Query subscription per host tree, shared across `usePerm` / `useRole`
/ `useUserContext`. `<AtriumProvider>` reads from the host's
existing `<QueryClientProvider>` by default; pass `client=` to wrap
one inline.

**Observing in-app navigation — `useAtriumLocation()`:**

Available since atrium **0.15.3**. Host bundles share atrium's URL but
not its react-router context — the two React trees only meet at the
wrapper `<div>` produced by `makeWrapperElement`. Atrium dispatches an
`atrium:locationchange` CustomEvent on `window` whenever its router
commits a new location, carrying `{ pathname, search, hash }` on
`event.detail`. The `useAtriumLocation()` hook wraps that event in
`useSyncExternalStore` so a host component re-renders on every commit
— including the in-place case where atrium navigates from `/` to
`/?focus=booking:42` while the host's wrapper element doesn't remount.

```tsx
import { useAtriumLocation } from '@brendanbank/atrium-host-bundle-utils/react';

function FocusDrawer() {
  const { search } = useAtriumLocation();
  const focus = new URLSearchParams(search).get('focus');
  return focus ? <BookingDetail id={focus} /> : null;
}
```

Hosts that don't use React (or want to handle navigation outside a
component) can subscribe directly:

```ts
window.addEventListener('atrium:locationchange', (e) => {
  const { pathname, search, hash } = (e as CustomEvent).detail;
  // …
});
```

The bridge fires once on mount with the initial location too, so a
host that subscribes lazily doesn't need a separate `window.location`
read for first paint. On atrium images older than 0.15.3 the SPA
doesn't dispatch the event — the hook still works but only reflects
the initial `window.location`. Hosts that need to support older atrium
can branch on `window.__ATRIUM_VERSION__`.

**Hand-rolled bundles (without the SDK packages)** are still
supported — declare the registry interface inline and reimplement the
wrapper-element pattern. The example used to ship that way; consult
git history before atrium 0.14 if you need a reference. Bumping to
the packages for new hosts is the recommended path.

**Shared React via import map** (smaller bundle, more setup): a future
atrium-side change can declare an import map mapping `react` to a URL
atrium serves. Until then, self-contained is the path of least
resistance.

### Worked example: Hello World

The [`examples/hello-world/`](../examples/hello-world/) directory ships a
host bundle that registers one of every slot kind (home widget, route, nav
item, admin tab, profile item) plus the backend half (`init_app` +
`init_worker`, permission seeding, scheduler pipeline). It doubles as the
smoke-test for the slot system itself — `make smoke-hello` runs the full
end-to-end spec.

The example tracks `master`. If you pin your atrium image to an older
`X.Y` tag, read the example **at the matching git tag** (`git checkout
vX.Y.Z -- examples/hello-world/`) before copying patterns wholesale —
slots added in later releases (e.g. `registerProfileItem` in `v0.11`,
`registerNotificationKind` in `v0.12`) will be present at HEAD but
missing from older images. The frontend
registry catches calls to unknown methods and logs a console warning
instead of throwing, so a bundle built against a newer atrium degrades
gracefully (the rest of its registrations still land); the unknown slot
just doesn't render.

---

## Migrations

Host migrations live in their own alembic chain. Same database, separate
version table — atrium owns `alembic_version`, the host owns
`alembic_version_app` (or whatever the host configures). The two heads
advance independently.

```python
# host_app/alembic/env.py (key bits)
from atrium_hello_world.models import HostBase

VERSION_TABLE = "alembic_version_app"
target_metadata = HostBase.metadata

def do_run_migrations(connection):
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        version_table=VERSION_TABLE,
    )
    with context.begin_transaction():
        context.run_migrations()
```

The host's `HostBase = DeclarativeBase()` is **separate** from atrium's
`app.db.Base` so autogenerate only sees host tables. Never modify atrium
tables from a host migration — atrium's chain owns them, and the next
atrium upgrade may collide.

For host tables that need a foreign key into an atrium table (e.g. a
host `bookings.created_by_user_id` referencing `users.id`), use
`HostForeignKey` from `app.host_sdk.db` and wire
`emit_host_foreign_keys` into the env.py shown above. See
[`docs/host-models.md`](host-models.md) for the rationale and the
worked example.

Run both chains in order:

```bash
docker compose exec api alembic upgrade head                          # atrium
docker compose exec api alembic -c /opt/host_app/alembic.ini upgrade head  # host
```

---

## Operational notes

**Pinning**: production should pin to `X.Y` for automatic patch uptake or
`X.Y.Z` for fully deterministic deploys. Dev environments can track
`latest` since there's no rolling `edge` channel.

**Rollback**: tag the previous `X.Y.Z` and re-deploy. Images are immutable
once published.

**Client IP behind a proxy**: the image sets
`FORWARDED_ALLOW_IPS=127.0.0.1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16`,
so uvicorn takes the client address from `X-Forwarded-For` when the
request comes from a private-network proxy. The auth rate limits and
the audit log key on that address. If your proxy is not atrium's
`infra/proxy` nginx, make it *set* `X-Forwarded-For` to the client
address rather than append to a client-supplied header, and narrow
`FORWARDED_ALLOW_IPS` to the proxy's address if anything else on those
ranges can reach the api directly.

**Secrets in prod**: `APP_SECRET_KEY` and `JWT_SECRET` must be at least
32 characters and must not contain `change-me`; the api refuses to
start otherwise. Generate them with `openssl rand -hex 32`.

**Email templates** render in Jinja's sandbox. Host code that sends
email through `send_and_log` / `enqueue_and_log` should pass plain
values (use `app.email.sender.user_context(user)` for a user), not ORM
objects: templates are admin-editable, and a model instance exposes
every column, including `hashed_password`.

**Health endpoints**: the api image exposes `/healthz`, `/readyz`, and
`/health`. The worker has no HTTP port — disable healthchecks on it in
compose (the shared image's `HEALTHCHECK` curls /healthz, which will
always fail on the worker).

**Version reporting** (since atrium 0.30): `GET /api/version`
returns the build stamps of both layers, and the SPA renders them at
the top of the signed-in user menu (click the avatar, above the
account email):

```json
{
  "atrium": {"name": "Atrium", "version": "v0.29.1", "commit": "912b5da..."},
  "app":    {"name": "West Monroe", "version": "1.4.0", "commit": "deadbee..."}
}
```

which the menu renders as:

```
Atrium v0.29.1              Atrium v0.29.1
West Monroe 1.4.0           atrium-pa: 22d2801
     (app tagged)              (app untagged)
```

The values are **baked into the image at build time** as env vars, not
derived at runtime — the runtime image has no `.git` and no git
binary. Atrium's publish workflow stamps `ATRIUM_VERSION` (the release tag,
verbatim) and `ATRIUM_COMMIT` (the sha it was built from);
because Docker inherits `ENV` across `FROM`, those two ride along into
your image untouched. Your Dockerfile stamps the other three:

```dockerfile
ARG ATRIUM_APP_NAME="My App"
ARG ATRIUM_APP_VERSION=""
ARG ATRIUM_APP_COMMIT=""
ENV ATRIUM_APP_NAME=${ATRIUM_APP_NAME} \
    ATRIUM_APP_VERSION=${ATRIUM_APP_VERSION} \
    ATRIUM_APP_COMMIT=${ATRIUM_APP_COMMIT}
```

...fed from your build:

```bash
docker build \
  --build-arg ATRIUM_APP_VERSION="$(git describe --tags --exact-match 2>/dev/null)" \
  --build-arg ATRIUM_APP_COMMIT="$(git rev-parse HEAD)" .
```

Tag if there is one, commit otherwise: an untagged build leaves
`ATRIUM_APP_VERSION` empty and the line becomes `<name>: <short sha>`,
so a deployment is always identifiable. Tags are shown verbatim (the
`v` is not stripped) — the string is meant to be pasted straight into
`git checkout`. The colon is what tells a sha apart from a version at
a glance. `ATRIUM_APP_NAME` is optional
— when it's unset the menu labels the line with the brand name from
`/app-config`. Stamp nothing at all and the `app` half is `null`; the
menu then shows the atrium line only.

The endpoint is authenticated-only, for the same reason the `version`
field in `GET /app-config` is (issue #179): an anonymous version string
lets a scanner fingerprint dependency versions for CVE matching.
The `ATRIUM_APP_*` prefix keeps these out of atrium's own `APP_*`
settings namespace (`APP_SECRET_KEY`, `APP_BASE_URL`, `APP_ROLE`).

**Static directory override**: `ATRIUM_STATIC_DIR` (default
`/opt/atrium/static`) controls where FastAPI mounts the SPA from. Useful
if you want to bind-mount a different bundle without rebuilding the image.
The mount is conditional on the directory existing, so a dev tree without
a built bundle still boots — Vite's dev server on `:5173` covers that
workflow.

**Configuration split** (full details in [`CLAUDE.md`](../CLAUDE.md) under
*App configuration*):

- **Build-time**: the host's frontend builds bake `VITE_API_BASE_URL` etc.
  at build time. The atrium image is published with `VITE_API_BASE_URL=/api`
  so the SPA calls `/api/...` paths on the same origin. Atrium's JSON
  routes live under `/api/*`; the un-prefixed URL space belongs to the
  SPA (so `/admin/users`, `/notifications` etc. resolve to React Router,
  not JSON — see atrium issue #89). **Host bundles must follow the same
  contract**: register routers with `prefix="/api/<your-name>"` and have
  the host frontend call `/api/<your-name>/...`.
- **Env vars** (`.env` consumed by compose's `env_file`): secrets,
  infrastructure, build-time identity. JWT secret, DSN, WebAuthn RP ID,
  mail backend.
- **`app_settings` table**: admin-tunable runtime behavior. Branding,
  maintenance flag, announcement banner, `host_bundle_url`, password
  policy, captcha config. Mutated through `/admin/app-config`; takes
  effect within the 2-second cache TTL.

---

## Try it

The fastest way to see the contract working end to end:

```bash
git clone https://github.com/<org>/atrium
cd atrium/examples/hello-world

# One self-contained compose file pulls atrium from GHCR, builds the
# host extension on top, and brings everything up.
cp .env.example .env  # fill in JWT_SECRET, DB creds, etc.
docker compose up -d

# Run atrium + host migrations
docker compose exec api alembic upgrade head
docker compose exec api alembic -c /opt/host_app/alembic.ini upgrade head

# Seed an admin and the host_bundle_url
docker compose exec api python -m app.scripts.seed_admin \
    --email admin@example.com --password 'secret' --full-name 'Admin' --super-admin
docker compose exec api python -m atrium_hello_world.scripts.seed_host_bundle /host/main.js
```

Open `http://localhost:8000`, log in, and the Hello World card appears on
the home page. Flip the toggle and the counter ticks every 30 seconds.

For the automated test loop, `make smoke-hello` runs all of the above plus
the Playwright spec end to end.
