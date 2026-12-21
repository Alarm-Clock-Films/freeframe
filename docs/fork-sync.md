# Syncing the fork with upstream

Use this when upstream publishes a new release (upstream's `stable` branch moves),
or when asked to sync, update or merge from upstream or to pick up a new upstream release.

**The fork follows upstream's `stable` branch, not upstream `main`.** Vercel deploys
the fork's `main` to production, so the fork's `main` must always be the latest
validated upstream release plus the fork's own changes, never upstream's unreleased
work. `upstream/stable` points at the last validated release tag (`vX.Y.Z`); merge
that, and never merge `upstream/main`.

Upstream cuts patch releases (for example v1.22.1 and v1.22.2) from a release line
that is not part of upstream `main`. So GitHub's banner "N commits behind
Techiebutler/freeframe:main" is expected and is **not** a reason to sync; it will
never reach 0 while the fork follows `stable`. Check `upstream/stable` instead.

The fork carries its own changes (Vercel deployment, BotID, security headers,
sign-in code limits, branding first-paint, accent text colours, Delete forever
in the trash, and more). Upstream keeps shipping releases. The goal is always:
**keep all fork changes, add the newest upstream stable release, land it through a PR.**

Switched to following `stable` only: 2026-11-28. At that point the fork's `main`
was upstream v1.22.2 (= `upstream/stable`) plus the fork's own commits, with none of
upstream main's unreleased commits.

Last done: 2026-12-21, v1.24.1 (branch `claude/nice-babbage-v5nday`).
Before that: 2026-12-05, v1.23.1 (branch `claude/nice-ride-xkdok0`);
2026-11-27, only the v1.22.2 release tag (the v1.22.1 and v1.22.2
security fixes), not upstream main (branch `claude/pensive-meitner-9gbole`);
2026-10-31, v1.22.0 (branch `claude/nice-tesla-vebkla`);
2026-10-25, v1.21.0 (PR Alarm-Clock-Films/freeframe#17).

## 1. Measure the gap

```bash
git remote add upstream https://github.com/Techiebutler/freeframe 2>/dev/null
git fetch origin main && git fetch upstream stable --tags
git describe --tags --exact-match upstream/stable                   # the release, e.g. v1.23.0
git rev-list --left-right --count origin/main...upstream/stable     # ahead / behind
git log --oneline --no-merges upstream/stable..origin/main          # fork only
git log --oneline --no-merges origin/main..upstream/stable          # upstream only
```

If "behind" is `0`, the fork already has the current stable release; stop here.
If `git describe` prints no tag, `stable` is mid-move; wait and fetch again.

## 2. Merge, never rebase

Work on the session's designated branch, starting from `origin/main`:

```bash
git checkout -B <branch> origin/main
git merge --no-ff --no-commit upstream/stable
git diff --name-only --diff-filter=U        # the conflicts
```

A merge keeps the fork's history as it is and resolves conflicts once. Do not
rebase the fork's commits onto upstream or force-push `main`. Do not merge
`upstream/main` (or cherry-pick from it): unreleased upstream commits must not
reach the fork's `main`, which is production.

## 3. Resolve conflicts: keep both sides

Almost every conflict is two features touching the same lines. Keep both.
Known hotspots and how they were settled:

| File | Rule |
|---|---|
| `CHANGELOG.md` | Take upstream's file, then put back the fork's own entries under `[Unreleased]`. Find them with `git diff -U0 $(git merge-base origin/main upstream/stable) origin/main -- CHANGELOG.md`, which also shows which Added / Fixed / Security section each hunk sits in. |
| `apps/api/config.py` | Keep both sides' settings and constants. |
| `apps/api/main.py` | Keep upstream's middleware order. Add `SecurityHeadersMiddleware` last so it wraps every response, and don't register the rate-limit or setup-guard middleware twice. |
| `apps/api/routers/auth.py` | Keep the fork's per-address sign-in code limit (`reserve_magic_code_send` / `clear_magic_code_sends`, counted against `user.email`) next to upstream's logic. |
| `apps/api/tasks/celery_app.py` | `send_task_safe` must dispatch inline when `settings.running_on_vercel or settings.uses_vercel_queues`; otherwise use upstream's mechanism (currently a bounded `_dispatch_executor`). |
| `apps/web/stores/branding-store.ts` | Keep the fork's `cached` flag, `brandingFetchedAt` and `FETCH_TIMEOUT_MS`, which drive first-paint branding. Logo URLs are stable since v1.21.0, so add no expiry. |
| `apps/web/app/layout.tsx` | Keep the fork's Vercel Insights and noindex alongside upstream's changes. Both sides export `dynamic = "force-dynamic"`; keep one, or the build fails. |
| `apps/web/proxy.ts` | Keep the fork's `new URL(..., request.url)` (it resolves a relative `/api`) with upstream's `API_INTERNAL_URL` and timeout. Tests reading `fetch`'s first argument compare it with `String(...)`. |
| `apps/web/lib/server-api.ts` | Upstream's shared server-side API address. The fork's `serverApiBase()` lives here (a relative `/api` is resolved against the visitor's own origin on Vercel); `branding-server.ts` and `app/s/[code]/page.tsx` fetch through it, not through `INTERNAL_API_URL`. |
| `apps/api/middleware/global_rate_limit.py` | The fork's plain-ASGI limiter with its own asyncio client stays; add upstream's `limiter_paused()` / `pause_limiter_after()`. The whole check is bounded by `asyncio.wait_for`, or a burst against a silent Redis times out one request after another. `test_redis_unavailable.py` is written against this design. |
| `apps/api/services/permissions.py` | The fork's one-query `asset_access_reason` and two-query `accessible_asset_ids` carry upstream's access paths (instance admin last) and audit (`accessible_asset_ids(..., audited=True)` in `GET /assets/batch`). |
| `apps/api/routers/notifications.py` | Upstream's joined query and thread check, done per page in bulk (`_listed_comment_ids`, authors and guests loaded together) so `test_small_query_savings.py` stays constant. |
| `pyproject.toml` | The Vercel dependency list must match `apps/api/requirements.txt` pin for pin (gunicorn included); copy upstream's bumps across. |
| `apps/api/tasks/worker.py` | Import every module in `celery_app`'s `include=` list, or the Vercel subscriber never registers its tasks. |
| Any web component | Upstream's layout, with the fork's readable accent text: on `bg-accent`, use `text-accent-fg` / `text-accent-fg-inverse` / `text-accent-fg-primary` instead of `text-white` / `text-text-inverse`. |
| Accent text (`lib/accent.ts`, `tailwind.config.ts`, `globals.css`) | Upstream added its own `--accent-foreground` / `text-accent-foreground` in v1.24.0. The fork keeps one system, its WCAG-contrast `--accent-fg`: leave `--accent-foreground` out of `accentVars`, `ACCENT_VAR_NAMES` and `globals.css`, define no `accent.foreground` colour, and turn every `text-accent-foreground` into `text-accent-fg`, upstream's tests included. |
| `packages/transcoder/*` input guards | Upstream's `input_policy.upload_input_args` (format and protocol whitelists) replaced the fork's `input_protocol_whitelist_args` and `local_input_args` in v1.24.1. Take upstream's call sites; keep the fork's image/audio timeouts and the GIF thumbnail's `-frames:v 1` in `image_processor.py`. |
| `apps/api/routers/upload.py`, `assets.py` (raw key) | The raw key's extension comes from `schemas/upload.raw_object_extension`: `safe_raw_extension` for media, the file's own letters-and-digits extension for a non-media file (v1.24.0), which never reaches FFmpeg. Never upstream's bare `os.path.splitext`. |
| `apps/api/routers/share.py` | The fork's bulk listing helpers (`_latest_ready_versions`, `_share_asset_items`, `_share_subfolder_items`) carry upstream's per-asset changes: a version set as current (v1.24.0) wins, thumbnails come from `MediaFile.thumbnail_key`, cards carry `file_extension`. Signed through `display_url(s)`. |
| `apps/api/database.py` | Keep the fork's `_engine_options()`. `DB_POOL_PRE_PING` defaults to `true` since upstream pre-pings every connection (v1.24.0). |
| `apps/api/routers/comments.py` | Upstream imports `settings` inside functions; the fork uses it at module level, so keep `from ..config import settings` at the top. |
| `apps/api/routers/thumbnails.py` | Its two renders import `ThumbnailError`, `render_frame`, `render_image` and `image_format` from `..services.thumbnail_render`, not `packages.transcoder.thumbnail`: on Vercel that module renders in a sandbox. Keep upstream's endpoints otherwise. |
| A file upstream deleted that the fork edited | Accept the delete and carry the fork's edit to wherever upstream moved that code. |

For a file the fork changed only in small ways (colour classes, say), the
cleanest fix is often `git show upstream/stable:<file> > <file>` followed by
reapplying the fork's diff from `git diff <merge-base> origin/main -- <file>`.

When both sides changed the same logic and keeping both is impossible, ask the
user before picking one.

## 4. Find what merged cleanly but still breaks

- **New upstream UI against fork rules.** Sweep files upstream added or changed for
  white or inverse text on the accent colour:
  `git diff --name-only <merge-base> upstream/stable -- apps/web` and look for
  `bg-accent` near `text-white` / `text-text-inverse`. The fork's tests
  (`focus-outline-flash.test.tsx`, `accent-foreground.test.ts`) also catch
  new code that breaks its rules.
- **Fork tests that mock code upstream rewrote** (for example
  `test_vercel_deploy.py` patching the Celery dispatch). Update the test to
  the new mechanism; never delete or skip it.
- **The same fix on both sides.** Upstream re-lands release-line fixes on main
  (#669 brought v1.22.2 into main), and the fork already has them from the tag. Git
  can merge both copies cleanly into a duplicate block; `tsc` caught one in
  `share-link-detail.tsx`. Check Python files for duplicate definitions too.
- **Migrations:** there must be exactly one Alembic head. If both sides added
  a revision off the same parent, add a merge migration.
- **Vercel Sandbox:** `services/vercel_sandbox.py` forwards every Settings
  variable and `TRANSCODER_*` automatically. A new upstream transcoder
  setting read with `os.getenv` under another prefix needs adding there.

## 5. Run the CI checks locally

CI (`.github/workflows/ci.yml`) needs Postgres for some backend tests. In a
cloud session without Docker, start one with the system Postgres:

```bash
B=/usr/lib/postgresql/16/bin; D=/var/tmp/ffpg; mkdir -p $D && chown postgres $D
su postgres -c "$B/initdb -D $D/data -U postgres -A trust && $B/pg_ctl -D $D/data -l $D/log -o '-p 5432 -k /tmp' start"
psql -h localhost -U postgres -c "CREATE USER \"user\" PASSWORD 'pass' SUPERUSER;" -c "CREATE DATABASE freeframe_test OWNER \"user\";"
```

Then, with CI's env vars (`DATABASE_URL=postgresql://user:pass@localhost:5432/freeframe_test`,
`JWT_SECRET`, `S3_*` and the rest from `ci.yml`):

```bash
(cd apps/api && alembic upgrade head)
python -m pytest apps/api/tests/ -q
pnpm --filter web exec tsc --noEmit
pnpm --filter web lint
pnpm --filter web test        # run alone; perf tests can time out under parallel load
pnpm --filter web build
```

All must pass before pushing.

## 6. Commit, push, PR

- Commit the merge as `chore: merge upstream Techiebutler/freeframe stable (vX.Y.Z) into the fork`,
  listing each conflict and how it was resolved.
- Open a PR into the fork's `main`. Its body follows `.github/PULL_REQUEST_TEMPLATE.md`.
- Merge with **"Create a merge commit"**, never Squash or Rebase. Only a merge
  commit records upstream's release commits as included in the fork's history.

## 7. Verify production

- `vercel.json` deploys only `main`, so the sync branch gets no preview. After
  merging, check the merge commit's `Vercel` commit status reads "Deployment
  has completed".
- FreeFrame reports no version number (the API says `1.0.0`). Confirm the
  release by checking `git merge-base --is-ancestor <release tag> origin/main`,
  and ask the user to look for a feature new in that release on the live site.
- Afterwards, `git rev-list --left-right --count origin/main...upstream/stable`
  should end in `0`. (The same count against `upstream/main` will not, and that is expected.)
