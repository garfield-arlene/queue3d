# app

The queue3d web app: FastAPI + server-rendered Jinja2 templates + htmx for
the dynamic bits, SQLite for storage. See project memory
(`queue3d-purpose`) for the deployment context that shaped this - a shared
print queue for one admin-curated printer with many users.

**Status: the whole pipeline works, end to end, against real hardware.**
Auth (two account types), backups, and the whole job lifecycle - upload,
real slicing via `../slicing/`, admin review/approve/reject-with-note,
release, and now the actual printer upload/start - are all built and
verified. "Release" genuinely sends the file to the printer and only marks
a job `printing` once that upload succeeds. See "What release does" below for how.

## Why two account types

- **Users**: self-serve signup with just a name + PIN. Zero setup
  friction for users coming and going - no email,
  no password reset flow to build or support.
- **Admins**: real accounts, but deliberately no self-service signup.
  The very first admin is provisioned via `create_admin.py`, run
  directly on the server by whoever controls it; any admin can create
  further admin accounts from `/admin/admins` afterward. Approving/
  releasing print jobs is a position of trust over
  many users' shared printer time; open (self-service) admin signup
  would defeat the review gate's whole purpose.

Sessions are signed cookies (Starlette's `SessionMiddleware`), independent
per role (`user_id` / `admin_id` keys) - logging in as one doesn't grant
the other, verified by test.

Any admin can manage user accounts from `/admin/users`
(`routers/admin.py`'s user-management routes,
`templates/admin_users.html`): disable/re-enable or permanently delete,
individually or all at once. `User.disabled` is checked fresh from the DB
on every request (`auth.get_current_user`), not just at login - disabling
someone logs them out immediately even if they already have an open
session. Deleting is blocked (`jobs.user_has_active_jobs`) while that user
still has a job that isn't `done`/`failed`/`rejected` yet, naming who's
blocking it; "delete all" is all-or-nothing, refusing entirely rather than
partially deleting if anyone's blocked.

Any admin can also manage *other admin* accounts the same way from
`/admin/admins` (create, disable/re-enable, delete, reset another's
password) - see "Admins creating other admins, and a
permanently-unremovable bootstrap admin" below for the
`unremovable` flag that stops an admin from locking everyone out by
disabling/deleting every admin account.

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python3 create_admin.py        # one-time, creates the first admin account
python3 pair_printer.py        # one-time, pairs with the printer (needs someone at its dial)
uvicorn main:app --reload      # http://127.0.0.1:8000
```

`data/queue3d.db` (SQLite), `data/session_secret_key`, and
`data/printer_auth.json` are created on first run/pairing and gitignored -
the session key and printer token both persist across restarts so logins
and printer access survive a server restart without repeating either
one-time step.

## Database migrations

No framework (Alembic, etc.) - deliberately, for something this small - so
`db.py`'s `init_db()` (called on every startup, `main.py`'s
`on_event("startup")`) does its own minimal version check instead. The
schema version *is* the app version (`VERSION`, `version.py`) - not a
second, separately-incrementing number: a schema change
always comes with a version bump, so there's exactly one number to
keep track of, not two that can quietly drift apart. **This is a real
policy, not just a mechanism: touching a table's columns and bumping
`VERSION` are the same commit, always.** The first time this schema
changed, it didn't - which is the entire reason this section and
`schemaversion` exist at all.

1. Read the version stored in `schemaversion` (a single row -
   `models.SchemaVersion`; briefly a small integer before this scheme
   existed, transparently translated to the version string it actually
   corresponds to). No row/table yet, but `job` already exists -> an old
   database that predates this mechanism, treated as older than
   everything in `MIGRATIONS`. No `job` table either -> genuinely fresh,
   nothing to migrate.
2. Run whichever entries in `db.MIGRATIONS` (a `{version: fn}` dict, each
   keyed by the app version it shipped in) are newer than the stored
   version, oldest first.
3. `SQLModel.metadata.create_all()` - creates any table that's still
   missing (including `schemaversion` itself, and any brand new table a
   migration didn't need to touch, like `Settings` was when it first
   showed up).
4. Record the *running app's* current `VERSION` - not just the latest
   migration key, since most version bumps won't have a schema change at
   all, and this still needs to reflect that the current code has looked
   at this database.

**Why this exists - a real incident, not foresight:** `create_all()` only
ever creates tables that don't exist yet; it never alters an existing one.
The slice/submit-split change (see "Drafts and expiry" below) renamed
`Job.submitted_at` to `created_at` and added `queued_at`, without a
version bump alongside it - on a database from before that change,
neither existed under their new names, and every query referencing
either crashed the app immediately after login, on a real running dev
deployment nobody had touched by hand. `db.MIGRATIONS["2.1.0"]` is that
specific fix (rename the column, add the new one, backfill `queued_at`
for already-queued jobs from their old `created_at`, since under the old
model a successful slice meant immediately queued - there was no separate
submit step yet to record a truer timestamp for) - tagged with the
version it should have shipped alongside the first time.

Checked on every startup rather than a one-time manual step - upgrading
this app is "bump `VERSION`, pull, restart," not "pull,
restart, and remember which script to run and whether you already ran
it." Every case that matters is covered: a fresh database (creates the current schema outright, migrations
are a no-op), the actual pre-fix database recovered from the real
incident (migrates, backfills, and lands on the current version), a
database still carrying the brief legacy-integer version value
(translated and caught up correctly), and re-running `init_db()` against
an already-current database (no-ops cleanly, safe on every startup
indefinitely). Its `uvicorn --reload`
picks up the code change on its own and self-migrates - note that
`--reload` only watches `.py` files, so bumping `VERSION` alone needs an
actual restart (or any trivial `.py` save) to be picked up, unlike a code
change.

**Adding a future migration:** bump `VERSION`, write a new
`_migrate_to_<that version>(conn)` function next to `_migrate_to_2_1_0`,
and add it to `MIGRATIONS` keyed by that same version string. Test it the
same way - fresh, an old real database, and re-running against an
already-migrated one.

**A second real incident, worse than the first: `VERSION` got bumped
before the matching migration existed, not just alongside a code
change.** While adding `Job.failure_reason` (schema `3.4.0`): `models.py`
was edited first, then `VERSION` was bumped to `3.4.0`, then - before
`_migrate_to_3_4_0` and its `MIGRATIONS` entry were even written - a
*different*, unrelated `.py` file was edited for the same feature. That
save triggered `--reload`, which ran `init_db()` against the real
database with `APP_VERSION` already reading `"3.4.0"` but `MIGRATIONS`
still topping out at `"3.3.0"` - so nothing was pending to run, yet
`init_db()`'s final step unconditionally records
`schemaversion.version = APP_VERSION` regardless. The real database was
left claiming `3.4.0` while still missing the actual column, crashing
every query touching `Job` - and unable to self-heal even once the
migration function was later written, since a stored version of `3.4.0`
means nothing is ever "pending" for it again. Caught while testing the
new migration against a copy of the real database (as always) - the
copy was already in this broken state, meaning it was already live.
Fixed by hand (the same `ALTER TABLE` the migration function itself
would have run) rather than by any change to the mechanism, since the
mechanism did exactly what it's specified to do - the ordering of the
*edits*, not the code, was the bug. **Revised rule:** the migration
function must be written and saved *before* `VERSION` is bumped, not
just in the same commit - on this project, where any `.py` save can
trigger a reload against the real live database at any moment, `VERSION`
is the one edit in a schema change that should always happen last,
right before committing, with no further `.py` edits still to come
after it.

## Deployment: zero internet access, by design

This runs on an isolated "island" LAN (Pi + printer wired to a router,
client devices join over wifi, nothing on that network ever reaches the
internet - see project memory `queue3d-deployment-network`). Consequences:

- The real deployment (see `deploy/`) runs this behind an nginx reverse
  proxy, not exposed directly - `uvicorn` itself binds `127.0.0.1:8000`
  only (`deploy/queue3d.service`), and nginx (`deploy/nginx-queue3d.conf`)
  is the actual public listener, terminating https with a self-signed
  cert (there's no CA reachable at the deployment site) and redirecting
  plain port 80 to it. Client devices on the LAN reach it at
  `https://<host>/` with no port number to remember, the app itself is
  never directly exposed to the network at all, and every browser shows
  a one-time "not trusted" warning per device for the self-signed cert -
  expected on an offline network, not a sign of a problem. This changed
  after a real first-deploy session revealed everyone would otherwise
  need to type `:8000`, then again once plain http wasn't considered
  good enough even on an isolated LAN - for a quick local-only dev check
  (not the real deployment), plain `--host 0.0.0.0 --port 8000` still
  works fine, same as always.
- `/docs` and `/redoc` are disabled (`docs_url=None` in `main.py`) - FastAPI's
  built-in interactive docs load their JS/CSS from `cdn.jsdelivr.net`,
  which is a dead link here and isn't needed for this app anyway.
- htmx is vendored in `static/htmx.min.js`, never CDN-loaded.
- Before adding any new frontend library/font/icon set/API integration,
  check whether it fetches anything from the internet at runtime and
  vendor it if so - there's no partial connectivity to fall back on here.
- Not yet set up: users need a way to find the Pi's address without
  DNS - a fixed IP or an mDNS hostname (`raspberrypi.local` via avahi) on
  the Pi would save typing/remembering a raw IP.

## Backups

`backup.py` copies the live SQLite DB (via SQLite's own online-backup API -
safe even while the app is running, unlike a raw file copy) plus the
archive/ directory (once it exists) to one of two rotating targets, chosen
automatically by day parity. See the module docstring for the full
reasoning - short version: submissions can happen anytime the location is
open, not just when an admin is physically there, so backups run
unattended on a schedule rather than being tied to a visit.

Point it at the two backup USB mounts on the real Pi (both should stay
permanently plugged in - the rotation is decided in software, not by
swapping drives):

```bash
QUEUE3D_BACKUP_DIR_A=/mnt/queue3d-backup-a QUEUE3D_BACKUP_DIR_B=/mnt/queue3d-backup-b python3 backup.py
```

Each database backup is a dated snapshot (`queue3d-YYYY-MM-DD.db`), kept
for `backup.RETENTION_DAYS` (21 days) and pruned automatically after
that - not a single fixed filename overwritten every run. That first
version only ever gave two total recoverable backups across both drives
(today's and yesterday's); per the person running this deployment,
directly: the site is only visited roughly every two weeks, and "today's
and yesterday's" leaves nothing to recover from if a problem isn't
caught on the very next visit. Each drive still only gets written every
other day (day-parity rotation, unchanged), so in practice each one
holds about 10-11 of its own dated snapshots, the two combining to the
full three-week window. The `archive/` mirror has no history of its
own - it's always just a current copy, since archived job files are
effectively append-only and there's nothing meaningful to roll back to
there the way there is for the database.

The real deployment runs this via a systemd timer
(`deploy/queue3d-backup.service`/`.timer`, installed by
`deploy/remote_install.sh`), not cron - `OnCalendar=*-*-* 03:00:00` with
`Persistent=true`, so a Pi that happens to be off at 3am catches up on
next boot instead of silently skipping to the next day. The service unit
itself sets both env vars above; without them, `backup.py` defaults to
`data/backups/{a,b}` under this app directory - fine for local testing,
not what you want on the real Pi.

The admin dashboard shows the most recent successful backup's timestamp,
flagged if it's more than 36 hours old (`backup.STALE_AFTER_HOURS`) - since
there's no internet for an alert email, this is the glance-and-verify
signal for whoever checks in. `/admin/backups` has the full picture: a
live, on-disk stat of every retained snapshot per drive plus the archive
mirror's current contents (`backup.manifest()`), and the full attempt
history, success or failure (`backup.get_backup_history()`) - the
dashboard's own single timestamp is a summary of that, not the whole
story. The System page's own "Disk space" section
(`sysmetrics.disk_mounts()`) separately shows live usage for both backup
drives, reading the exact same two env vars.

`restore_backup.py` is the other direction - a manual, interactive
disaster-recovery script for putting a chosen snapshot back as the live
database (and its drive's archive mirror back as the live archive/
directory), for when the live data itself is gone or corrupted. Never
run automatically (unlike `backup.py`, no systemd timer for it) - see
`deploy/README.md`'s "Disaster recovery: restoring from backup" section
for the real procedure, including stopping the service first.

**A real deployment bug, not a hypothetical: those two env vars were only
ever set on `queue3d-backup.service` (the unit that actually writes
backups), never on `queue3d.service` (the main app, which is what the
System page's own process actually runs as).** Reported directly from the
real deployment: both USB backup drives physically present and mounted,
every scheduled backup succeeding, yet the dashboard's own "Disk space"
section showed both as "not available." Root cause: `queue3d.service`'s
environment never had `QUEUE3D_BACKUP_DIR_A`/`QUEUE3D_BACKUP_DIR_B` at
all, so `backup_targets()` (app/backup.py) silently fell back to this
app's own `data/backups/{a,b}` - a path that's never actually created on
the real deployment (nothing ever writes a backup there), so
`shutil.disk_usage()` on it raises `FileNotFoundError`, which
`disk_mounts()` correctly reports as "not available" - just for
completely the wrong directory, with no connection to whether the real
USB drives were actually fine. Fixed by adding the same two `Environment=`
lines `queue3d-backup.service` already had to `queue3d.service` as well -
the dashboard only ever needs read access for `shutil.disk_usage()`
(`backup.py`'s own `ReadWritePaths` already covers the one process that
actually writes there), so no sandboxing permissions needed to change,
just the missing environment.

## The job queue

State machine (see project memory
`queue3d-purpose` - don't drift from this without re-checking there):

```
submitted -> sliced -> queued (an explicit "submit" action)
    -> approved (admin greenlit it, waiting its turn)
        -> printing (admin explicitly released it) -> done | failed
    -> rejected (admin declined, with a note - terminal)
submitted -> slice_failed (can retry: re-slice in place, or let it expire)
{submitted, sliced, slice_failed} -> expired (never submitted, past the
    admin-configured age threshold - see "Drafts and expiry" below)
```

Users submit directly into the one queue - there's no separate
*admin* pre-review gate before something counts as "in the queue." But
slicing and submitting *to* that queue are two distinct, explicit actions
on the user's own side, not one combined step - see "Drafts and expiry"
right below for why and how. Only one job can be `printing` at a time
(enforced in `jobs.release`); `approve` and `release` are separate actions
since an admin may want to greenlit several jobs while only one at a time
can actually be on the printer.

Files move between three directories on one filesystem as a job's status
changes (see `storage.py` for why one filesystem, not physical drives per
stage): `data/scratch/` for anything not yet submitted (`models.
DRAFT_STATUSES` - a draft can now sit here indefinitely, not just
briefly), `data/queue/{job_id}.stl`+`.makerbot` for anything actually in
the queue (`models.QUEUE_STATUSES`), moved to `data/archive/` the moment a
job reaches any terminal state (`models.TERMINAL_STATUSES` -
`done`/`failed`/`rejected`/`expired`). Files are named by job id, never
the submitter's original filename, to sidestep collisions and
path-traversal entirely.

### Drafts and expiry

Uploading used to both slice a model *and* commit it to the shared queue
in one step - iterating on support settings meant spamming the
admin-visible queue with abandoned attempts just to preview a different
style. Slicing and submitting are now two distinct, explicit actions:

- Uploading creates a `submitted` job and slices it in the background (see
  "Upload and slicing progress" below); success lands on `sliced`, not
  `queued`. A `sliced` (or `slice_failed`) job is a **draft**: private to
  its own user, invisible to admins, not counted in the queue, sitting in
  `data/scratch/` for as long as it stays one.
- **Editing a draft** (`GET /jobs/{id}/edit`, `templates/job_edit.html`) -
  "Edit" on the dashboard for any draft row - is meant to feel like
  picking up the upload flow again with this model still loaded: the same
  3D preview as the job-preview page (model + its currently selected
  support material overlaid), plus the support settings as an editable
  form right there, pre-filled with whatever's currently set. Deliberately
  not the raw checkbox+dropdown+button that used to sit inline in the
  dashboard's row - editing settings is its own real step, not a table
  action, and this is where any future editing controls belong too (a
  resize, say) since it's already the "load the model and its settings
  back up" page. While a (re-)slice is running the page shows a spinner
  with what the slicer is doing (waiting its turn, or which orientation
  it's trying), checked every couple seconds from
  `/jobs/{id}/slice-status`. The preview stays still the whole time,
  showing the orientation that was submitted; the page reloads once, when
  the slice has finished or failed - a plain reload, not htmx swapping
  the DOM, because the live Three.js scene on this page keeps its state
  tied to the *current* preview container. The preview (here and on View
  3D) stays hidden until the saved size and orientation are applied, so
  the file's own orientation never flashes up first.
  Visiting this page for a job that isn't a draft any more (submitted,
  or - a stale link - since expired) redirects to the dashboard instead
  of showing an edit form for something it can no longer apply to.
- `jobs.start_reslice` + `slice_and_update`, driven from that edit page,
  let a draft be re-sliced with different settings, reusing the same
  already-uploaded file - no new upload needed - as many times as the
  user wants (`POST /jobs/{id}/reslice`, redirecting back to the same
  edit page either way, success or a settings error, so iterating on
  settings stays a loop on one page).
- `jobs.submit_draft` is the explicit "submit to queue" action, reachable
  from both the dashboard row and the edit page
  (`POST /jobs/{id}/submit`): moves the draft's files from `scratch/` to
  `queue/`, sets `queued_at`, and only *then* does it become admin-visible
  (`jobs.active_jobs`, an explicit `QUEUE_STATUSES` allow-list, not just
  "not terminal" - a draft is also not terminal, so that distinction has
  to be explicit now) and counted in `queue_position`.
- `queue_position` orders by `queued_at`, deliberately **not**
  `created_at` (when the file was first uploaded) - someone who sits on a
  sliced draft for hours before submitting must not cut ahead of everyone
  who submitted right away in the meantime. `created_at` still orders a
  user's own submissions list, and is what draft expiry (below) measures
  against.
- **What happens to a draft nobody ever submits** - it auto-expires after
  an admin-configurable number of days (`Settings.draft_expiry_days`,
  `/admin/settings`), not left as permanent clutter and not a fixed
  constant either, since there's no one right threshold for every
  deployment's traffic and storage. `cleanup_drafts.py` (same run-from-cron
  pattern as `backup.py` - see "Backups" above) finds every draft
  (including a `submitted` one stuck mid-slice, as a safety net for a
  crashed background task) older than that threshold and expires it,
  moving its files to `archive/` the same way a finished job's are - an
  expired draft is *gone from scratch/*, not deleted outright, consistent
  with the rule that nothing this app finishes with just disappears.

  ```
  0 4 * * * /path/to/.venv/bin/python3 /path/to/app/cleanup_drafts.py
  ```

Verified live (Playwright against an isolated instance, not just read as
correct): a freshly-sliced job lands on `sliced` and is absent from the
admin queue view; re-slicing with different settings updates the draft in
place and clears a stale error/supports path from a previous attempt;
submitting moves it into the queue and makes it admin-visible; two jobs
uploaded in one order but submitted in the *other* order get queue
positions reflecting submission order, not upload order; the settings page
persists a new threshold and rejects an invalid one (client-side via the
input's own `min`, and independently server-side too); `cleanup_drafts.py` against a backdated
draft actually moves its files to `archive/` and flips it to `expired`;
the edit page's own settings form starts pre-filled with a draft's
current settings and its 3D preview actually renders; clicking re-slice
there stays on that same page through "slicing…" and
lands back on it reflecting the new settings and a fresh preview;
submitting from the edit page ends on the dashboard with the job queued;
and visiting a queued job's edit URL directly redirects to the dashboard
instead of showing a stale form.

### Uploading `.obj` and `.zip` files

**Why this exists:** many real-world downloads (a
Thingiverse-style "thing" in particular) come as a zip of several
separate `.stl`/`.obj` files (variants, accessories, a multi-part
model), not one bare `.stl`. Only `.stl` was ever accepted before this.

**The one real design question, decided before writing any
code, was what happens when a zip has more than one model file.**
PrusaSlicer
loads all of them together onto one build plate. This app's entire
slicing pipeline is built around **one object per job** on purpose
(`slicing/stl_to_3mf.py` explicitly disables auto-arrange - `--arrange
0` - specifically because "every profile here is one plate/one object");
matching PrusaSlicer's actual combined-plate behavior would mean building
real bin-packing/arrangement logic from scratch, a multi-object 3D
preview, and re-verifying supports still line up correctly across
multiple objects at once. Decided instead: **each model
file in a zip becomes its own separate job/draft** - the exact same
upload→slice→draft flow every plain `.stl` upload already goes through,
just run once per file found. Zero changes needed to slicing, the 3D
preview, or support generation - the entire feature is upload-time
extraction plus a loop.

**A zip with several models isn't sliced straight away - the user
chooses.** Each model is saved as an `uploaded` draft (`JobStatus.uploaded`)
and the dashboard says how many are waiting. A zip often holds the same
model twice (an `.stl` and a `.3mf`), or one part and the whole thing -
an articulated dragon's two files, a pumpkin's stem and the full
pumpkin - and slicing every file, one at a time on the Pi, spent minutes
on ones nobody wanted. Each waiting model has View 3D (to check it),
**Slice** and **Delete**; **Slice all** slices every one. Slices run in
the order they're started, so the order the user clicks is the order
they slice in. Edit works too: change the size or settings first, then
**Slice with these settings**. A zip with one usable model still slices
right away, like a plain upload. Waiting models are drafts, so they
expire with the others (see "Drafts and expiry"). The files are listed
`.stl` first, then `.obj`, then `.3mf` (`storage.ZIP_FORMAT_ORDER`), which
is also the order Slice all uses.

**`.obj` is converted to a real `.stl` immediately on upload, not taught
to the rest of the pipeline as a second format** - `app/mesh.py`'s
`parse_obj()`/`write_stl_binary()` (no third-party mesh library, matching
`slicing/stl_to_3mf.py`'s own from-scratch STL parser - OBJ is a
comparably small, dependency-free format not worth a new pip dependency
for). This keeps every downstream piece - `storage.py`'s job-id-based
`.stl` paths, `stl_to_3mf.py`'s parser, the client-side STL preview,
re-slicing - working completely unchanged: there is exactly one on-disk
model format past the moment of upload, same as there always has been.
`Job.original_filename` still shows the true "vase.obj" for display;
what's actually stored and sliced (`Job.stl_path`, still named that) is
a losslessly-converted `.stl` holding the identical geometry, sliced by
the same real OrcaSlicer/`mbotmake` pipeline into a genuine `.makerbot`,
with `/jobs/{id}/model.stl` serving real STL bytes - no route changes
needed anywhere downstream.

**`storage.extract_model_files()`** pulls every `.stl`/`.obj` entry out
of an uploaded zip (case-insensitive, at any folder depth - a zip is
often wrapped in one containing folder) and ignores everything else
(a README, a photo, a license file) rather than erroring on it. Capped
at `MAX_ZIP_MODEL_FILES` (10) - a sane ceiling on how many simultaneous
slicing background tasks one upload can kick off at once (see the
concurrency note below) - and each entry checked against the existing
`MAX_UPLOAD_BYTES` from its *recorded* uncompressed size, before ever
decompressing it, a real defense against a small zip expanding into
something much bigger, not just a courtesy. Deliberately never calls
`extractall()` or builds a filesystem path from an entry's own name (the
classic "zip slip" path-traversal footgun - an entry literally named
`../../etc/cron.d/x`) - only `zf.read()` into memory, and only an
entry's basename is ever kept, for display, never for path construction:
a path-traversal-shaped entry name has its directory components
stripped, not honored.

**One bad file in a zip doesn't sink the rest** - `routers/user.py`'s
`upload()` processes every extracted entry independently (validating/
converting each via the same `_stl_bytes_from_upload()` a plain upload
uses), skipping one that fails (unreadable OBJ, individually too large)
and naming it in the flash message rather than rejecting the whole zip
over one bad part. A zip with zero usable model files, or an outright
invalid zip, is rejected outright with a clear message.

**Client-side instant preview (parsing the chosen file in-browser before
upload, no round-trip - see "3D preview" below) still only understands
`.stl`,** the one loader already vendored - an `.obj` or `.zip` selection
skips it with a plain "Preview available after upload" note instead of
adding a second vendored loader just for that instant, before-upload
look. The real preview (post-slice, always from the server's genuine
`.stl` copy) works identically regardless of what was originally
uploaded, once slicing finishes - this only affects the very first,
optional glance.

**A zip of several files does not kick off that many *concurrent*
background slicing tasks - see "Fixing a real multi-model zip
upload" further down.** FastAPI's `BackgroundTasks` added within one
request run strictly sequentially - never more than
one real OrcaSlicer/`mbotmake` process alive at a time. `MAX_ZIP_MODEL_FILES` was raised
accordingly - it was never actually bounding concurrency risk, just
turning away legitimate multi-part uploads for no real reason.

Verified end-to-end: a plain `.stl` upload (regression check), a
standalone `.obj` upload converting and slicing correctly, a zip with
two real `.stl` files producing two independent jobs (both sliced
successfully), a zip mixing `.stl`/`.obj`/an ignored `.txt` file
extracting only the two real models, a wrong extension rejected, a
malformed standalone `.obj` rejected with a clear message, an all-bad
zip rejected, and a zip with one good file and one malformed `.obj`
uploading the good one while clearly naming the skipped one - all
through the real HTTP routes and the real OrcaSlicer/`mbotmake`
pipeline, not just the parsing functions in isolation.

**A real report, weeks later: uploading a real multi-model zip "did
nothing," with "422 Unprocessable Content" logged server-side.**
Checked the real database directly before guessing at a cause: no job
row existed at all from the failed attempt - meaningful, because every
path through `upload()`'s own code either creates a job or calls its
local `fail()` helper, which always sets a flash message and redirects.
A 422 that never reaches either means the request failed FastAPI's own
validation *before* the route body ever ran at all - not a bug in
`storage.extract_model_files()`'s splitting logic, which never got the
chance to run.

Starlette's own multipart size limits (`formparsers.py`'s
`max_part_size`, 1MB) only apply to non-file form fields, and even when it does
trip, a `MultiPartException` there surfaces as a 400, not a 422, so
this isn't the cause. A realistic zip built to resemble a real
Thingiverse download (nested folders, a README, a stray non-model file)
uploaded and split into separate jobs correctly against the real
production server. The specific 422 itself doesn't reproduce without the
specific file that triggered it - recorded as an open README to-do
item; the next occurrence needs either that file or a browser
Network-tab capture of the failed request to pin down further.

**The "split into separate jobs" claim above does not hold for real
multi-model zips.** Every synthetic zip built to investigate the 422 (including the
realistic multi-file one just described) tests clean against the real
server - which means either something about the specific real file
(content, size, encoding) triggers the 422 that no synthetic test has
reproduced, or the real failure is intermittent rather than affecting
every multi-file zip categorically. Both README.md's Features list and
its To do item state plainly that only a single-model
zip is known to work reliably right now - a multi-model zip should be
treated as broken in practice despite testing clean in isolation, until the
real cause is found. Lesson worth remembering generically: a synthetic
test passing is evidence the *general mechanism* isn't broken, not
proof the *specific real-world case* works - when a user directly
reports the opposite of what testing showed, the user's real-world
report is the one to trust and correct the record around, not the one
to explain away.

**A real, independent bug found and fixed while investigating this,
regardless of whatever the 422's root cause turns out to be:** the
dashboard's own upload JS sent the form via a manual `XMLHttpRequest`
(for genuine upload-byte progress - see "Upload and slicing progress"
below) and unconditionally navigated to `/dashboard` the instant the
request completed, on the reasoning (accurate for every error path this
app's own code controls, since `fail()` always redirects with a flash
message set) that "the server always ends up there anyway." That
reasoning silently breaks for exactly this class of failure - a request
that fails before the route runs never redirects anywhere at all - which
is precisely why the user saw nothing: the JS still just navigated to a
perfectly ordinary dashboard, with no job and no error text, indistin-
guishable from the upload having done nothing. Fixed: the JS now checks
`xhr.status` (same-origin redirects are followed transparently by the
browser, so a genuine success *or* an in-app `fail()` both still read
as a final 2xx by the time `"load"` fires - only a failure that never
got redirected surfaces as non-2xx here) and shows its own error text
for anything outside that, or a network failure via the `"error"`
event. Verified the normal path still works unchanged (a real upload
still redirects to the dashboard with no error text shown) before
considering this done.

Also noticed in passing while investigating: a `slice_failed` draft has
no delete route at all (only `queued`/`approved` jobs can be deleted,
by either a user or an admin) - recorded as its own README to-do item,
then built the same day, see below.

### Deleting a `slice_failed` draft

**Why this was its own small gap, not just an oversight:** a draft that
never successfully sliced has no "submit" option (nothing to submit)
and, until this, no delete option either - the only ways out were
re-slicing with different settings (which might not help - some models
genuinely can't slice, see the bed-centering investigations elsewhere
in this file) or waiting out the existing draft-expiry cleanup, which
exists for abandoned drafts in general, not as a real "I want this
gone now" action.

**The actual code gap, once looked at directly:** `jobs.py`'s shared
`_delete_job_genuinely()` (used by both the admin's `delete_old_job()`
and a user's own `delete_own_job()`) gated on `queued`/`approved` only.
Widening that for `delete_own_job()` alone (not the admin path, which
never needs it - a draft is never admin-visible in the first place, per
`models.QUEUE_STATUSES` excluding it entirely) meant refactoring the
hardcoded status check into a parameter each caller passes explicitly,
rather than loosening one shared constant both callers relied on.

**A second, less obvious gap the same change surfaced: `storage.
delete_job_files()` only ever looked in `queue/`.** That was never
wrong before, because the only jobs ever passed to it were `queued`/
`approved` - both already moved out of `scratch/` by `submit_draft`. A
`slice_failed` draft's files, per `storage.py`'s own three-directory
lifecycle (`scratch/` for anything in `models.DRAFT_STATUSES`, `queue/`
for `models.QUEUE_STATUSES`), are still sitting in `scratch/` - deleting
by looking in `queue/` would have silently done nothing to the actual
files (no error, since the function is already tolerant of a missing
path - a real "looks like it worked but didn't" trap). Fixed by making
`delete_job_files()` itself check the job's own status and pick
`scratch_paths()` vs `queue_paths()` accordingly, rather than pushing
that decision up into `jobs.py` - the file-location logic already lived
in `storage.py` for every other lifecycle transition, so this keeps it
there rather than splitting it across two modules.

**Deliberately scoped to exactly what was asked, not generalized to
every draft status:** a plain `sliced` draft (successfully sliced, not
yet submitted) still has no delete route - it wasn't part of this ask,
and already has two ways forward (submit it, or keep adjusting
settings before submitting). Widening this further would be a natural
follow-up but wasn't assumed.

Deleting a `slice_failed` job removes its file from `scratch/`, removes
the job row from the database, and purges its prior event history down
to a single new `job_deleted` entry - the same pattern every other
genuine delete in this app already uses. The existing `queued`/
`approved` delete path (the file leaves `queue/`) is unchanged by
sharing the status list via a parameter rather than a hardcoded tuple.

### Fixing a real multi-model zip upload

**Real report, with a real file this time:** the earlier 422
investigation (see "A real report, weeks later" above) never found a
reproducible cause with synthetic test zips - the user later supplied
an actual real-world multi-part download (`Functional Differential Gear
System - 11836.zip`, a Thingiverse-style functional-print kit) and
asked directly to find a fix. Inspected the real file's structure
before touching any code: 15 real `.STL` model files, plus a nested
`.zip` (a variant sub-download, correctly ignored - not a model
extension), directory entries, images, a README, and a LICENSE file.

**The real cause: `MAX_ZIP_MODEL_FILES = 10`, and this legitimate file
has 15.** The upload cleanly redirects to
`/dashboard` with a flash message, "Too many model files in this zip
(max 10)." - a working, non-broken rejection, not a 422 or silent
failure. This is a *different* bug from the still-unresolved 422: this
exact file does not reproduce a 422 with the
current code, only the clean, friendly-but-wrong-here rejection. Whether
this was also involved in the original 422 report is unknown (that
file was never available to test); what's certain is that this cap was
too low for a real, legitimate functional-print kit.

**The cap's own stated justification doesn't hold up.** The code
comment claimed
this bounds *concurrent* slicing background tasks a zip's worth of
uploads could kick off at once - but FastAPI's
`BackgroundTasks` added within a single request run strictly
sequentially (awaited one after another), never concurrently, so no
more than
one real OrcaSlicer/`mbotmake` process is ever alive at once. The cap's
original justification was wrong; it was never bounding concurrency
risk at all, just serial total wait time and the memory
`extract_model_files()` holds for every matched file's bytes at once -
both real but much less restrictive concerns than "concurrency," so
`MAX_ZIP_MODEL_FILES` was raised to 25 (real headroom above the 15 that
triggered this, not merely enough to pass) rather than a marginal bump.

**The per-zip model limit is surfaced to users directly, not left as a
silent enforcement.** The upload form itself (`user_dashboard.html`) now states the
per-zip model limit right under the file picker, reading the same
`MAX_ZIP_MODEL_FILES` constant the enforcement itself uses (threaded
through `_dashboard_context()`) rather than a second, hand-typed number
that could drift out of sync with the real limit.

### Uploading `.3mf` files

**Why this exists:** many real-world downloads only offer `.3mf`, not
`.stl`/`.obj` - and unlike those two, a real-world `.3mf` routinely
bundles more than one object in a single file, each with its own
placement transform, for exactly the case a zip's separate files can't
represent: a multi-part assembly - hinges, gears, anything printed "in
place" as one interlocking piece - where the parts have to end up
printed *together*, at the relative positions the file itself already
specifies. Splitting a `.3mf` the same way a zip's genuinely separate
files are split (see "Fixing a real multi-model zip upload" above)
would silently break the one thing an interlocking model actually
needs.

**`mesh.parse_3mf()` merges every object the file's own `<build>`
section places into one flattened mesh, in world space, at upload
time - the rest of this app's pipeline (exactly one object per job, see
slicing/stl_to_3mf.py) never has to know the source was ever an
assembly at all.** A `.3mf` is a zip container (the OPC package format)
holding an XML model file, conventionally at `3D/3dmodel.model` -
looked up directly by that exact path first, falling back to the first
entry ending in `.model` for producers that don't use the conventional
path. Parsed with the standard library's `xml.etree.ElementTree`
(namespace-stripped by taking each tag's local name only - the exact
namespace URI has varied slightly across spec revisions and producers,
but the element names this needs are stable across all of them), not a
third-party library - matching `parse_obj()`'s own from-scratch
precedent above, and consistent with this app's usual reach for the
standard library over a new pip dependency wherever the format is small
enough to parse directly.

**The 3MF "transform" attribute (12 space-separated numbers, a 4x3
affine matrix) is applied per `<build><item>`, and composed recursively
for nested `<components>`** - an object can be a direct `<mesh>`, or be
built entirely out of other objects via `<components>`, each with its
own transform relative to the parent (real for grouped/instanced parts
some CAD tools export this way, not just a theoretical case the spec
allows). A component's transform is composed with its parent's before
recursing, so a doubly-nested part ends up positioned correctly in world
space regardless of how many levels of grouping the original file used.

**A real, common case a first version of this missed entirely: a
slicer-authored `.3mf` routinely splits each real object out into its
own part, not just its own `<object>` inside one file.** Bambu Studio,
OrcaSlicer, and Creality Print (a real download - a two-part model
exported by Creality Print - reported exactly this) all do this for a
*project* export: the root `3D/3dmodel.model` holds no mesh data of its
own at all, just thin wrapper objects whose `<component>`/`<build><item>`
reference the real geometry in a *different* part (`3D/Objects/
object_2.model`, say) via the Production Extension's `p:path` attribute.
A real object id is only unique *within* the part that defines it, never
globally - two different parts can and do reuse the same small integer
ids independently. The first version of this only ever read the root
part, so a reference elsewhere in the same file resolved to nothing:
no crash, just an empty merged mesh and a "no mesh geometry found"
error - technically a clean failure, but wrong, for a file that
plainly has real printable geometry in it. Every part this actually
needs is now loaded lazily, the first time something references it, and
cached (`mesh.py`'s own `_3mfPackage`) rather than assumed to all live
in the one root file - a part is read and parsed once no matter how
many times an assembly reuses it.

**An object typed `support`/`solidsupport` is skipped entirely, not
merged in** - a `.3mf` that's actually a pre-sliced export (rather than
a raw model) can bundle its own generated supports as separate objects;
merging those into the geometry this app slices would double up against
the supports this app generates itself. Real, printable geometry
(`type="model"`, the default when unspecified, plus `"surface"`/
`"other"`) is never excluded - only these two support-specific types
are.

**Units are converted to millimeters once, at the very end, not
per-vertex before transforms are applied** - a `.3mf`'s declared unit
(`millimeter` by default; `micron`/`centimeter`/`inch`/`foot`/`meter`
are the other five the spec allows) applies consistently to every
coordinate and every transform's own translation alike, so scaling the
fully-computed final position by one constant factor converts
everything correctly in a single step, rather than needing the
conversion threaded through every intermediate transform composition.

**Errors are consistently `ValueError`, matching `parse_obj()`'s own
contract** - not a valid zip container, no `3D/3dmodel.model` (or
anything ending in `.model`) inside it, a `p:path` pointing at a part
that doesn't actually exist in the package, malformed transform/XML, no
`<build>` section, or a `<build>` that ends up referencing no actual
mesh geometry (every referenced object turned out to be support-typed,
say) each get their own clear message rather than a raw exception
type a caller would have to know to catch specially.

The upload form's own instant client-side preview still only
understands `.stl` (the vendored loader is STL-only, same limitation
`.obj`/`.zip` already have) - a `.3mf` selection shows "Preview
available after upload" rather than vendoring Three.js's heavier
`3MFLoader` (plus its own `fflate` dependency) for a look available
moments later anyway, once the real, post-slice preview (always from
the server's own converted `.stl`) is ready.

### Automatic mesh repair

`mesh_repair.repair_stl_bytes` runs once, centrally, in
`routers/user.py`'s `_stl_bytes_from_upload` - the single chokepoint
every upload already passes through (a direct `.stl`, a converted
`.obj`/`.3mf`, or each file pulled out of a `.zip`), so a broken mesh
gets one real chance to be fixed before it ever reaches the slicer.
OrcaSlicer's CLI has no repair flag of its own (that's a GUI-only
feature there, the "Fix through Netfabb" menu item) - without this, a
broken upload's only outcome was a `slice_failed` job with no real path
forward beyond re-exporting the model somewhere else first.

Two tiers, cheapest first: `trimesh`'s own normal/winding fix plus
small-hole fill (pure numpy/scipy/networkx) handles the common case - a
few flipped faces, one or two small gaps. `pymeshfix` (a dedicated,
compiled hole-filling algorithm) picks up anything trimesh's lighter
repair couldn't close - larger or messier holes, the kind a genuinely
bad scan or export actually produces. Never touches an already-correct
mesh (checked directly, not assumed - an identical mesh in produces
byte-identical output), and never raises or returns something worse
than what came in: if both tiers fail to produce a valid, watertight
result, the original bytes ship unchanged rather than whatever broken
intermediate state the attempt left behind.

**Two real bugs caught while building this, not anticipated in the
original design:**

Loading the uploaded STL bytes with `process=False` (trimesh's flag to
skip its own cleanup pass) made `is_watertight` read `False` for
essentially *every* mesh, regardless of whether the geometry was
actually fine - confirmed directly against an already-good test cube,
which came back reporting itself broken with volume `0`. The reason:
STL as a format never shares vertex indices between triangles - every
triangle stores its own independent copy of each vertex, even along a
shared edge - so without trimesh's merge-duplicate-vertices step on
load, adjacent triangles never register as actually connected.
`process=True` (the default, not `False`) is required for a correct
read, not just a style preference.

Separately: a mesh that comes back watertight and the right shape can
still have every normal pointing inward (a negative signed volume) -
fatal for 3D printing specifically, since a slicer determines inside
vs. outside from that same sign, so an inverted mesh can silently slice
as a shell with material on the wrong side rather than failing loudly
the way a non-watertight mesh does. Reproduced directly: repairing a
deliberately broken sphere (a multi-triangle hole, several faces'
winding flipped) via `pymeshfix` landed on a result that was watertight
and the exact right volume *magnitude* - just negative. `fix_normals()`
on a still-broken mesh doesn't reliably land on a globally outward-
facing result once it's patched up, so this needed its own explicit
check (`mesh.volume < 0` -> `mesh.invert()`), applied both after the
repair tiers and as a cheap standalone check for a mesh that was
already watertight but inverted to begin with - a real case some CAD/
export tools produce on their own, with no hole to repair at all.

**Verified live, not just in isolation:** a deliberately broken sphere
(the same hole-plus-flipped-faces case above) was confirmed to fail
OrcaSlicer directly first - `exit 156`, "didn't produce gcode" - before
this existed, ruling out "OrcaSlicer would have tolerated it anyway."
Uploaded through the real running app afterward, the same file came
back `status='sliced', slice_error=None`.

### Restoring an archived job, and one-click reprint

**Why this exists:** a `rejected`/`failed`/`done`/`expired` job had
no way back except a completely fresh upload, discarding any tuning
(a specific rotation that fixed a real slicing failure, an auto-fit
scale) it took real investigation to find. A reprint option, to print
another exactly as it was queued, is a deliberately different, narrower
action from restore, covered second below.

**"Restore & edit" (`jobs.restore_job()`, any `rejected`/`failed`/
`done`/`expired` job) copies the archived `.stl` into a brand-new,
independent draft - never moves it, so the original archived job and
its own event history are completely untouched, exactly per the
original to-do item's own requirement.** The new draft starts
pre-filled with the archived job's own `scale_factor`/`rotate_x/y/z`/
`supports_enabled`/`support_style` rather than plain defaults - the
whole point is reusing a previous submission including whatever tuning
it took to get there, not resetting to 100%/0°/0°/0° and risking the
exact same slicing failure all over again. Immediately schedules the
same `slice_and_update()` background task a fresh upload triggers
(seeded with those carried-over settings as the *first* attempt, not
defaults), and redirects straight to the new draft's own edit page -
unlike a fresh upload's redirect to the dashboard, there's always
exactly one resulting job here, never a zip's worth of several, so
there's no ambiguity about where to send the user.

**Restore is scoped to exactly `models.TERMINAL_STATUSES`
(`rejected`/`done`/`failed`/`expired`)** - the actual jobs whose files
genuinely moved to `archive/` and have no path back otherwise. A
`slice_failed` job is a *draft* (`models.DRAFT_STATUSES`), not an
archived one at all; its files
still live in `scratch/` and it already has a complete edit/re-slice/
delete path on the exact same edit page every draft uses.

**"Reprint" (`jobs.reprint_job()`, `done` only) is a different action
entirely, not restore-with-an-extra-step: it skips slicing altogether.**
A job that already finished printing successfully doesn't need to prove
itself again - reusing the exact archived `.makerbot` byte-for-byte is
both faster and more certain to reproduce the same result than
re-running OrcaSlicer/`mbotmake` against identical geometry and settings
a second time. Copies the archived `.stl`/`.makerbot`/`.supports.json`
straight into `queue/` (not `scratch/` - there's no draft stage at all
here) with a fresh `queued_at` (matching `submit_draft()`'s own
convention - genuinely joins the back of the line, not the original's
old position), reads the reused `.makerbot`'s own duration estimate the
same way a real slice would, and lands back on the dashboard already
`queued`.

**Deliberately narrower than restore, and why each excluded status
stays excluded:** not `rejected` (an admin turned it away for a reason
that reprinting the identical file unchanged doesn't address - "Restore
& edit" is the right tool there, letting an actual change happen before
resubmitting); not `expired` (a draft that never actually printed at
all has nothing proven to reprint); not `failed` (a failed *print* -
distinct from a failed *slice* - might have failed for a physical
reason, like this very session's own bed-adhesion incident, worth
checking or fixing before blindly retrying the identical file rather
than assuming the file itself was ever the problem).

Attempting either action on a status it doesn't support (reprinting a
`rejected` job, say) is rejected cleanly with a clear flash message via
the same `JobActionError` pattern every other job action already uses,
rather than a raw error or silent no-op.

### Downloadable support bundle

**Why this exists:** a single downloadable bundle - a `.tar.gz` of
errors, model files, and logs - covers offline bugfixing without
needing to be at the Pi's own terminal for it. After the app/Pi,
network, and printer are set up in place, an admin should be able to show up and
collect the support files. This deployment has zero internet access at
all (see project memory `queue3d-deployment-network`) - there's no way
to relay a live problem back for help the normal way, so the plan is
physical: generate the bundle on the spot, carry it out.

**Contents chosen from what every real bug investigated this project
has actually needed, not guessed at:** a safe, consistent copy of the
whole database (`backup.py`'s own `backup_database()` - the exact same
online-backup-API copy the automated backup feature already uses, not
a raw file read that could grab a half-written page mid-write, reused
rather than reimplemented), the model file the slicer was given for
every job that ever recorded a `slice_error` (an uploaded `.3mf` or
`.obj` is stored converted to STL, so the bundle names that file with
`.stl` rather than its upload's extension; whether it ultimately failed outright or
an automatic rotation retry fixed it - kept either way, since a
"fixed by auto-rotation" job's file is exactly the kind of thing worth
double-checking later), and the full activity log as plain text. The
database alone is genuinely the single most useful thing here - every
investigation this session actually ran (the fighter jet, Flexi_Seal,
the zip upload cap) started from knowing a job's exact settings/status/
history, and without the real model file alongside it, none of those
could have been reproduced or diagnosed at all.

**The service journal is included** (`journal.txt`) - see "Feedback and
the support bundle" below.

**No real names leave the site in it** (`pseudonyms.py`). Every user and
admin appears as a code like `user-3f9a2c`, and every model filename as
one like `file-81bc04.stl` - in the database copy, the activity log,
feedback, the journal, and anywhere they turn up in free text, URL-encoded
forms included. Model files are named `models/job-<id>.stl`. PIN and
password hashes are blanked in the database copy, which is then VACUUMed
so the old values don't linger in free pages. The codes are an HMAC with
a secret kept only on the Pi (`data/bundle_pseudonym_key` on the data
drive, never in the database), so the same person gets the same code in
every bundle, and nobody off site can turn a code back into a name.
**Admin > Support bundle codes** (`/admin/support-bundle/codes`, linked
from the dashboard) lists each account's code, on the Pi only. Scrubbing
free text is best effort - a name that isn't an account can't be
recognised - so the feedback forms ask people not to type names.
Checked against the Nov 11 field database: none of its account names,
filenames or password hashes appear anywhere in the bundle.

`GET /admin/support-bundle` builds the bundle into a fresh temp file
and streams it back as a real file download (`Content-Disposition:
attachment`, a timestamped filename), then deletes the temp file via a
`BackgroundTask` once the response has actually gone out - the same
"clean up after the response is sent, not before" shape used wherever
this app hands back a generated file. Reachable from a plain link on
the admin dashboard, right next to the existing backup-status line -
the same place an admin would already be looking when something needs
investigating.

The bundle's manifest counts match its contents; the activity log
reads back the real event sequence; the database copy contains the
exact captured `slice_error` text; a failing job's own `.stl` is
present under `models/` while a successful job's is correctly not. The
temp file is gone from disk immediately after the download completes,
and a non-admin hitting the route is redirected rather than handed the
file.

### Upload and slicing progress

Slicing (OrcaSlicer + `mbotmake`, both real subprocesses) can take minutes
for a large or support-dense model. `routers/user.py`'s `upload()` used to
block on that entirely before responding - the request just hung, with no
way to tell "still working" from "stuck." It now does the fast part
(validate, save the file, create the `Job` row as `submitted`) and hands
the slow part to a FastAPI `BackgroundTask` (`jobs.slice_and_update`,
opening its own `Session` since the request's is already closed by the
time a background task runs) - the response comes back immediately, and
the job finishes out of band.

Two independent indicators cover the two slow parts, deliberately using
different mechanisms because they're different kinds of "slow":

- **Receiving** (the file transfer itself) needs real byte-level progress,
  which only an XHR's own `upload.progress` event provides - a plain
  `<form>` submission gives no hook to show that at all. `user_dashboard.html`
  intercepts the form's submit, sends it manually via `XMLHttpRequest`, and
  drives a `<progress>` bar off that event. See "A real silent-upload-
  failure incident" below for why the completion handler *does* need to
  inspect the response, despite this section's own original design not
  thinking so.
- **Slicing** (server-side, duration unknown up front) is handled by
  `templates/_jobs_table.html`, included by the dashboard and also served
  standalone at `GET /dashboard/jobs-table`. While any row is still
  `submitted` it carries `hx-trigger="every 2s"` and polls itself; a
  `submitted` row shows a plain indeterminate `<progress></progress>` (no
  `value` attribute - browsers animate that on their own, no JS needed for
  the animation itself). Polling stops **on its own** the moment slicing
  finishes: the next re-rendered table simply doesn't carry the
  `hx-trigger` attribute any more once nothing is `submitted`, so there's
  nothing left telling htmx to keep asking - no separate "stop polling"
  signal to send or forget to send.

A validation failure (wrong extension, empty file, too large) is flashed
into the session (`request.session["flash_error"]`) and redirected the
same way a successful upload is, rather than re-rendering the dashboard
directly as the POST response - keeps `/upload`'s response shape
uniform (always a redirect to `/dashboard`) for the JS above, and is a
better-behaved POST-redirect-GET regardless: refreshing the dashboard
after a failed upload no longer re-triggers a browser's own "confirm form resubmission"
prompt the way re-rendering the POST response used to. (See the real
incident just below for the one real exception this design's own
"redirect the same way either way" idea ran into.)

The redirect after upload returns in a fraction of a second
even though the background slice is still running; a throttled transfer
shows the progress bar unhide and track real intermediate byte counts;
the dashboard row visibly moves from "slicing…" to `sliced`; and polling
requests stop the moment it does, request counts staying flat
afterward. (This predates the slice/submit
split below, which is why the end state here is `sliced` rather than
`queued`.)

### Slicing one model at a time

A real field session left one of two near-simultaneous uploads of the
same large model at `submitted` for good. `jobs.slice_and_update` now
only queues the slice: `slice_queue.py` runs them on one background
thread of its own, one at a time, in upload order. Two OrcaSlicer runs no
longer compete for the Pi's memory, and waiting slices don't hold
threads the web server needs for page requests.

- **What a `submitted` row says.** "waiting to slice - 2 models ahead of
  it" while queued, "slicing" while running, and which rotation retry is
  running if the first attempt failed (`slice_queue.describe`, a Jinja
  global as `slice_progress`). Shown on the dashboard and the edit page.
- **Timeouts stop the whole slice.** `pipeline.run_slice` starts
  `slice.py` in a process group of its own and kills the group on a
  timeout. `subprocess.run`'s own timeout killed only `slice.py`, then
  waited for its output pipe to close, which a still-running OrcaSlicer
  held open - so a hung slice never ended and its job never left
  `submitted`.
- **Interrupted slices fail at startup.** The queue is in memory, so a
  restart empties it. `jobs.fail_interrupted_slices()` runs at startup
  and marks every job still `submitted` as `slice_failed` ("interrupted
  because the app restarted"), so it can be re-sliced from its edit page.
- **Any draft can be deleted.** A zip often has the same model in
  several formats and only one is wanted, so Delete now shows on sliced
  drafts and on ones still waiting to slice, not just failed ones. A
  draft that's slicing right now can't be deleted until it finishes
  (`slice_queue.withdraw`).

### Print-time stoplight

Every queued, approved or (on the user's dashboard) sliced row on the
user's dashboard, the admin queue and the admin's old-jobs page is
tinted by its estimated print time, with a coloured edge and a badge
under its status: **green** under 2 hours, **yellow** 2-3 hours ("ask
first"), **red** over 3 hours ("too long"). A legend above each of those
tables (`_time_legend.html`) says what the colours mean. The edit page shows the same
estimate, coloured the same way, next to the filament amount - so a
student can see a print is too long and scale it down before
submitting, rather than finding out in the queue. It's hidden while a
re-slice is running or after a failed one, when it would be out of date. It uses the
corrected estimate (`jobs.corrected_duration_estimate_s`), the same one
shown as the print time, since the slicer's own runs about 40% short on
this printer. The thresholds are admin settings (green under 2 hours
and yellow up to 3 by default - `Settings.print_time_good_hours`/
`print_time_ask_hours`, schema 9.3.0), and the legend and badges follow
them. The colours are fixed rather than per theme, so they mean the same
thing everywhere.


### A real silent-upload-failure incident: XHR eating its own flash message

**What happened:** a real `.3mf` upload was reported as producing
nothing at all - no new job, no error message, and not even an activity-
log entry for the attempt. The file itself turned out to genuinely fail
this app's own `.3mf` parsing at the time (see "Uploading `.3mf` files"
above for the separate, real parsing gap that specific file also
exposed) - `routers/user.py`'s `upload()` correctly caught that and
called its own `fail()` helper, which sets `request.session["flash_error"]`
and returns a 303 redirect to `/dashboard`, exactly as designed. The
flash message was real, and was genuinely set. It just never reached
anyone.

**Root cause: XHR follows a same-origin redirect transparently, and
`GET /dashboard` pops (and clears) that flash message on every load -
including the one the JS upload script never sees.** The upload form's
own JS (see "Upload and slicing progress" above) sends the upload via
`XMLHttpRequest` for real byte-progress, and its `load` handler - once
the request settles - does its own separate `window.location.href =
"/dashboard"` navigation. But by the time that handler runs, the XHR
call has *already* transparently followed the server's 303 all the way
to a real `GET /dashboard` response, fully rendered flash message and
all - the JS's own completion handler never inspected that response
body at all, just used it as a signal that the request was "done."
`routers/user.py`'s `_dashboard_context()`/dashboard route reads the
flash message with `request.session.pop("flash_error", None)` - a
one-time read, gone the instant anything asks for it - so that
invisible, JS-never-displays-it fetch is what actually consumed it. The
JS's own later, real, visible navigation then fetches `/dashboard` a
*second* time, landing after the message is already gone: a perfectly
ordinary-looking dashboard, no error, and (since the failure happened in
validation, before any job or log row is ever written) no job and no
log entry either - completely indistinguishable from the upload having
silently done nothing.

**Fixed by never letting a failure redirect at all when the request
came from this JS, not by changing how the flash message itself
works.** The JS now sends `X-Requested-With: XMLHttpRequest` (the
conventional marker used for exactly this kind of detection), and
`upload()`'s `respond_with_message()` (what `fail()` now calls) responds
to that case directly - the real message as a plain-text body, on a
class-appropriate status (400 for an actual failure, 200 for a partial
zip success that still has something worth saying) - with no `Location`
header for XHR to auto-follow at all. A plain, JS-disabled
`<form method=post>` submission never sends that header, so it keeps
the original flash-and-redirect behavior, which was never actually
broken for that path - a real top-level navigation only ever happens
once, so there was never an invisible fetch to eat anything there.

**The JS side can no longer trust status code alone to mean "just
navigate," now that a genuine response can arrive as a direct 200
too** (the partial-zip-success case) - it checks `xhr.responseURL`
instead, which holds the *actual final URL XHR landed on*: still
`/upload` when the server responded directly, `/dashboard` only when a
plain, uneventful redirect was genuinely followed. Shows the message
either way when it isn't a plain redirect, then navigates itself once
there's actually been a moment to read it (immediately for a hard
failure - nothing to wait around for; after a few seconds for a partial
success, since real jobs were created and are worth going to look at).

**A long-standing bug, not new to this session's `.3mf` work** - this
upload form's XHR/progress-bar design predates this branch by a long
way; any validation failure on *any* format (a bad OBJ, an oversized
file, an empty one) has been silently invisible this same way for as
long as that design existed. It just happened to take a real `.3mf`
parsing failure to actually trigger it and get reported.

### A real stuck-slicing incident: subprocess stdin inheritance

**What happened:** an `.obj` file was uploaded and started slicing; the
status showed `submitted`, with the progress bar appearing to still be
working well past the point it should have finished.
Checked the real running process, not just the database: both `slice.py`
and its own child `mbotmake` were genuinely still alive, several minutes
in, but at essentially zero CPU time - not computing, blocked. `mbotmake`
has an internal `input()` call (line 929) on certain errors of its own -
here, a bed-centering sanity check (`assert -0.15 < xrel < 0.15`,
comparing the printed toolpath's actual bounding-box center to zero,
relative to its own width) failing for this particular model's geometry.
None of the three `subprocess.run()` calls in this pipeline
(`pipeline.run_slice`'s own, plus `slice.py`'s two - OrcaSlicer and
mbotmake) ever set `stdin` explicitly, so all three inherit whatever
stdin the app's own process has - a real terminal in normal dev/
deployment use (`/proc/<pid>/fd/0` pointing at a real
`/dev/pts/0`). That `input()` call was blocking forever waiting for a
keystroke nobody would ever type, rather than raising `EOFError`
immediately the way it does when stdin is already closed - which is
exactly what happened when this got reproduced from a context with no
real terminal attached, initially making it look like a one-off that
couldn't be reproduced until stdin was deliberately checked and
controlled for.

**Fixed with `stdin=subprocess.DEVNULL` on all three calls** - a job
that hits this now fails in well under a second with a clean error
instead of hanging for however long it takes the outer 600-second
`subprocess.run` timeout to fire (and even then, only the direct child
gets killed by that timeout - the blocked grandchild `mbotmake` would
otherwise leak indefinitely as an orphaned process, never actually
cleaned up). A normal successful slice
works unchanged with the fix in place - this only changes what an
*already-failing* run does, not the success path.

**The Christmas-tree model's own slicing failure is real and separate,
not something patched over** - an asymmetric shape whose naive
bounding-box centering (`stl_to_3mf.center_vertices`, based on the raw
mesh's min/max) doesn't line up closely enough with where the actual
print material ends up once sliced, and `mbotmake` refuses to proceed
rather than risk a mispositioned print. Deliberately not "fixed" by
loosening that assertion - it's third-party vendored code whose exact
tolerance reasoning isn't fully understood here, and weakening an
unfamiliar safety check to make one model pass risks silently producing
bad real-world prints for others instead of a clean, honest failure.

**Follow-up, same day: the centroid-based centering angle, on a second
failing upload.** `center_vertices()` itself was working exactly as designed (the raw
mesh's bounding box really did land at X/Y = 0,0 after it ran) - the
mismatch was that the model's bounding-box center and its actual
*surface* aren't in the same place for this shape. Computed three
candidate reference points for the real failing mesh directly: the
bounding-box center (what shipped originally), a plain vertex average
(tessellation-dependent - biased toward wherever the mesh happens to
have more/smaller triangles, not a sound choice), and an area-weighted
triangle centroid (tessellation-independent - a large triangle counts
the same as many small ones covering the same real area). The
area-weighted centroid came out meaningfully closer to zero than the
bounding-box center in the direction that mattered.

**`center_vertices()`/`surface_centroid_xy()` (`slicing/stl_to_3mf.py`)
switched from bounding-box to area-weighted-centroid centering**, and
`static/preview.js`'s `showModel()` updated with an identical
`surfaceCentroidXY()` calculation to match - the two have to stay in
lockstep (see either's own comment) or this reintroduces the exact
"preview and slice disagree on where an off-center model actually
sits" bug `center_vertices()` was originally built to prevent. On the
real failing model, using the actual OrcaSlicer + `mbotmake` pipeline,
re-slicing the identical mesh moved `yrel` from -0.232 (its original,
clearly-failing value) to -0.162 - a real, measured improvement in the
right direction. Two previously-
working models (a plain STL, and the overhang-supports test model with
supports enabled) still slice successfully and still produce correct
support-preview geometry with the new centering.

**Fully honest about the actual, incomplete result: this specific model
is asymmetric enough that -0.162 still narrowly misses the ±0.15
tolerance** - the fix is a genuine improvement (it will
likely resolve moderately-asymmetric models that would have failed
under pure bounding-box centering), not a claim that this particular
Christmas tree model now slices. A full volume-centroid calculation
(where the material really *is* in 3D, not just projected surface area)
might close the remaining gap, but needs a watertight, consistently-
wound mesh to compute correctly - a real risk for a mesh converted from
an arbitrary user-supplied OBJ that hasn't been validated as clean, and
not attempted here without first checking that precondition. Recorded
as the next concrete step on the "model repair"/centering to-do item,
with the specific numbers this attempt got to, rather than restarting
the investigation from scratch next time.

**Second real occurrence: `Flexi_Seal.stl` - same failure class, and the
volume-centroid follow-up actually tried, with a real answer.**
Resizing it has no effect, and mathematically could never help: `mbotmake`'s check
is a *ratio* - `(x_max + x_min) / (x_max - x_min)` - and a uniform scale
multiplies both the numerator and denominator by the identical factor,
leaving the ratio completely unchanged. Scaling this model was never
going to work, for any scale factor.

Checked the "next concrete step" noted above properly, now that a real
failing case was in hand: this mesh's edges are 99.98% manifold (19
non-manifold edges out of 78,779, a small, real but minor defect, not a
disqualifying one) and its signed volume comes out positive (consistent
winding overall), so a true volume centroid was actually computable, via
the standard signed-tetrahedron-decomposition algorithm. Tried it -
**and it made things worse, not better**: against the real
pipeline, `xrel` moved from 0.251 (the deployed area-weighted-surface
centering) to 0.311 with volume-centroid centering, in the wrong
direction. Reported honestly rather than pretending the "obvious next
step" panned out - it didn't.

**Real, working answer found instead: rotating the model.** Reasoned
through why the centroid shift made things worse rather than better:
`mbotmake`'s check specifically measures where *infill* (not the whole
model's surface or volume) ends up, and sparse infill only exists in a
model's actual solid interior - concentrated wherever the shape happens
to be thick, which a whole-mesh surface- or volume-centroid has no way
to know about without slicing first. That pointed at reorientation, not
a smarter static centering formula, as the real fix - directly the
"model controls" rotation feature already on the to-do list, not a
coincidence. Tested empirically rather than assumed: rotated the actual
failing mesh (re-centered after each rotation, same as any real upload
would be) at a sweep of angles about the vertical axis and re-sliced
each one through the real pipeline. A pure 90° rotation flipped which
axis failed (X started passing, Y started failing instead) rather than
fixing both at once - genuinely informative on its own, since it
shows rotation *does* change the outcome, just not trivially. A 45°
rotation passed both checks (`xrel` 0.09, `yrel` 0.11, both comfortably
inside ±0.15) and produced a real, complete `.makerbot` file.

**Immediate, real workaround exists today, before rotation controls are
built:** rotating a model roughly 45° about its vertical axis in any
external tool before uploading can resolve this exact failure class.
The in-app "rotate on
any axis" control (see README.md's model-controls to-do item) remains
the real fix, and this investigation is now a second, independent, real
data point motivating it - not just the Christmas tree's "stand it up
on its base" case, but general-purpose: some rotation
can resolve this class of failure when
no amount of resizing or recentering-only ever could.

**Third occurrence, much later: the "next concrete step" above actually
built properly, with a real precondition check this time - and tested
against the exact same `Flexi_Seal.stl` that made the earlier attempt
worse.** `slicing/stl_to_3mf.py` gained `volume_centroid_xy()` (the
signed-tetrahedron-decomposition formula) and `_is_watertight_consistent()`
- a real edge-pairing check (every directed edge appears exactly once,
with its exact reverse appearing exactly once elsewhere), not the
"99.98% manifold... a small, real but minor defect, not a disqualifying
one" judgment call the earlier attempt made. `center_vertices()` now
tries the volume centroid first, falling back to the existing
area-weighted surface centroid when the precondition isn't met.
`app/static/preview.js` got the identical logic (`isWatertightConsistent()`/
`volumeCentroidXY()`/`centroidXY()`) to stay in lockstep - verified by
temporarily logging both implementations' output side by side in a real
browser against the same uploaded model and confirming an exact
floating-point match, on both a mesh where volume centroid applies and
one where it falls back.

Re-ran `Flexi_Seal.stl` itself through this new code, the actual
question this needed answering: `_is_watertight_consistent()` correctly
reports it as **not** meeting the precondition (the same real defect the
earlier attempt chose to tolerate), so `volume_centroid_xy()` returns
`None` and centering falls back to the unchanged, already-shipped
surface centroid - confirmed by diffing the real pipeline's output
against an unmodified checkout on the identical file: `xrel`, `yrel`,
and `zrel` came out byte-for-byte identical (`0.18787388116763368`,
`0.02045185087603743`, `1.0210084033613445`) either way. This specific
regression can't recur - not because volume centroid is now smarter
about it, but because the stricter precondition correctly declines to
touch this mesh at all, same as it would have declined the first time
if it had checked this rigorously then. The two repo test models
(`testcube.stl`, `overhang_test.stl`) are both genuinely watertight and
do take the new volume-centroid path, re-sliced successfully through
the real pipeline with no regression.

**Still true, and not something this closes:** the actual reason
`Flexi_Seal.stl`-class models fail isn't centroid choice at all -
`mbotmake`'s check measures where *infill* ends up post-slicing, which
no pre-slicing centroid (surface or volume) can determine. Rotation
remains the real fix for that failure class, exactly as the second
occurrence above already concluded; this work only makes the centroid
calculation itself more physically accurate where it's actually safe to
use, and now provably can't make an already-marginal mesh worse by
guessing wrong about its watertightness.

### What release does

`jobs.release()` enforces the one-job-at-a-time rule, then calls
`printer.send_print_job()` (see `printer.py` - vendored from the validated
`../test-print/` proof-of-concept, since that directory isn't an
importable package) to actually upload the `.makerbot` and start the
print. The job is only marked `printing` in the database if that upload
genuinely succeeds - a failure (printer unreachable, not paired, rejected
mid-upload) leaves the job `approved` and shows the admin a clear error
instead, rather than claiming a print started that may not have.

Pairing (`pair_printer.py`, needs someone physically at the printer's
dial) saves an access token to `data/printer_auth.json`. The printer's
own address (`Settings.printer_host`/`printer_port`, defaulting to
this deployment's real printer at `192.168.0.254:9999`) is an
admin-configurable setting at `/admin/settings`, not an env var or a
hardcoded value - it lives in the database, so it survives every
redeploy the same way the rest of the app's own data does; see
`deploy/README.md`'s "Printer pairing" section for the full setup.
**Not actually a one-time-ever step, despite how that reads** - see
"Persistent printer connection" right below for why, and what that
does and doesn't fix.

**A countdown from the original estimate, alongside the live progress
built below - a fallback for whenever a live reading isn't
available, not a substitute for it.** While a job
is `printing`, both dashboards show a live "~N min remaining" (or "~N
min over the estimate" once it runs past zero, rather than freezing at
0:00 or hiding - the estimate is already known to run off in practice,
and pretending otherwise would be worse than just saying so) instead of
the flat total estimate shown for a queued/approved job.
`jobs.printing_eta()` computes `released_at + duration_estimate_s` once,
server-side; `static/countdown.js` re-renders it from the client's own
clock every 15s, so it keeps ticking between page loads and htmx polls
without a matching request each time. Deliberately reads the DOM fresh
on every tick rather than caching element references - some of these
spans live inside `_jobs_table.html`, which htmx replaces wholesale on
its own polling cycle, and a `<script>` tag doesn't re-run just because
it got swapped back in.

**A real bug, found by testing, not assumed:** `released_at` does *not*
reliably come back tzinfo-*naive* from SQLite, despite an earlier
version of this code (and this very paragraph) assuming it always
would. It's always written as UTC (`datetime.now(timezone.utc)`), but
whether it comes back naive or aware on a later read turned out to
depend on exactly how/when it's fetched - `.isoformat()` on an aware
value already appends its own `+00:00`, and the template appends a
literal `"Z"` on top of that for the browser's `Date()` to parse,
producing an invalid double-marked string (`...+00:00Z`) that silently
parsed as `Invalid Date` - surfacing as a literal "~NaNm over the
estimate" once an admin actually watched a live countdown tick.
`printing_eta()` now strips tzinfo unconditionally before doing the
arithmetic, the same defensive pattern `local_time()` already uses
elsewhere in this app for this identical ambiguity, rather than
trusting which way a given read happens to come back.

### Live print progress

**Why this exists:** percent-complete polling gives a substantially
more accurate live progress reading than a fixed, estimate-based
countdown. `get_system_information` (JSON-RPC, requires
authentication - `printer.system_information()`) returns a
`current_process` object while something's printing, undocumented by
MakerBot anywhere and never fully decoded in the earlier protocol
investigation. Investigated live, deliberately
carefully rather than assumed, since a wrong read here would be *worse*
than no read at all - a confidently-wrong percentage is worse than an
honest "estimate only":

- **Idle**: `current_process` is `null`.
- **Heating** (`step: "final_heating"`): `progress` climbs 0→100+ as the
  extruder approaches its target temperature, tracking roughly
  `(current_temperature - room_temp) / (target - room_temp)`. This is
  heating progress, not print progress.
- **Printing** (`step: "printing"`): `progress` tracks genuine print
  state, not just elapsed time - it resets to a low number and climbs
  again from there, independent of `elapsed_time`/`time_estimation`.
  `time_remaining`, by contrast, is a simple
  `time_estimation - elapsed_time` subtraction - useful as a live
  number, but not shown to be smarter than what `printing_eta()` below
  already computes from the estimate alone.

Given that, `jobs.print_progress(job)` only ever returns a percentage
for `step == "printing"` - every other step (including ones never
observed, since this firmware isn't documented) shows just its own name
instead of guessing what its `progress` scale means. Matched to the
right job by comparing `current_process.filename` against
`job.makerbot_path` (current_process carries no job id of its own) -
without that check, a stale reply or a reply belonging to a completely
different job could get attributed to the wrong row.

**Read-only and best-effort throughout, same as the camera capture
above:** `print_progress()` returns `None` - "no live reading right
now," not "0% done" - on any failure (printer unreachable, no active
process, filename mismatch), and the UI simply falls back to
`printing_eta()`'s estimate-based countdown when that happens, exactly
as if this feature didn't exist. A failed live read never blocks
anything else.

`GET /jobs/{id}/progress` (`routers/jobs.py`, same owner-or-admin access
as everything else there) serves the live fragment
(`_print_progress.html`) that both dashboards embed; `hx-trigger="load,
every 10s"` fires an immediate first fetch (so it isn't blank on page
load) and then keeps polling only for as long as the job is actually
`printing` - the same self-terminating pattern `_jobs_table.html`
already uses for slicing progress.

**`/admin/printer/info`** (`admin_printer_info.html`) shows the raw
`get_system_information` reply as-is - built for this investigation, and
kept as a real diagnostic page rather than thrown away, since MakerBot
never documented this method and a future investigation (see the
`complete`/`cancelled`/`error` fields noted in README.md's Printer to-do
list, towards detecting a print's outcome automatically) will need to
look at the raw shape again.

**Correcting the fallback estimate itself, from real history.** Even
with live progress now available, `printing_eta()`'s estimate-based
countdown still matters as the fallback for whenever a live reading
isn't. `_duration_correction_factor()` computes the median ratio of
actual to estimated duration across past `done` jobs, and
`printing_eta()` scales the current job's estimate by it. Deliberately
narrow about what counts as a valid data point:

- Only `done` jobs, never `failed` ones - a failed print's duration says
  nothing about how long a full print takes; it could have been cut
  short at any point (a cancelled print finishing early would pull the
  correction *downward*, exactly backwards), which would corrupt the
  correction rather than improve it.
- Median, not mean, so one unusually slow print doesn't dominate every
  future estimate as more data accumulates.
- `max(1.0, ...)` - only ever corrects upward, since underestimating is
  the specific, observed problem. No evidence yet that a future estimate
  running long needs correcting the other way, and assuming so on no
  evidence could make things worse, not better.

**Each job's own "actual" duration prefers `Job.actual_duration_s` -
the printer's own `current_process.elapsed_time` - over the
`finished_at - released_at` wall-clock gap.** `finished_at` is when an
admin clicked "Mark done" (or the automatic poller caught it), not
necessarily the exact moment the printer itself actually finished - any
delay between the two inflated every ratio computed from the wall-clock
figure alone. `mark_finished()` now captures `current_process.elapsed_time`
directly, whenever a reading is available and its `filename` matches
this job's `makerbot_path`: the automatic-detection path
(`check_and_finish_active_print`) passes through the very reading that
already confirmed completion, rather than risking a second read moments
later that might miss it entirely (the printer can clear
`current_process` right as a print ends); the manual Mark done/Mark
failed path takes its own fresh, best-effort one. Not every job ends up
with `actual_duration_s` - a live read can still fail exactly when it
matters most, the same reason that motivated the printer status
banner/pairing button in the first place - so `_duration_correction_factor()`
falls back to the wall-clock figure per job whenever it's missing,
rather than requiring every single job to have it. Verified against
`simulator/printer_simulator.py` (which reports a real `elapsed_time`
in its own `current_process`, built alongside this specifically to test
it): a job's `actual_duration_s` came back matching the simulator's own
elapsed seconds exactly, confirmed distinct from the much larger
wall-clock gap a deliberately unrealistic `duration_estimate_s` made
obvious.

**Applied everywhere a duration is shown, not just the live printing
countdown.** Caught live: a job showed a 20-minute estimate at queue
time, then a *different*, corrected number once released - the same
job's own estimate silently depending on which page happened to look at
it, when it should just be the one best-available number everywhere,
consistently. `corrected_duration_estimate_s(session, job)` is the one
place any displayed duration goes through now (queued/approved/sliced
jobs' "est. N min," not just `printing_eta()`), computed once per row in
`_dashboard_context()` (both routers) and passed down as
`row.duration_estimate_s` rather than templates reaching for
`job.duration_estimate_s` directly.

### Automatic completion detection

**Why this exists:** this exact investigation found that
every real photo-capture failure that day traced back to the same root
cause - the connection dying in the gap between a print *actually*
finishing and an admin *noticing* and clicking "Mark done." Closing that
gap is the whole point, not just saving a click - `jobs.mark_finished()`
now runs the moment the printer itself reports the print is over, using
whichever connection was already live from the most recent progress
poll, not one that's had time to go idle or get killed by a cancel while
nobody was looking.

**A background thread, not tied to any request or open browser tab.**
Relying on the live-progress UI polling (`GET /jobs/{id}/progress`)
alone would only catch completion while someone happened to have the
dashboard open - `jobs.start_auto_finish_poller()` (started once, from
`main.py`'s startup handler) runs independently on a daemon thread,
checking every 15 seconds via `jobs.check_and_finish_active_print()`:
if nothing is `printing`, it skips the printer entirely - no network
call, no cost, most of the time. Otherwise it reads `system_information()`
(the same call `print_progress()` already uses) and act only on an
*explicit* positive signal from `current_process` - `complete`,
`cancelled`, or a truthy `error` - never on absence or ambiguity. If
`current_process` has already gone missing or stopped matching the
job's file by the time this polls (the printer cleared it before an
in-between check caught the transition, or the connection simply isn't
reachable that round), this does nothing and leaves the job `printing`,
same as if the feature didn't exist - it never guesses at an outcome it
can't actually confirm.

**The manual Mark done/Mark failed buttons are completely unchanged** -
this is a safety net layered on top of them, not a replacement. A
detected outcome is logged with actor `"system"` (same convention
`cleanup_drafts.py` already uses for automated draft expiry), with a
`detail` prefix distinguishing *why* ("detected automatically - print
complete" / "... cancelled at the printer" / "... printer reported an
error: ..."), so the activity log always shows whether a given
done/failed was a human's click or the poller's own.
`mark_finished()`'s `admin` parameter is `Admin | None` accordingly -
`None` for this automatic path, a real `Admin` for the existing manual
one - both go through the exact same status transition, photo capture,
and archiving logic either way.

A filename-matched job's photo-capture attempt still runs for the
automatic path exactly as it does for the manual one (and fails
gracefully under the same conditions), rather than being skipped.

### `finished_at` now stamped after the photo attempt, not before

Once the above meant `mark_finished()` typically runs
within ~15s of the printer actually reporting a print over, there's no
longer a real reason to stamp `Job.finished_at` at the very start of
that function, before spending a few seconds trying to reach the
camera, rather than letting the whole "wrap this job up" sequence
(status, archiving, photo attempt) finish first. `capture_photo()`'s own
connect+capture timeouts keep the worst case bounded - well under a
minute even on total camera failure (see `printer.py`) - so this can't
reintroduce anything close to the multi-minute drift a slow-to-notice
manual "Mark done" click used to cause, which is what this timestamp's
accuracy actually matters for: `_duration_correction_factor` feeds
directly off `finished_at - released_at` for every future print's ETA.

The reorder changes *when* `finished_at` lands, not what else gets
recorded - a failed photo capture (`PrinterError`) still delays it the
same way a successful one does, while correctly leaving
`photo_path` `None` and `failure_reason` set.

### When the clock is wrong

The Pi loses time whenever its power is cut (see deploy/README.md's "The
clock, and cutting the power"). So the activity log, a job's log and the
backup history are ordered by row id, the order things were recorded in,
not by time. A last backup dated in the future counts as overdue. The
admin dashboard fetches `/admin/clock` and warns if it's more than five
minutes from the browser's clock.

### Persistent printer connection

**Why this exists - a real hardware limitation, not
theoretical:** a pairing token is only good for exactly one authenticated
session, true in three separate ways against the real printer: a second,
*simultaneous* connection with the same token is rejected while the first
stays open; a new connection after cleanly closing the first also fails;
and - ruling out our own client sending something the printer could
reasonably react badly to, like an abrupt TCP reset - it still fails
after a deliberately graceful close (half-closed write side, drained to
zero unread bytes, only then closed). That third case is what
makes this conclusive: it isn't a disconnect-handling bug in
`_MakerBotClient`, it's how the printer's tokens actually behave. Its
own firmware release notes (their support site is
JS-rendered - a plain fetch gets nothing, needs a real browser to see
it) show `2.6.2` build `734`, what this printer runs, is the *last* firmware
MakerBot ever shipped for the Replicator+ line, so this isn't a bug an
update would fix even if one existed. Best guess: a
deliberate one-token-per-session design, probably matching how MakerBot's
own client software already behaves.

The original design here connected fresh and re-authenticated for every
single `send_print_job()` call - which the finding above means would only
ever have worked for the *first* release after any given pairing, and
failed authentication on every one after that. `_PersistentConnection`
(`printer.py`) is the fix: one `_MakerBotClient`, authenticated once, held
open and reused across every call for as long as it stays healthy, rather
than reconnecting per action. `send_print_job()`'s own public signature
didn't change at all - `jobs.release()` needed zero changes - the whole
fix is internal to `printer.py`.

- Before reusing the held connection, a cheap `handshake` call acts as a
  health check; if that fails (printer rebooted, network dropped, the
  connection just isn't alive any more), the dead client is dropped and a
  fresh one is connected+authenticated in its place - which will itself
  fail if the *previous* session already spent the saved token, correctly
  surfacing as "this needs re-pairing," not a confusing raw exception.
- A connection is only dropped when it's actually gone: the socket
  errored, or the reader thread exited because the printer closed it.
  A request that times out, or gets a JSON-RPC error reply, leaves the
  session in place - dropping it would spend a token that still works.
  The health-check `handshake` gets 5 seconds, then one more try with
  20, before the connection is given up on. Through 9.2.2, any failed
  status read or health check dropped the connection, and the
  auto-finish poller reads status every 15 seconds for the whole
  print, so one slow reply cost a re-pairing. On 2026-11-03 the field
  install's connection was dropped partway through a print: the print
  had to be marked done by hand and its photo couldn't be taken. Nothing
  recorded why, which the next point addresses.
- When a connection is dropped, the time and reason are kept, and the
  next "needs re-pairing" error includes them ("The previous connection
  was dropped at ... UTC (...)"), so the activity log and support bundle
  show what ended the session. A successful pairing clears it.
- A failed print upload still always drops the connection: part of a
  `put_raw`'s raw bytes may already be on the wire, so the next request
  can't be trusted to line up.
- `self._lock` (an `RLock`) is held for the full duration of one logical
  operation (health-check-then-do-the-real-thing), not just around
  individual `request()` calls - coarser than true request/response
  pipelining would need, but it guarantees two things that actually
  matter here: a file upload's `put_raw` announcement and its raw bytes
  always land back-to-back with nothing else interleaved on the wire, and
  a health check from one caller can never race a real upload from
  another.
- `close_connection()` (called from `main.py`'s shutdown handler) closes
  the held connection cleanly on app shutdown/restart - not required for
  correctness (the OS reclaims the socket on process exit regardless),
  just tidy; the next call reconnects lazily either way.

**What this does and doesn't actually fix - stated plainly, since it's
easy to oversell:** it fixes releasing *multiple* jobs without needing to
re-pair between each one, for as long as the app keeps running and the
connection stays healthy - previously broken outright. It does **not**
make pairing a true one-time-forever step: restarting the app, or the
printer being power-cycled (its normal day-to-day usage pattern here),
still drops the connection and needs one more dial-press before the next
release. That's an inherent consequence of how the printer's tokens work,
not something client-side code can engineer around.

Verified live against the real printer, not assumed from the fix's
design alone: three separate calls through `_PersistentConnection`
returned the exact same connection object and stayed authenticated
throughout, with no reconnect needed between them; separately, a second
process was started fresh specifically to exercise the failure path, and
correctly got the clear "needs re-pairing" `PrinterError` rather than a
confusing raw exception, since that process's connection attempt was
inherently a second session against an already-spent token.

### Automatic retry through a slow printer boot

**Why this exists - a real, observed timing issue, not theoretical:**
the printer's TCP/JSON-RPC port (9999) has been seen answering well
before its HTTP pairing service (port 80, `/auth`) is actually ready -
in one case by close to a minute, with `/auth` returning a plain 503
the whole time it's still coming up. Since the printer is normally
power-cycled rather than left running continuously (see "Persistent
printer connection" above), pairing right after power-on used to fail
outright on timing alone, with nothing actually wrong - the only fix
was trying again by hand a minute later.

`printer._auth_get()` now accepts a `retry_timeout`, retrying on any
`URLError` - a connection refused/timeout (nothing listening yet) or
an HTTPError like that 503 (listening, but not ready) both mean "try
again shortly," not "pairing actually failed." `pair()` applies this
only to its very first request (`response_type=code`): by the time any
later call in the same flow runs, the HTTP service already proved
itself reachable moments ago, so retrying those too would just mask a
real failure for longer, not help. Default window is 90s - comfortably
past the roughly-a-minute observed in practice, without hanging
drastically long against a printer that's genuinely unreachable for an
unrelated reason.

Surfaced distinctly, not silently: `pair()` takes an `on_connecting`
callback (alongside the existing `on_waiting`, for the already-separate
"now waiting on a human to press the dial" phase), fired once a retry
is actually underway - `pair_printer.py` prints a plain message
explaining this is normal; the admin dashboard's "Pair printer" flow
(`start_pairing()`/`_pairing_state["phase"]`) shows its own distinct
banner instead of the generic "press the dial" one, which would have
been actively misleading before anything's even reached the printer's
screen yet.

Verified against `simulator/printer_simulator.py`'s `--auth-startup-delay`
(built alongside this fix specifically to test it - see that script's
own README): confirmed pairing retries through and succeeds once the
simulated service comes up, gives up cleanly with a clear error once a
shorter retry window is deliberately exceeded, and - unchanged from
before - pairs immediately with no retry at all when the service is
already up, the overwhelmingly common case.

### Detecting a print started outside the app entirely

**A real incident, not a hypothetical:** after a bed-adhesion failure
mid-print, the user paused and cancelled the job using the printer's
own physical dial (triggering `check_and_finish_active_print`'s normal
`cancelled` detection, correctly marking it `failed`), fixed the bed,
then reprinted directly from the printer's own on-device menu - never
touching the app at all. The app had no way to notice: `check_and_
finish_active_print` only ever calls `system_information()` when its
own database *already* believes a job is `printing` - a print started
any other way was completely invisible to it, then and after.

**`jobs.printer_currently_busy()`** breaks that assumption - it reads
the printer's live `current_process` unconditionally, not gated behind
the app's own belief about what's happening. Genuinely still in
progress (not yet `complete`/`cancelled`/`error` - the same three-way
read `check_and_finish_active_print` already uses) means busy,
regardless of how it started. `jobs.untracked_print_in_progress()`
layers the database on top of that: busy, but nothing in the queue is
marked `printing` - it must have started some other way.

**Two places this now matters, to guard against sending a job while
it's already mid-print:**
- `release()` checks live printer state in addition to its existing
  database-only "already printing" check - a second job can no longer
  be sent while the printer is physically busy, even if nothing in the
  app's own records says so. The existing DB check still runs first
  (cheaper, and gives the more specific "job #N is already printing"
  message when it applies); the live check only matters for exactly the
  case the DB check can't see.
- The admin dashboard shows a live banner - checked fresh on every
  page load, never cached, so it can't show stale - whenever this
  mismatch exists. The background poller (`_log_untracked_print_once`,
  called alongside `check_and_finish_active_print` every 15s) also logs
  it once per episode, not on every tick for however long it continues,
  so it's in the permanent activity log too, not just visible while an
  admin happens to have the dashboard open at the time.

A genuinely-printing reply, an idle one, a
just-completed one, and an unreachable printer (`PrinterError`, which
fails open rather than block a release on a check it couldn't
actually perform) all produce the correct busy/not-busy read.
`release()` raises and leaves the job untouched (still
`approved`) when the printer disagrees with the database, and
succeeds normally when genuinely idle. A job already correctly tracked
as `printing` is never misidentified as "untracked" even though the
printer legitimately reports busy for it; the poller logs exactly
once when an untracked episode begins, stays silent through repeated
ticks of the same episode, and logs again for a genuinely new one
after the first clears. The dashboard banner renders accordingly, and
a real release attempt is blocked with the intended message.

**The banner resolves the printer's raw filename back to a real job,
not just a bare number.** The printer's own filename alone (e.g.
"29.makerbot") doesn't read as anything meaningful on its own -
every file this app ever sends is named exactly `"<job id>.makerbot"`
(see `storage.queue_paths`/`archive_paths`), and the printer's own
on-device "reprint" option resends that exact same file - so the
filename genuinely *is* the original job's id, not a meaningless
string. `jobs._job_from_makerbot_filename` parses that id back out and
looks the job up (regardless of its current status - by now it's most
likely `done`/`failed`/whatever, never still `printing`, which is the
whole point), and `untracked_print_in_progress` resolves its submitter
alongside it. The dashboard banner now reads "job #4 ('bed_adhesion_
test.stl', submitted by alex) - recorded here as 'failed'" with a link
to that job's own log, rather than a number an admin would have had to
go cross-reference by hand - in this feature's own real motivating
incident, that "failed" status is exactly what shows it's the same
job being reprinted at the dial. Falls back to the raw filename,
unchanged, if it doesn't parse as one of this app's ids at all or that
id no longer exists - including through a directory-prefixed filename;
an unrecognized name
and a numeric-but-nonexistent id both correctly fall back to no match,
with the full message rendered end-to-end.

### Printer camera

**Why this exists:** both the submitting user and an admin
should be able to see what actually happened to a print, not just a status
word - and an admin specifically needs to be able to visually confirm
which physical print on the bed belongs to which submitter's claim.
`jobs.mark_finished()` now captures a photo of the build plate,
automatically, the moment a job is marked done or failed - regardless of
which outcome - and links it from the job's own log, the global activity
log, and the submitting user's dashboard row.

**The protocol (reverse-engineered, undocumented by MakerBot):** there's
no true one-shot "take a photo" method on this firmware -
`request_camera_frame`/`get_available_cameras`/`get_camera_frame` are all
`method not found`. What actually works is
`request_camera_stream`: the printer immediately starts pushing frames
continuously on the same JSON-RPC socket, each one a 16-byte big-endian
binary header (`frame_size, width, height`, and a 4th field whose meaning
isn't identified) immediately followed by exactly `frame_size` bytes of a
real JPEG image - 640x480, roughly 4fps, roughly 33-34KB/frame observed.
`end_camera_stream` stops it. `capture_one_frame()` (`printer.py`) drives
this: request the stream, hand the *first* frame back to the caller,
request the stream to stop.

**Two bugs this surfaced, both found by testing against the real
printer, not in review:**

1. **Binary frame data isn't JSON, and can't share a naive parser with
   the frames that are.** The wire format is otherwise "concatenated JSON
   objects, framed by brace-counting" (see `_extract_message`) - fine for
   ordinary request/response traffic, but raw JPEG bytes routinely contain
   byte values equal to `{`/`}`, and brace-counting straight into one
   crashes with a `UnicodeDecodeError` trying to `json.loads` binary
   nonsense. Everything stays on the *one* reader
   thread that's already reading the socket (`_read_loop`/
   `_consume_camera_frame`), handing a captured frame to the waiting
   caller through a `queue.Queue` instead - a thread blocked in `recv()`
   doesn't notice a "please stop" flag until data actually arrives, so
   handing the socket off to a second thread mid-stream would just race
   for it.

   Frame boundaries within that one thread don't assume every
   single frame is preceded by its own `camera_frame` JSON-RPC
   notification (only the very first one necessarily is) - subsequent
   frames in the stream aren't necessarily preceded by a fresh
   notification, and guessing wrong would mean trying to brace-count
   straight into the next frame's raw binary header, the exact same crash
   as above. The fix doesn't guess: while a capture is active (or was, recently -
   see `_camera_mode_until`, a *sliding* deadline that keeps extending as
   long as frames keep arriving, since the printer keeps pushing for an
   unpredictable stretch after `end_camera_stream`), `_read_loop` peeks at
   the next byte before attempting to parse anything as JSON at all. A raw
   frame's binary header can never start with `{` - that would make its
   declared `frame_size` a nonsense value in the billions - so this cheap,
   structural check tells raw frame data apart from a real JSON message
   (a notification, or the `end_camera_stream` reply) without needing to
   assume which one is coming next.

2. **Killing a process that holds the connection with `SIGKILL` (`kill
   -9`) instead of letting it shut down cleanly can wedge the printer's
   session state**, observed directly while iterating on the fix above:
   after a hard-killed test process (whose reader thread had already
   crashed from bug #1, leaving its socket open but unread), a *brand
   new* pairing's very first `authenticate` call was rejected outright
   with `AuthenticationException` - not the already-understood
   already-spent-token case (see "Persistent printer connection" above),
   since this was a token that had never been used. This is why
   `close_connection()` (`main.py`'s shutdown handler) matters in
   practice, not just tidiness: a normal shutdown (`SIGTERM`) reaches it
   and closes the socket cleanly; forcibly killing the process does not,
   and the printer's firmware appears not to reliably notice the
   connection is gone until something like a power cycle. Not something
   client-side code can engineer around further - just a real operational
   note (and the reason a couple of test cycles during this feature's own
   development needed the printer power-cycled to recover).

3. **A successfully-captured frame was being discarded because of a
   failure in the cleanup step *after* it, not the capture itself** -
   caught live, from the very first real end-to-end success of automatic
   completion detection (see that section above): the job's log showed
   `"photo capture failed: No response to 'end_camera_stream' within
   10s"` - that specific error only happens *after* a real frame is
   already sitting in hand, while waiting for the printer to acknowledge
   "okay, I'll stop pushing frames now." The old code required that
   acknowledgment to succeed before returning the frame at all, so a
   slow/missing reply (plausibly the printer being genuinely busy
   settling right at print completion - the exact moment this now gets
   called from) threw the photo away for a reason that had nothing to do
   with whether the photo itself was good. Fixed: `end_camera_stream`'s
   own failure is now caught and ignored - safe to do, since the sliding
   grace-period window (`_camera_mode_until`) already keeps the reader
   thread correctly consuming/discarding any further trailing frames
   regardless of whether this specific acknowledgment ever arrives.
   Verified with a focused unit test (mocking `request()` to simulate
   exactly this sequence) before deploying, not just reasoned about.

**Failure handling:** `capture_photo()` (`printer.py`) raises
`PrinterError` on any failure - camera unreachable, printer powered off,
a capture that time out - and `mark_finished()` treats that as
"no photo this time," never as a reason to block recording the job's
actual outcome. The reason for a missing photo is still recorded in that
job's log entry either way (`"photo captured"` or `"photo capture failed:
..."`), so a missing photo reads as "camera unavailable at that moment,"
not silence.

`Job.photo_path` (nullable, added in schema `2.4.0`) points at
`archive/{job_id}.photo.jpg`, saved directly there rather than through
`scratch/`/`queue/` first - unlike the stl/makerbot/supports files, a
job's photo only ever exists once the job has already reached a terminal
state. Served via `/jobs/{id}/photo.jpg` (`routers/jobs.py`), same
access rule as the model/supports files: the job's own owner, or any
admin.

### Printer status and in-app pairing

**Why this exists:** a real incident during this feature's own
development, not a hypothetical - repeated test pairings against the
same physical printer left the real production app's long-held
connection unable to reconnect, and the only way to find out was a
release failing with a raw "couldn't establish a connection" error and
no indication of what to do about it. The admin dashboard now shows the
printer's connection state plainly (`_printer_status.html`,
`printer.connection_status()`), and a "Pair printer" button
(`POST /admin/printer/pair`) starts pairing right from the dashboard,
instead of needing shell access to run `pair_printer.py` by hand.

**Deliberately never checks the actual connection to answer "what's the
status":** `connection_status()` only reports the outcome of the most
recent *real* attempt (a release or a photo capture) - it never itself
opens a connection or tries to authenticate just to answer a status
question. This isn't a shortcut, it's a hard requirement given how the
printer's tokens work (see "Persistent printer connection" above): a
token is good for exactly one authenticated session, so a speculative
"let's just check if this token still works" call, if it happened to
succeed, would spend that session before the real work ever gets to use
it - as happened once during debugging, when exactly such a check ended
up
being the thing that used up its one shot, requiring yet another
dial-press to actually fix anything. One of four states, tracked on
`_PersistentConnection`:

- `connected` - currently holding a live, authenticated connection.
- `needs_pairing` - never paired, or the last real attempt's failure
  looked like an authentication problem (the printer's own
  `AuthenticationException`).
- `unreachable` - the last real attempt's failure looked like a network
  problem instead (timeout, connection refused).
- `unknown` - paired at some point, but nothing has actually been
  attempted against the printer yet this run, so whether that token
  still works genuinely isn't known without trying it for real. Shown
  as a neutral "not yet verified this session," not an error.

**The "Pair printer" button is shown for all four states, not just
`needs_pairing` - a deliberate change from this feature's first version,
made after a real incident exposed why that gating was wrong.** This
status is in-memory only (see `_PersistentConnection.__init__`) and
therefore can't survive an app restart - a real one happened between a
photo-capture failure that correctly recorded `needs_pairing` and the
next page load, silently resetting the banner back to `unknown` with no
button, even though the connection genuinely still needed re-pairing.
Rather than try to make the status survive restarts, the fix is
structural: the status text stays best-effort and is never load-bearing
for whether the fix is available. Clicking "Pair printer" is safe regardless of the
current status - `start_pairing()` only ever requests a new token over
HTTP and saves it; it never touches or re-authenticates an
already-`connected` client, so it can't break a connection that's
actually still working unless that new pairing is actually completed
(dial pressed). The only real side effect of clicking it unnecessarily:
if a job is actively printing, it pops a pairing prompt on the printer's
own screen - a momentary surprise for whoever's standing there, not
something that touches the physical print itself (same control-plane/
physical-printing separation already established throughout this
section).

**Pairing runs in a background thread, not inline in the request:**
`pair()` blocks for up to two minutes waiting on a real dial-press -
tying up an HTTP request handler for that long would be its own problem.
`printer.start_pairing()` starts it on a daemon thread and returns
immediately; the dashboard redirects back to itself, sees pairing is now
in progress, and polls `GET /admin/printer-status` every 2 seconds via
htmx until it finishes - the exact same self-terminating pattern
`_jobs_table.html` already uses for slicing progress (see "Upload and
slicing progress" above): the re-rendered fragment simply stops carrying
`hx-trigger` once there's nothing left to wait for, so there's no
separate "stop polling" signal to manage. A failed attempt's error stays
visible on the dashboard (via `pairing_status()`) until either a retry
succeeds or someone tries again - it doesn't just silently disappear.

**A real, live report caught a confusing message right after a genuine
success:** pairing via the button, then pressing the dial, then seeing
the dashboard say "connection not yet verified this session" reads as
"that didn't work" - even though it did (the saved token's
file had just been rewritten, and a real request right afterward
succeeded). The wording was accurate but not distinguishing "never tried
anything" from "just succeeded, deliberately not verified yet" (see
above for why a fresh token is never speculatively checked) - both
looked identical. `pairing_status()`'s `just_succeeded` flag (set the
moment `start_pairing()`'s background thread actually saves a new token,
cleared the moment a new attempt starts) lets the dashboard say "Pairing
succeeded - ready for the next release or capture" specifically for that
window, instead of the generic "not yet verified" message that reads as
a possible failure.

### Account actions in the activity log

**Why this exists:** every account action is captured in
the activity log, not just job actions - registration, disable, re-enable, and delete, not
just job actions. `JobEvent.job_id` (schema `2.5.0`) is now nullable for
exactly this: `None` for an account lifecycle action that isn't tied to
any one job, with the affected user's name in `detail` instead of a
job's filename. `all_events()`'s join with `Job` became an outer join
accordingly - an inner join would silently drop every account row from
the global log, since there's no job on the other side of it to match.
`admin_log.html` shows `(account)` in the File column for these rows
instead of a job link. Logged from `routers/user.py`'s `signup` (actor is
the new user themselves, action `user_registered`) and
`routers/admin.py`'s disable/enable/delete endpoints (actor is the
admin, action `user_disabled`/`user_enabled`/`user_deleted`) - "delete
all" logs one row per user actually deleted, not one combined entry, so
each is still individually visible in the log.

**A different kind of migration than the ones before it:** every prior
`MIGRATIONS` entry was a plain `ALTER TABLE ... ADD COLUMN` - additive,
one statement. Relaxing an existing column's `NOT NULL` constraint isn't
something SQLite supports via `ALTER TABLE` at all, so `_migrate_to_2_5_0`
uses SQLite's standard workaround instead: create a new table with the
relaxed schema, copy every row across unchanged, drop the old table,
rename the new one into its place, recreate the index. Tested the same
way as every migration here - a fresh database (this shape comes
straight from `create_all()`, no migration involved), and a real copy of
the user's own production database: version recorded
correctly, every existing row preserved with its original `job_id`
intact, not touched by the "constraint" that's now just permissive
rather than required.

**Caught only after the fact, worth remembering:** `models.py`,
`db.py`, and every router are the *actual* files the user's live dev
server runs, not a copy - `uvicorn --reload` watches them directly, so
saving this migration mid-development applied it to the user's real
production database automatically, the moment the file changed, well
before it had been reviewed or tested in isolation. It happened to be
safe here (a purely additive relaxation can't corrupt data that already
satisfied the stricter constraint), but it's a real gap in how this
project's schema changes get validated: there's no separation between
"editing the code" and "it's live on the real database" when the dev
server has `--reload` watching the actual repo. Test a *risky* migration
(a rename, a backfill, anything that touches existing data - see
"Database migrations" above for why `2.1.0` needed exactly that
distinction) against an isolated copy of the database first, not the
live one, regardless of how confident the migration looks on paper.

### Themes

**Per-account, not per-browser, and not site-wide.** Each account -
user or admin - picks its own theme and light/dark mode independently
of any other account, persisting across logins and devices rather than
living in the browser or applying site-wide to everyone at once.
`User.theme`/`Admin.theme` (both nullable - `None` means "no preference
set, use the default") are the schema change this needs (`3.1.0`).

**`base.html`'s existing styles, refactored into CSS custom properties
under `:root` - "Default" + "Light" - with zero visible change.** A
future theme/mode combination adds a `[data-theme="<id>"]` and/or
`[data-theme="<id>"][data-mode="dark"]` block overriding just the tokens
it wants different, not a full copy of every rule in the file.
`themes.py` is the one list of selectable theme ids and mode ids ->
display names, shared by both settings pages and used to validate a
submitted choice, so a bad/stale value can never get saved and silently
fail to match anything in the CSS.

**Light/dark is its own axis, separate from theme, not folded into
it** - `User.theme_mode`/`Admin.theme_mode` (schema `3.2.0`, added right
after `theme` itself), so picking a theme and a mode are two independent
choices; every theme is expected to define both a light and a dark
palette, not just Default. This actually *superseded* an earlier design
choice in this same section: the first version of this feature had
`--bg`/`--text` default to the CSS Color 4 system keywords `Canvas`/
`CanvasText` specifically so the page kept following the OS's own light/
dark preference automatically. Once an explicit, saved, per-account mode
toggle existed, that became the wrong behavior, not just an unrelated
old decision to leave alone - a viewer who explicitly picks "Light"
should get light even if their OS is set to dark, and `Canvas`/
`CanvasText` can't do that; they just track the OS regardless of what
was chosen. Replaced with real hardcoded colors for both modes, and
`color-scheme` set explicitly to `light` or `dark` to match (not "light
dark") so native form controls (checkboxes, scrollbars) follow the
chosen mode too, not the OS.

**`templates_env.current_theme(request)`** is a Jinja *global* function,
not something threaded through every route's own context - `base.html`
(which every page extends) needs a viewer's theme on every single
render, and `request` is already available in every template regardless
of what its own route passed in (Starlette's Jinja2Templates adds it
automatically), so this only needs a global function reading
`request.session`, not a bigger context-passing change touching every
router. The per-page context key holding the *selected* theme string for
a settings page's own dropdown is named `selected_theme`, not
`current_theme` - a template context key sharing a name with a Jinja
global shadows the global, and breaks whatever tries to call it as a
function.

**Everything self-hosted, no exceptions - this app runs with zero
internet access (see "Deployment: zero internet access, by design"
above)**: any future theme's fonts, wallpaper images, or anything else
must ship as local static files, never a CDN or external URL.

**A real bug from a legitimate, deliberate usage pattern: two roles,
two tabs, one browser.** The user keeps a user session and an admin
session open side by side in the same browser on purpose - and nothing
about logging in as one role has ever cleared the other's session key
(not new to this feature, just never mattered until something actually
read both `admin_id` and `user_id` from the same session). The first
version of `current_theme()`/`current_mode()` unconditionally preferred
`admin_id` whenever it was present, so in a dual-session browser, the
*admin's* theme silently applied to the user's own pages too - not a
data bug (every account's stored preference was always correct going in
and coming out), a resolution bug in which account's preference got
looked at for a given page. Deliberately not fixed by clearing the other
role's session key on login - that would have broken the exact dual-tab
workflow that surfaced this - fixed instead in
`templates_env._signed_in_account()` by checking which role's page a
given request is actually for (`/admin/...` vs. everything else, the
same split `require_admin`/`require_user` already use), so each tab
resolves to its own role's preference regardless of what the other tab
in the same browser is doing. With the exact reported scenario - one
shared cookie holding both a user session (mode
`dark`) and an admin session (mode `light`) at once - `/dashboard`
and `/admin/dashboard` each independently resolve to the
right one.

**"Default" renamed to "Basic"; BMMS becomes the actual default, ahead
of deployment.** The "Default" theme's display name changed to "Basic"
(cosmetic only - `THEMES["default"]`'s display name, the id stays
`"default"`, so no schema/data implications at all), and separately,
"BMMS" became the actual default theme: `themes.DEFAULT_THEME` changed
from `"default"` to `"bmms"`, the same constant `current_theme()`/
`current_mode()` (templates_env.py) fall back to for *any* signed-in
account with no saved preference, and the same one
`routers/user.py`/`routers/admin.py`'s settings pages pre-select in the
dropdown for one too. A logged-out page (the two login pages, signup)
renders as its own separate `themes.LOGGED_OUT_THEME` constant (always
`"default"`/Basic) rather than following `DEFAULT_THEME` - kept as two
distinct constants precisely so a future change to the signed-in
default can never also change what a logged-out visitor sees.

**Applying the new default to every *existing* account, not just
future ones** needed an actual data migration
(`db._migrate_to_7_1_0`, schema `7.1.0`), the first one in this
project with no schema change behind it at all (see that migration's
own docstring, and `db.py`'s `MIGRATIONS` dict comment, for why it
still goes through the exact same version-keyed mechanism as a real
`ALTER TABLE`). Clears every `User`/`Admin.theme` back to `NULL` rather
than writing the literal string `"bmms"` - `NULL` already means "no
preference, follow whatever `DEFAULT_THEME` currently is," so an
account touched by this migration keeps following `DEFAULT_THEME`
automatically if it's ever changed again later, the same way it would
have before this migration ran, rather than staying permanently pinned
to `"bmms"` specifically because a one-time script happened to hardcode
it. `theme_mode` (light/dark) is left completely untouched - only the
theme was asked for. A real simulated upgrade (an
isolated database seeded with pre-existing accounts on explicit
themes, `schemaversion` rolled back to `7.0.0`, then `init_db()` run
again) clears every account's theme to `NULL` as expected; a
second `init_db()` run afterward leaves a since-changed theme alone -
the migration only ever runs once per database.

### The "Console" theme - sidebar nav, bordered sections, full width

**Why this exists:** the first real theme this app has
ever had beyond "Default" (see "Themes" above for the machinery this
was all built for, ahead of any second theme actually existing yet):
page links as tabs down the left instead of a top row, each page's
sections enclosed in a border with a contrasting title bar, and the
whole layout using the full browser width instead of the existing
720px-max, centered column.

**Achievable in CSS alone against the exact same markup every page
already renders, except for one specific thing.** The sidebar is just
`<header>` (already flex, already holding `{% block nav %}`'s plain list
of `<a>` tags plus the logout `<form>`) restyled from a horizontal bar
into a `flex-direction: column` sidebar with `align-items: stretch` so
each link/button fills the full width - no template touched anything
for that. The one thing pure CSS genuinely cannot do: group a `<h3>`
and the content that follows it - up to the next `<h3>`, or the end of
the page - into one bordered box. CSS has no "these siblings, up to a
stopping point" combinator, and every theme before this one only ever
needed color-token swaps, so nothing existed to hook into. Solved with a
small inline script instead of touching every template to add explicit
section markup: it walks every `<h3>` under `<main>`, wraps it and its
following siblings in a new `.console-section` div, and re-runs after
every htmx swap (`htmx:afterSwap`) - some sections, like the jobs table,
replace themselves wholesale via polling, and a swapped-in fragment
needs re-wrapping the same way the initial page load did. Gated on
`document.documentElement.getAttribute("data-theme") === "console"` at
the top, so it's a complete no-op under Default or any future
color-only theme.

**`<main>` added around `{% block content %}` and the version footer**
(schema/markup change in `base.html`, not just CSS) - the one structural
template change this needed, since Console's sidebar-plus-content layout
requires a second flex sibling next to `<header>` to size against, and
before this, the footer and the content block were separate top-level
siblings of `<header>` with nothing grouping them into one column. A
plain block element with no styling of its own under Default, so this
is a genuine no-op there: every existing page renders pixel-identical
before and after.

The section-wrapping script's stopping
condition is "the next `<h3>`, or a `<footer>` element" - not just the
next heading alone, since on any page whose last section has nothing
after it but the "queue3d vX.Y.Z" footer, stopping at headings alone
would sweep that footer inside the section's own bordered box too.

**A real trap worth remembering: Jinja parses `{%...%}` sequences
anywhere in a template file, including inside a CSS comment describing
markup being styled, with zero awareness that it's inside
`/* a comment */` rather than a real template tag.** A CSS comment
using the literal text `{% block nav %}`/`{% block content %}` to
describe the markup it styles becomes a phantom, unclosed `{% block %}`
tag, crashing every single page on the site with
`TemplateSyntaxError: Unexpected end of template` - describe that
markup in plain English inside a CSS comment instead.

**Colors** - light: a cool off-white page/sidebar (`#eef0f4`)  against a
plain white content area, a deep navy (`#2b3a67`) section-title bar with
light text. Dark: a near-black page (`#14171c`) with a slightly lighter
sidebar/content split, and a brighter indigo (`#3b5bdb`) title bar - a
color that reads as "accent" against a dark background needs
meaningfully more saturation/lightness than the one that works against
white, not the same hex value carried over unchanged the way `--error`
happens to be.

Only actual `<h3>`-marked
sections get the border treatment - an unboxed table with no heading of
its own (the admin Admins page's user list) or an unheaded form (the
user dashboard's upload form) stays unboxed regardless of what's
nearby. The wrapping logic groups correctly even when a heading sits
nested inside its own wrapper div rather than as a direct child of
`<main>` (`_jobs_table.html`'s own `<h3>Your submissions</h3>`).

**Two real follow-up reports, fixed right after:** "The admin settings
isn't split into separate boxes with their own color title. Only 'My
preferences' and 'Change your password' are... The light mode for the
console theme seems to be only black + gray. Use a color for the
section titles like on the dark mode." First - `admin_settings.html`,
`user_settings.html`, and `admin_colors.html` each had one *unheaded*
section (the site-wide settings form, the theme/mode form, the colors
list) sitting above a properly-headed one - the section-wrapping script
had nothing to box for those, since there was no `<h3>` to find at all.
Fixed by giving each its own heading ("Site settings," "My
preferences," "Current colors") rather than anything in the theme
itself. Second - light mode's `--section-title-bg` was `#2b3a67`, a navy
dark enough to read as barely-there black/gray against a light page;
replaced with the same `#3b5bdb` indigo the dark palette already uses -
a color this saturated needs the same value in both modes to actually
look like a color against either background.

### The "Savanna" theme - a real background photo, desert-sunrise colors

**Why this exists:** the same Console layout (sidebar,
full width, bordered sections), copied to a second theme with a desert
sunrise feel evoking the opening scenes of the original
Lion King movie, using a real background image.

**The structural CSS is shared with Console, not duplicated** - every
layout rule that used to read `[data-theme="console"] header { ... }`
now reads `[data-theme="console"] header, [data-theme="savanna"] header
{ ... }` (and likewise for `body`/`main`/the section-box rules), so the
sidebar/full-width/bordered-section mechanics live in exactly one place
regardless of how many themes end up wanting them. The section-wrapping
script was generalized the same way: `.console-section` renamed to the
theme-neutral `.theme-section`, and the inline script's gate changed
from a single string comparison to a `SECTION_THEMES` array checked with
`.includes()` - adding a third theme like this one later means adding
its id to that array, not copying the script.

**A real, freely-licensed photo, not a stock asset pulled without
checking - every image used must be free and open to use.** Sourced from
Wikimedia Commons, whose API exposes real, verifiable license metadata
per file rather than trusting a filename or a search result blindly -
queried directly (`action=query&prop=imageinfo&iiprop=url|extmetadata`)
before downloading anything. "The Savannah's Last Ember" by Commons user
Temptious: `LicenseShortName: CC0`, `AttributionRequired: false` - a
public domain dedication, the strongest and least restrictive license
Commons offers, uploaded as part of a real, legitimate photography
project (Wiki Loves Folklore 2026, Botswana) - not attribution-required,
credited in `themes.py` anyway for traceability. Its own description -
"the silhouettes of acacia trees stand like sentinels against a sky
filled with soft, violet-tinged clouds" - is close to a word-for-word
match for the requested look, and the photo itself bears that out, not
just its metadata: acacia-tree silhouettes against a vivid
amber/orange/gold sky, the closest a real, freely-licensed photograph
gets to the opening-scene visual without literally being one.

**Processed before shipping, not used at its original size** - `Pillow`,
cropped from 4000x3000 to 3520x3000 (a soccer goalpost visible at the
original's right edge, cropped
out), then downscaled to 1600x1363 and re-encoded at quality 82,
348581 -> ~308KB. A `background-size: cover` sidebar image never needed
the original's full resolution or file size, and this is loaded on every
single page for anyone using this theme - worth shrinking deliberately
for a Pi serving many users over a school LAN, not just left at whatever
size the source happened to be.

**The photo lives behind the sidebar specifically, not the whole page**
- a deliberate choice. This is a
utility app (dense tables, forms, filter bars) where a photographic
background behind actual body text would fight with readability across
most of the app; the sidebar - short nav links, no dense text - is the
one place a strong photographic moment doesn't cost anything to read.
`linear-gradient(rgba(20,10,5,0.35), rgba(20,10,5,0.35))` (light mode) /
`rgba(10,5,5,0.65)` (dark mode) stacked on top of the image in the same
`background-image` property - not a real gradient, both color stops
identical, just a flat tint layered over the photo so light nav text
stays readable against its own brightest band (the sunset itself) in
either mode. Nav text and hover state are pinned to a fixed light color
regardless of mode here, unlike Console (where the flat sidebar color
already contrasts correctly against `--text` in both modes) - a photo's
own brightness varies across it, so one reliably-light color plus the
scrim above is what actually stays legible everywhere on it, not
something that should flip with the mode toggle the way flat-color
themes do.

**Colors away from the sidebar** - warm cream (`#fbf3e7`) content
background and warm-brown text in light mode, a warm near-black
(`#1c140f`, not blue-black like Console's dark mode) in dark mode, and a
burnt-amber (`#c9622a`) section-title accent - the same value in both
modes, for the identical reason Console's own light-mode color fix
above needed it: a saturated accent color needs to stay saturated in
both palettes to read as an actual color, not a duller "light-mode-safe"
variant of itself.

The shared-selector refactor leaves Console itself pixel-identical to
before.

### The "Fil" theme - an original mascot, not a licensed character

**Why this exists:** a third theme with the same
Console/Savanna layout, using an original mascot rather than
Mickey Mouse (the character peeking from behind a corner, hanging
from the ceiling, etc. - the pose ideas Fil now uses): only the
specific 1928 *Steamboat Willie*/*Plane Crazy* character design
actually entered the US public domain (the 95-year copyright term
expiring Jan 1, 2024) - not "Mickey Mouse" broadly, and not the modern
design a viewer would actually picture. More importantly, **trademark
rights don't expire with copyright** - Disney still actively holds and
enforces Mickey Mouse as a trademark regardless of the 1928 design's
copyright status, and using even that specific design as a recurring UI
mascot (not a one-off parody/commentary use) risks a false-endorsement
claim that copyright expiration does nothing to prevent. An original
mascot was built instead.

**"Fil" is a stick figure made of bent filament wire** - hand-authored
inline SVG (`app/static/theme-fil-peek.svg`, `theme-fil-hang.svg`), not
a photo or an AI-generated image, so there's no license or attribution
question at all, unlike Savanna's sourced photo above. Went through
three real redesigns before landing here: a first version was just a
plain teal circle (color-of-
filament, no spool shape at all); a second gave that circle an actual
spool silhouette (flange rim, wound-filament bands, a center hole); the
final version dropped the circular body for
a stick figure made of filament, evoking Forky from
Toy Story - Pixar's own googly-eyed, pipe-cleaner-limbed spork
character. Teal (`#12b5a6`, also reused as this theme's
`--section-title-bg` so the section titles read as "his" color in both
modes) throughout: a small ball-of-wound-filament head, googly eyes (a
white circle plus a dark pupil per eye, the Forky signature), a
scribbled zigzag marker mouth rather than a smooth cartoon smile, and
bendy limbs drawn as thick rounded strokes (not filled shapes) so they
read as wire, not a solid body.

`fil-hang` grips the top edge directly with a closed fist on a raised
arm, with no separate strand drawn above it and no other element
reaching toward the top edge - the same pose as a kid hanging from
playground monkey bars. `theme-fil-hang.svg`'s own top comment documents
this as a "don't reintroduce this" note, since a strand or any other
element reaching to the top edge from his head or body reads as a
noose - exactly the kind of thing a future edit could bring back
without realizing why it matters.

Two poses: `fil-peek` leans out
from behind the sidebar's own right edge facing the viewer head-on
(rather than in profile with only one eye visible, an earlier pass's
version); `fil-hang` hangs from the top of the browser window by one
fist gripping the top edge directly, the other arm swinging a
miniature spool below him like a yoyo (a faint dashed arc sells the
swing) - the spool now living there rather than doubling as his own
body. The existing slow
(`6s`), small (`±4deg`) CSS `@keyframes` swing on `fil-hang` carried
over unchanged through every redesign - gentle enough to stay a mascot,
not a distraction sitting next to actual queue/job data.

**Each pose has a plain `title=""` hover tooltip:**
"Peek-a-boo" on `fil-peek`, "Hi, I'm Fil" on `fil-hang`. A native
browser tooltip rather than a custom one, since that needs nothing
beyond the attribute itself - no JS, no extra CSS, nothing to vendor.
The one real requirement it has: both images had `pointer-events: none`
from the start (deliberately, so a decorative mascot could never
intercept a click meant for whatever's underneath it), and a hover
tooltip needs the element to actually receive the hover for the browser
to show one at all - so both are overridden back to `pointer-events:
auto` specifically, a small, scoped, documented trade-off rather than
lifting the restriction everywhere. The override reaches both elements
(`getComputedStyle(...).pointerEvents` reads back `"auto"`, not the
base rule's `"none"`), and the browser's own hit-test resolves to the
mascot at its own center (`document.elementFromPoint` at the image's
own coordinates) rather than passing through to something else.

**The structural CSS is shared with Console and Savanna, not
duplicated again** - every shared layout rule picked up a third
`[data-theme="fil"]` selector alongside the existing two (`body`,
`header`, `main`, the `.theme-section` rules, etc.), and `fil` was added
to the `SECTION_THEMES` JS array the same way Savanna was. Both mascot
`<img>` tags are always present in `base.html`'s markup on every theme -
hidden by plain CSS (`display: none`) except under `[data-theme="fil"]`
- rather than added/removed by JS, so there's nothing for
`applyThemeSections()` or any other script to manage for them.

Both poses render at the intended size and position, the swing
animation doesn't affect layout, and the
shared Console/Savanna structural rules apply identically under
this third theme id.

### The "BMMS" theme - one specific school's own colors and logo

**Why this exists:** the same shared sidebar/full-width/
bordered-section layout once more, this time built for the one specific
school this app is actually deployed to, not a generic option meant for
anyone: Black Mountain Middle School's own maroon-and-gold colors and
their own Raiders logo (`app/static/bmms-logo.png`), rather than an
original design like Console/Savanna/Fil. Came up naturally out of the
Mickey Mouse conversation two themes back - once the question turned to
"is a school's own mascot protected the same way," the answer (no -
colors aren't meaningfully protectable, and a school using its own
official branding on its own internal tool needs nobody's permission
but its own) made this theme a straightforward yes where Mickey was a
straightforward no. The logo itself: the school's real, public logo
(findable with a plain web search, the same way the user found it),
not anything sensitive - flood-filled from its original flat white
background to transparent (`-fuzz 8% -fill none -draw "color X,Y
floodfill"` from all four corners, ImageMagick) so it sits cleanly on
the maroon sidebar or either login page's background, rather than
carrying an ugly white box around it. The flood-fill only clears
regions actually connected to a corner, unlike a blanket "make all
white transparent," which would have also hollowed out the badge's own
white interior field (a legitimate part of the logo's design, not
background) along with anything white inside the lettering.

**Colors are the school's own, not invented for this app** - maroon
(`#4a0d15` sidebar, `#7a1420` section-title accent) and gold
(`#f0c975` section-title text, `#f0dfb0` nav text). The sidebar stays a
fixed maroon in both light and dark mode rather than flipping shades
the way Console's own sidebar does - the same reasoning as Savanna's
fixed-dark photo sidebar: a specific brand color is a fixed identity,
not something that should read as "washed out" in light mode. That
fixed-dark sidebar needs the same fixed-light nav-text override Savanna
already established (`--text` alone isn't reliably readable against a
sidebar that doesn't itself change with mode).

**The logo also appears somewhere neither Console, Savanna, nor Fil
ever needed to reach: the logged-out pages.** `current_theme()`
(templates_env.py) always resolves to `themes.LOGGED_OUT_THEME` for a
logged-out request - there's no signed-in account yet to have a saved
theme choice - so `[data-theme="bmms"]`'s own CSS can never apply to
`admin_login.html`/`user_login.html`/`user_signup.html` no matter what
theme exists (see "'Default' renamed to 'Basic'; BMMS becomes the
actual default," above, for the real bug this distinction fixed once
BMMS also became this app's actual `DEFAULT_THEME`). The user's own
words correctly anticipated this, for the two login pages at least:
"I'm guessing the login pages are not part of the theme. I still want
this on the login pages." (The signup page was missed in that first
pass, and added once the user separately noticed: "The signup page
form is not centered with the logo.") So the logo is shown there
unconditionally instead, added directly to all three templates rather
than through the theme mechanism, via a plain (non-theme-gated)
`.login-logo` CSS rule and a `.login-page` wrapper div - it shows up on
all three regardless of what theme is later selected by whoever signs
up or logs in, the same for every visitor before any of them have an
account at all.

**Sized and laid out in two follow-up passes, not guessed at upfront:**
the sidebar logo (`.bmms-logo`) first shipped at a fixed 84px and read
as small and hard to read - changed to `width: 85%` (a percentage of
the sidebar's own width, not another fixed guess, landing in the
80-90% range that actually reads clearly). The login-page logo first
shipped small and left-aligned like the rest of that page's plain
default layout - changed to a large, centered logo above a centered
login form, then sized specifically 50% wider than the form itself,
like a letterhead. Since
the login form's own `max-width` (the generic `form` rule, used
everywhere else in the app too) is 320px, the logo's width is a literal
480px (320 * 1.5) rather than an eyeballed "large" value -
`.login-page` centers the logo/heading/muted text via `text-align`,
while the form itself (a block with its own fixed max-width, so
`text-align` alone can't center it) gets `margin: 0 auto` to center as
a block, with `text-align: left` reset inside it so the labels/inputs
themselves don't also center.

The logo appears with no theme applied at all on all three logged-out
pages, at its current size/position.

### The "Halloween" theme - seasonal, haunted-mansion, and always on at 127.0.0.1

**Why this exists:** the same shared sidebar/full-width/bordered-section
layout once more, this time seasonal rather than a permanent option -
a friendly haunted-mansion night scene (moon, bats, a picket fence,
tombstones, glowing jack-o'-lanterns) behind the sidebar, and a spider
hanging from the top of the window on its own strand of web, in the
same spot Fil hangs from under that theme. Friendly, not frightening:
no weapons, no blood, nothing sharper than a jack-o'-lantern's carved
smile - every character has a plain round smiling face, matching the
same school-appropriate bar the signup page's own acceptable-use rule
sets for anything a user submits.

**Seasonal by date, not a permanent theme-picker entry - `themes.
SEASONAL_THEMES` maps a theme id to a `((start_month, start_day),
(end_month, end_day))` window (September 15 - November 15 for
Halloween, both ends inclusive), and `theme_choices()`/
`is_theme_selectable()` filter the settings pages' dropdown down to
what's actually pickable right now, rather than leaving an
out-of-season theme sitting there as permanent clutter.** Picking a
seasonal theme while it's in season doesn't just add a dropdown entry
that quietly disappears later, either - once its window closes (and
this isn't a 127.0.0.1/localhost request), the account actually reverts
to `DEFAULT_THEME`, the same "`None` means no preference, follow
`DEFAULT_THEME`" meaning every other cleared `theme` column already has
(see `db._migrate_to_7_1_0`'s own use of exactly that). `themes.
effective_theme()` is the one rule both sides share: `current_theme()`
(templates_env.py) uses it to decide what to render *and* persists the
reset back to the account's own stored value (in `_signed_in_account()`,
the one place both `current_theme()`/`current_mode()` already fetch the
account from), while the settings pages' own `selected_theme` uses the
exact same function purely for display - without that second use, a
settings page loaded on the very request that triggers the reset would
still show the old, now-cleared theme as "selected" for one extra page
load, since `current_theme()`'s own reset happens during Jinja
rendering, strictly after the settings route has already built its
response context. An account's own current choice is still always
included as a dropdown *option* even if it's since expired
(`theme_choices()`'s own `current` exemption) - by the time that
matters, `selected_theme` is already `DEFAULT_THEME` per the paragraph
above, so this exemption only ever protects a still-genuinely-active
choice, not a stale one.

**Always selectable regardless of date when hitting the app directly at
127.0.0.1/localhost - deliberately checked via `request.url.hostname`
(built from the `Host` header), never `request.client.host` (the actual
TCP peer).** The real deployment (see "Deployment: zero internet
access" above) always puts nginx in front, proxying to `uvicorn` over
127.0.0.1 - from `uvicorn`'s own perspective, `request.client.host` is
*always* 127.0.0.1 there too, for every real visitor on the deployment
LAN, since that's nginx's own loopback connection making the request,
not theirs. Verified directly against a running server: a request
hitting `uvicorn` straight (a raw dev session) reports
`url.hostname == "127.0.0.1"`; the exact same request with a
`Host: q3d.home.mygarfield.us` header - what nginx's own
`proxy_set_header Host $host` actually forwards, carrying the real
visitor's requested host, not nginx's own - reports that real hostname
instead, while `client.host` stayed "127.0.0.1" in both cases. Using
`client.host` here would have made every seasonal theme permanently
available in production, defeating the entire feature.

**The sidebar scene is a portrait SVG, not a landscape one like
Savanna's photo.** `background-size: cover; background-position:
center top` crops a narrow, tall sidebar (220px wide, full viewport
height) out of whatever image sits behind it - against a wide landscape
source, `cover` scales the image up so much to match the sidebar's own
height that only its leftmost ~20% of width ever survives the crop,
however a scene is arranged across it; checked against a real rendered
sidebar and confirmed only the moon ever showed up, regardless of what
else the scene contained. A portrait canvas shaped like the sidebar
itself (`theme-halloween-manor.svg`, roughly 3:10) doesn't have that
problem - `cover` crops off extra top/bottom margin instead of the
actual scene, which is why the moon, the manor, and the pumpkin row
stack vertically down the middle of the image rather than spreading
across a wide horizon.

**Two separate legibility passes, both found by looking at an actual
rendered sidebar, not by reading the CSS alone.** The moon originally
sat at the sidebar's vertical center, directly behind the nav column
(the "queue3d" title, Dashboard/Submit a model/Settings, Log out) that
renders on top of this same background image - a bright, near-white
moon behind near-white nav text (the same fixed light color Savanna/
BMMS's own sidebars already need) left almost no contrast at all.
Fixed by shrinking the moon and moving it into the very top corner,
clear of the nav column entirely, rather than just darkening the whole
scene to compensate - a heavier scrim would have dimmed the moon itself
into a washed-out smudge along with everything else. Separately, the
manor's own walls and roofs first used near-black fills matching the
sky's own darkest tones, which read as barely visible against a
near-black sky - fixed the way a real moonlit silhouette actually
works: a soft cool radial halo sits behind the whole building, every
wall/roof shape gets a fill lighter than the sky immediately behind it,
and a thin lavender outline stroke on top, the same "outlined shape,
not a flat silhouette" style `theme-fil-hang.svg` and this theme's own
spider already draw their characters in.

**The hanging spider needed its own, different fix for the same root
problem - it floats over the main content area, not the sidebar's fixed
night-sky image, and that area's own background flips between
near-white and near-black across light/dark mode.** A single dark
purple fill/stroke (readable against Fil's fixed light sidebar, the
model that inspired it) nearly disappeared against dark mode's
near-black content background - checked against a real dark-mode render
and found to read as "just a round object with eyes." Fixed with a
brighter violet fill (readable against both extremes on its own) and a
"sticker" double-stroke on every leg: a thicker light backing line
under a thinner dark one, so at least one half of that pair always has
real contrast against whatever's actually behind it.

**The tower's round window originally sat exactly where the main roof's
own diagonal eave crosses the tower wall, and the second main-body
window's edge reached 7px into the tower's own footprint - both real
seam-crossing overlaps, caught by zooming into a real render, not
visible from the coordinates alone.** Both windows moved to comfortable
clearance from every roofline and wall corner they were meant to sit
inside instead.

### The "Thanksgiving" theme - a second seasonal theme, and the general mechanism proven out twice

**Why this exists:** the same shared sidebar/full-width/bordered-section
layout again, seasonal like Halloween (October 15 - November 30) - a
cozy harvest-dusk scene (a low harvest sun, a barn, corn shocks,
pumpkins and gourds, a rail fence, drifting leaves) behind the sidebar,
and a turkey standing at the bottom of the window. Deliberately just an
autumn-harvest theme, not depicting Pilgrims, the First Thanksgiving, or
any Native American imagery - the same nothing-that-could-offend bar
Halloween's own "friendly, not frightening" design already follows,
applied to a different holiday's own actual sensitivity.

**The turkey stands, it doesn't hang.** Fil and the Halloween spider
both attach to the *top* of the window - a fist gripping the edge, a
strand of web - completely ordinary for a filament creature or a
spider, neither of which has a standing pose to fall back on anyway. A
turkey does, and a first version giving it the same top-edge treatment
anyway (feet gripping the edge in Fil's own spot) read as flatly
"hanging" once checked against a real render - odd for a bird, and
besides that, dangling by anything reads too close to actual
Thanksgiving-dinner imagery to belong in a school app in the first
place. Standing at the *bottom* of the window instead needs no
edge-gripping concept at all: feet planted on the ground, body/head/tail
above them, the ordinary way a bird actually looks - a plain
front-facing cartoon turkey otherwise, a fan of tail feathers behind a
round body and head.

**`themes.SEASONAL_THEMES` needing exactly one more entry to add a
second seasonal theme confirms the mechanism built for Halloween is
actually general, not something that happened to work once.** Every
other piece - `theme_choices()`/`is_theme_selectable()`'s dropdown
filtering, `effective_theme()`'s render-time fallback and its
`_signed_in_account()`-persisted reset, the 127.0.0.1 exception - needed
no changes at all to also cover Thanksgiving; only `THEMES` and
`SEASONAL_THEMES` themselves gained a new key each, plus this theme's
own CSS/artwork. Verified end-to-end against a real account and a real
request carrying a real deployment hostname, not just by inspection: a
`theme` column set to `"thanksgiving"`, rendered while genuinely out of
season through a non-127.0.0.1 request, reverts to `DEFAULT_THEME` and
stays that way on every later request - the same reset Halloween's own
section above describes, exercised a second time on a different theme
with no seasonal-mechanism code changes of its own.

**The sidebar scene applies every lesson Halloween's own manor scene
needed a second pass to learn, from the start instead of after the
fact:** a portrait canvas (not landscape, for the same `cover`-crops-a-
narrow-sidebar reason), the sun tucked into the top corner clear of the
nav column beneath it, the barn given a lighter fill/outline/halo
against the sky rather than a near-black silhouette, and every window
kept clear of every roofline and wall corner. Several things still
needed a real second pass even so, all caught by looking at an actual
rendered page rather than the coordinates alone:

- The tail feathers on the mascot itself first used hand-drawn wedge
  paths that read as thin antennae rather than a fan - rebuilt as plain
  rotated ellipses radiating from a shared anchor point instead, simpler
  to get reading clearly as a fanned turkey tail than hand-tuned petal
  curves turned out to be.
- The center pumpkin on the ground first had a soft warm glow behind it,
  copied from the windows/hayloft door above without carrying over their
  actual justification (real lit interior light at dusk) - a plain
  uncarved gourd has no light source to explain one. Removed - the other
  two pumpkins never had it either.
- The pumpkins/gourds and hay bales, together, went a full round further
  than that: plain ovals (the pumpkins) sitting right next to plain
  circles (the bales), both similarly sized and similarly colored, with
  nothing but one faint crease line distinguishing a "pumpkin" from
  anything else round - described back as "all just look like
  spotlights, I can't tell if those are pumpkins." Fixed with real,
  specific shape language for each rather than a subtler color/line
  tweak: pumpkins are now wider than tall (an actual pumpkin's own
  proportions) with three visible vertical ridges and a real curved
  stem; hay bales are flattened ellipses with horizontal straw
  striations and a dashed binding band, in a visibly different gold-tan
  from the pumpkins' orange. The two clusters also moved apart
  vertically - a real gap between them, not stacked immediately on top
  of each other - so they read as two distinct groups rather than one
  undifferentiated row of circles.

### The "Winter" theme - a third seasonal theme, and its first year-wrapping window

**Why this exists:** the same shared sidebar/full-width/bordered-section
layout again, seasonal like Halloween and Thanksgiving (December 1 -
January 15) - a cozy snowy-dusk scene (a pale winter moon, snow-capped
evergreens, a log cabin with glowing windows and a smoking chimney,
drifting snowflakes, a frozen pond with a few kids ice skating) behind
the sidebar, and a snowman standing at the bottom of the window in the
same slot the Thanksgiving turkey stands in
- a snowman just stands, the same reasoning that moved the turkey there
in the first place, applied here from the start rather than found as a
bug afterward. Deliberately a generic winter/snow theme, not Christmas,
Hanukkah, or any other specific holiday - the same "school-appropriate
for everyone" bar Halloween's ghosts-not-religion and Thanksgiving's
harvest-not-Pilgrims choices already follow, applied to winter's own
obvious alternative (a decorated tree, a menorah) that this deliberately
stays clear of.

**A real bug this theme's own date window exposed, not a hypothetical
one avoided by luck: `_in_season()` didn't handle a window crossing the
calendar year boundary at all.** Halloween and Thanksgiving's own
windows both sit entirely within one calendar year, so the original
implementation - build both `start` and `end` as real `date()` objects
in *today's* year, then check `start <= today <= end` - never had reason
to fail. Winter's own window (December 1 - January 15) does exactly
that: on any date in December, `end` (January 15, built in the same
year as `today`) lands *earlier* than `start` (December 1), so
`today <= end` is false for literally every December date, and the
window would never match at all. Fixed by comparing plain `(month,
day)` tuples instead of real dates - `start_md <= today_md <= end_md`
for a normal window, `today_md >= start_md or today_md <= end_md` for a
wrapping one (today is in season if it's on or after the start
*or* on or before the end, not both at once) - which also sidesteps a
second, smaller problem for free: building a literal `date(year, 2, 29)`
for some future window's boundary would raise outright in a year that
isn't a leap year, something bare tuple comparison never has to worry
about. Verified with the exact boundary dates a manual test would be
most likely to get wrong (November 30, December 1, December 31, January
1, January 15, January 16) plus a regression check that Halloween's own
non-wrapping window still resolves correctly, then re-verified
end-to-end against a real account and a request carrying a real
deployment hostname while genuinely out of season, the same way both
earlier seasonal themes were.

**The cabin scene applies every lesson both earlier seasonal scenes
needed their own passes to learn, from the start:** a portrait canvas,
the moon tucked into a top corner clear of the nav column, the cabin
given a halo behind it plus a lighter, warmer fill against the cool sky
rather than a silhouette that blends into it, and every window kept
clear of every roofline and wall corner.

**One thing still needed its own second pass regardless: the original
ground-level decoration was a pair of snow-dusted bushes, given the
exact "real, specific shape language, not a plain blob" treatment
Thanksgiving's own hay-bale/pumpkin fix already established - and it
still wasn't enough.** Asked about directly rather than misread
silently ("What's below the house?"), same as Thanksgiving's own
"spotlights" question. A bumpy green silhouette with a white cap is a
real, deliberate shape, but it's still fundamentally *a green blob*, and
the lesson that fix actually taught wasn't "add texture to a blob," it
was "give ambiguous ground clutter something to specifically be."
Replaced entirely instead of redrawn: a frozen pond with a few kids ice
skating - a real, distinctly-colored shape (not another patch of the
same snow it sits on) with small figures whose pose (arms out, one leg
forward, a skate trail curving behind them) has no plausible second
reading at all, unlike a bumpy mound that could still be read as
several different things at a glance. Every kid is built identically
simple (a round head, a puffy coat, thin legs, a small hat) with only
the coat/hat color varying between them - the same level of abstraction
as Fil (a stick figure) or the turkey/snowman mascots, not an attempt at
a realistic or specific-looking person.

### The "Veterans Day" theme - a real photo instead of original artwork, and why that's fine here

**Why this exists:** the same shared sidebar/full-width/bordered-section
layout again, seasonal like Halloween/Thanksgiving/Winter but with a
deliberately much narrower window (November 8-14, a flat seven days
centered on the holiday's own fixed November 11th date) - "available
during the week of the holiday," not weeks on either side of it the way
the other three seasonal themes are.

**Unlike every other seasonal theme here, the background behind the
sidebar (`theme-veterans-poster.jpg`) isn't original artwork - it's the
real official VA.gov Veterans Day poster**, used directly: a bugler
silhouette against a dusk sky, the U.S. flag, every branch of the Armed
Forces named down the side, both government seals. A federal government
work like this is public domain under 17 U.S.C. § 105 - created by a
federal employee as part of their official duties - which is exactly why
using it directly, unlike a trademarked or copyrighted character, is
fine; it's the inverse of the Fil-instead-of-a-licensed-character
reasoning every other mascot/icon in this app otherwise follows, not an
exception to it. The only edit made to the poster itself: its date text
("November 11, 2023") painted over with the surrounding near-black
background color, located by sampling actual pixel values rather than
guessing at coordinates, so the poster reads as undated and the paint-
over leaves no visible seam.

**`background-size: contain`, not `cover` like every other photo/art
sidebar background in this app** - the whole poster stays visible rather
than getting cropped to fill a sidebar much narrower than the poster's
own aspect ratio. That leaves empty space on one axis in a typical tall
sidebar, which `background-repeat: no-repeat` has to guard against
explicitly (a background image tiles into unused space by default under
`contain`; `cover` never faces this because it never leaves any). The
poster also needs a notably stronger scrim than this app's other photo/
art sidebar backgrounds, which are already dark almost everywhere - this
one has a genuinely bright sky band across its own top third, right
where the page title and first nav links land.

**The shared "Log out" button (every sidebar theme has one) needed its
own override here, found by testing, not assumed:** every other sidebar
theme's Log out button uses the shared `var(--section-title-bg)` red
fill its own section titles use, which for this poster is close to the
red in its own flag stripes - and because `contain` sizing means the
poster can still reach a short nav list's last item rather than sit
entirely above it, a solid-red button with no border was able to land on
top of those stripes and blend into them. Fixed with this theme's own
override: a navy fill plus a gold border, matching the poster's own gold
accents, which reads clearly against the red stripes, the poster's sky,
and the plain navy backdrop alike - not just one of them.

### The "Valentine's Day" theme - a fifth seasonal theme, and the widest window yet

**Why this exists:** the same shared sidebar/full-width/bordered-section
layout again, seasonal like Halloween/Thanksgiving/Winter/Veterans Day,
but with a wider window than any of them - a full week either side of
February 14th (February 7-21, a flat fourteen days centered on the
holiday's own fixed date), since the holiday itself falls on a weekend
and the window needs to cover the school days around it, not just the
days immediately adjacent the way a weekday holiday's own narrower
window can. Veterans Day's own narrow seven-day window works because
covering the holiday's own week was enough there; here the wider
symmetric span is what actually reaches the surrounding school days.

**The background scene (`theme-valentines-hearts.svg`) and mascot
(`theme-valentines-bear.svg`) follow the same conventions every other
original-artwork seasonal theme here already settled on, applied from
the start rather than needing a second pass to find them:** a scatter of
drifting hearts occupies the same top-of-the-sidebar slot Winter's
snowflakes and Halloween's bats use; a heart-blossom tree (branches in
the same bare-branch-line style Halloween/Thanksgiving's own flanking
trees use, with clusters of heart "blossoms" at each tip instead of
leaves) gets the same warm halo behind it Winter's cabin uses to read
clearly against a saturated background; a low picket fence with a heart
cutout in each picket occupies the same low-border slot Halloween's
fence/Winter's rail fence use; and a teddy bear hugging a heart stands at
the bottom of the window, the same slot/reasoning as the Thanksgiving
turkey and Winter snowman - a bear has an obvious standing pose, so there
was never an edge-gripping/hanging concept to consider for it the way
there was for Fil or the Halloween spider.

**The mailbox is the one new focal element, not reused from an earlier
theme** - a classroom valentine-exchange mailbox, overflowing with
envelopes (each with its own tiny heart seal), standing in the
foreground in the same bottom-of-the-scene role Winter's frozen pond and
skaters play. Given real, specific shape (a rounded body, a post, a base
plate, a door cap, a flag on a rod) rather than a plain red blob, the
same lesson Thanksgiving's own hay-bale/pumpkin fix already established
for this app's artwork in general: a plain bumpy shape at this scale
reads as "what even is that," not as the thing it's supposed to be.

**The garland of heart bunting (`theme-valentines-garland.svg`) is its
own small standalone banner over the content panel's top-right corner
(`[data-theme="valentines"] main`'s own `background-image`), not part of
the sidebar scene at all** - the one spot with no nav text in front of
it to conflict with. These hearts are solid and saturated rather than
soft and translucent like Winter's snowflakes/Halloween's bats, which
read fine behind text precisely because they aren't. The sidebar's own
scrim is also higher in both modes than Halloween/Thanksgiving/Winter's
own (`0.35`/`0.6` alpha rather than their `0.15`/`0.5`), since this
scene's sky reads pale pink almost everywhere, not just a bright top
band the way Thanksgiving's own dusk scene does.

**Deliberately just hearts and a card-exchange mailbox, nothing romantic
beyond that** - the same "school-appropriate for everyone" bar every
other seasonal theme here follows, applied to Valentine's Day's own
obvious alternative (anything more explicitly romantic) the way Winter
stays clear of Christmas/Hanukkah-specific imagery and Thanksgiving stays
clear of Pilgrims/First-Thanksgiving imagery.

### Marking a print done or failed

- **One click counts.** `jobs.mark_finished` takes several seconds (a
  printer read and a photo). A real failed print got marked failed three
  times by repeated clicks, each logging its own `failed` and taking its
  own photo. It now claims the job with a single conditional update
  (`printing` -> `done`/`failed`) before the slow part, and any other
  click gets "This job was already marked failed." The buttons also
  lock and say "Saving..." as soon as they're clicked.
- **Marking a job doesn't stop the printer; "Cancel print" does.** A
  printing row has a **Cancel print** button (with a reason, and a
  confirmation) that stops the print on the printer and then records the
  job as failed exactly like "Mark failed" - photo, actual duration, and
  "cancelled from the app - <reason>" shown to the submitter
  (`jobs.cancel_printing_job`). If the printer can't be told to stop,
  nothing is recorded and the admin is told to cancel it on the printer.
  If a job marked done or failed is still printing, the admin dashboard
  says so instead of reporting a print started outside the app, logs a
  `still_printing` event on that job, and offers **Stop it on the
  printer** (`jobs.cancel_still_running_print`, logged as
  `print_cancelled`).

  The command is the `cancel` RPC with empty params, taken from the
  open-source client this protocol was reverse-engineered from
  (`tjhorner/node-makerbot-rpc`'s `cancel()`), and tested against
  `simulator/`, which now implements it. It has never run against the
  real printer, which was already on site. Nothing depends on the
  printer's reply to it.
- **Sending a job back.** The reject and "Mark failed" reason boxes
  suggest fixes ("Turn on supports and resubmit.", "Scale it down and
  resubmit.", and so on), and any text can still be typed. The submitter
  sees the reason on their dashboard next to a **Fix and resubmit**
  button, which is the existing restore: a copy of the model as a new
  draft, opened in the editor. The copy remembers its source
  (`Job.restored_from_job_id`, schema 9.3.0, filled in from the log for
  drafts restored earlier), and its edit page repeats the reason under
  "What to change".

  An admin can also do it for them: **Send back** on the Finished jobs
  page (`jobs.send_job_back()`, logged as `sent_back`) makes the same
  copy. The admin's optional note is stored as the draft's own
  `admin_note` and shown on the user's dashboard and edit page. It's
  refused while the user already has a copy that's a draft or in the
  queue, so a double-click can't make two.

  The same page has **Reprint** for `done` jobs, the user's own reprint
  (`jobs.reprint_job()`) with the admin recorded in the log. The new job
  belongs to the original submitter and still needs approval.

### Login rate-limiting

**Why this exists:** PINs are short by design (low
signup friction), which also makes them easier to guess, and nothing
previously slowed down repeated attempts at all, for either account
type. An admin's password is a higher-stakes target than any one
user's PIN, so this applies to both, not just the short-PIN case that
motivated it.

**Deliberately simple: a fixed threshold and a fixed lockout duration**
(`auth.LOGIN_LOCKOUT_THRESHOLD = 5`, `LOGIN_LOCKOUT_DURATION = 15
minutes`), not escalating durations or per-IP tracking. **Per-account,
not per-IP or global** - the actual threat here is one person guessing
a specific other person's credentials, not general anti-abuse; an IP
on a shared LAN says nothing useful about who's actually attempting a
login, and a global limit would let one person's failed attempts lock
everyone else out.

**`User.failed_login_attempts`/`locked_until` and the identical pair on
`Admin`** (schema `3.3.0`) - both account types work identically via
plain duck typing in `auth.py`'s `check_lockout()`/
`record_failed_login()`/`record_successful_login()`, rather than a
shared base class, matching how little else in this codebase bothers
abstracting over the two account types. `check_lockout()` runs
*before* even checking the submitted password/PIN - both so a
locked-out login doesn't do needless bcrypt work and so a correct
password/PIN submitted while locked out is still rejected with the
"try again in N minutes" message, not "didn't match" - a lockout can't
be probed around by anyone who happens to already know the real
credentials. Reaching the threshold resets the attempt counter back to
0 (rather than letting it climb forever) as it sets `locked_until`;
a real successful login clears both fields outright.

**The same naive/aware `datetime` gotcha
this app already accounts for with `released_at`/`finished_at`/`event.at`:**
`check_lockout()` strips
tzinfo from both sides (`.replace(tzinfo=None)`) before comparing
`locked_until` to now. `locked_until` is always *written* as UTC,
but SQLite round-trips a written datetime back as tzinfo-naive once
re-read - while a value just set moments ago on the same in-memory
object (not yet re-fetched from the DB) is still tzinfo-aware, so this
can't just assume one or the other.

4 failed attempts (below threshold)
leaves the account usable with no lockout; the 5th sets `locked_until`
~15 minutes out and resets the counter; a correct password/PIN
submitted while locked out is still rejected with the lockout message;
manually expiring `locked_until` into the past lets a correct
password/PIN through normally and clears both fields - identical for
both account types. The `3.3.0` migration applies
cleanly against both a fresh database and an existing one,
defaulting every existing account to `failed_login_attempts=0, locked_until=None`.

### "Remember my name" on both login pages

**Per-account, not a single site-wide switch** (`User.remember_me`/
`Admin.remember_me`, schema `9.2.0`, default `True`) - one person on a
shared device may not want their own name remembered on it
even if others sharing that device do, which a single global toggle
couldn't express. The preference itself lives on the account; its
*effect* (a cookie) is still ordinary browser-local state like any
cookie, not some account-wide "remember on every device" magic - it
only ever gets set on whatever device someone actually logs in from.

**Two long-lived, httponly cookies** (`queue3d_remembered_name`/
`queue3d_remembered_admin_username` - separate, since the two login
pages/account types never share state), applied by
`auth.apply_remembered_name()` in two places: right after a successful
login (so a *new* device starts remembering correctly), and right when
the preference itself is saved on the settings page (so flipping it
takes effect immediately on the device someone's actually sitting at,
not just "next login there"). `max_age` is a full year - "remembered"
should mean something, not quietly expire after the session cookie's
own couple of weeks. No `secure` flag forced, matching the session
cookie's own (`SessionMiddleware`'s) default - this app runs over plain
HTTP in local dev and HTTPS in production alike, and forcing it here
would silently stop the cookie working in dev.

**Turning the preference off clears the cookie immediately, not just
"stops updating it going forward"** - the more privacy-respecting
behavior: an account holder who decides they don't want their name
shown on a shared device's login page would reasonably expect that to
take effect right away, not linger until the cookie's own year-long
expiry or until someone else's login happens to overwrite it.
`login_form()` (both routers) reads the cookie, when present, into the
exact same `name`/`username` template variable a failed-login
round-trip already populates - `user_login.html`/`admin_login.html`
needed no changes at all for the actual prefill.

**Never the PIN/password itself** - only ever the plain name/username
already typed into the form, the one thing genuinely safe to persist
client-side for this long.

Verified live, both account types: no prefill before a first login;
the cookie set correctly on login; the name/username prefilled on the
next visit to that login page; turning the preference off clears the
cookie immediately (confirmed via the response's own `Set-Cookie`, not
inferred); and a later login with the preference off does not re-set
it.

### Failure reasons shown to the user

**Why this exists:** per README.md's own to-do list - rejection already
shows a required note on the submitter's dashboard, but a `failed` print
showed nothing at all beyond the bare status word, and slicing errors
were believed to be admin-only. Checking the code first (rather than
guessing from the to-do item's own wording, which turned out to be
stale) found the slicing-error half already done: `job_edit.html` (a
user's own draft-editing page) has shown `Job.slice_error` in a
collapsed `<details>` disclosure since that page was built, identically
to the admin dashboard's own tooltip. The real, only gap was
`mark_finished`'s manual failure path having no reason field at all.

**`Job.failure_reason`** (schema `3.4.0`, nullable/additive) is set
whenever a job is actually marked failed - required from an admin's
manual "Mark failed" click (`reason: str = Form(...)` in
`routers/admin.py`, the same required-field pattern `reject()`'s
`admin_note` already uses), and always supplied by the automatic
poller (`check_and_finish_active_print`, e.g. `"detected automatically
- cancelled at the printer"`) - so there is never a `failed` job with
a reason silently omitted going forward, only ones that predate this
change. `jobs.mark_finished()`'s existing `detail` parameter (already
used to prefix the photo-capture log note - see "A build-plate photo on
every finished job") was renamed to `reason` and reused for both jobs:
the exact same string that already explained *why* in the activity log
is now also the one shown directly to the submitter, rather than
inventing a second, separately-worded field for the same fact. Ignored
on success - a `done` job has nothing to explain. Shown in
`_jobs_table.html` ("print failed - nozzle clogged", falling back to
"no reason given" for a `failed` job that predates this field) and in
`admin_finished_jobs.html`'s existing "Note" column, alongside
`admin_note` (a job is only ever one or the other, never both, since
`rejected` and `failed` are different terminal statuses).

**A second, worse real incident from the same migration-ordering class
this project has already hit once - see [[queue3d-version-policy]]'s
2026-09-18 addendum for the full story.** `VERSION` got bumped to
`3.4.0` before `_migrate_to_3_4_0` itself was written, and a later,
unrelated `.py` save in the same work session triggered `--reload`
in between - `init_db()` ran against the real database with the new
version number already in `VERSION` but no matching entry in
`MIGRATIONS` yet, so nothing was pending, nothing migrated, and its
final step still unconditionally recorded `schemaversion.version =
"3.4.0"` regardless. The real database was left *claiming* `3.4.0`
while still missing the `failure_reason` column outright
(`PRAGMA table_info(job)` showed no such column;
`SELECT * FROM job` raised `OperationalError: no such column:
job.failure_reason`) - and, worse than the first incident, this
couldn't self-heal on any later restart either, since a stored version
of `3.4.0` means `init_db()` never sees anything pending for it again,
even once the migration function exists. Caught while testing the new
migration against a copy of the real database, as always - the copy
was already in this broken state, meaning it had already gone live
that way. Fixed by hand: the exact same `ALTER TABLE job ADD COLUMN
failure_reason VARCHAR` the migration function itself performs, applied
directly - not a mechanism change, since `init_db()` did exactly what
it's specified to do; the bug was purely in the *order* the edits were
saved in. The background auto-finish poller never crashed outright
during the broken window (it wraps every tick in a bare
`except Exception: pass`, by design - see "Automatic completion
detection" below) but would have silently missed detecting any print
finishing during it, and any real dashboard load touching `Job` in that
window would have hit a raw 500. Revised rule going forward, recorded in
[[queue3d-version-policy]]: the migration function must be written and
saved *before* `VERSION` is bumped, not just in the same commit -
`VERSION` should always be the last edit in a schema change, with no
further `.py` edits still to come after it.

### Admin PIN reset for users

**Why this exists:** the last open item in README.md's Accounts to-do
list - today there's no recovery path at all for a forgotten PIN short
of signing up under a new name (losing submission history) or an admin
deleting and recreating the account outright.

**No self-service reset flow, by design** - there's no email in this
deployment (see "Deployment: zero internet access, by design") to send
a reset link to, and no security question would mean anything for a
name+PIN account anyway. The only real recovery path in a LAN-only,
in-person deployment is an admin doing it directly: `/admin/users`
grows a "Reset PIN" button per row (`POST
/admin/users/{id}/reset_pin`), same place disable/enable/delete already
live.

**`auth.generate_pin()`** produces a random 4-digit numeric PIN
(`secrets.choice`, not `random` - still a credential, even a
short-lived low-stakes one) rather than taking one typed into a form:
nothing for the admin to type or get wrong, and no chance of a genuinely
guessable choice. No schema change needed - this just re-hashes
`User.pin_hash`, the same field signup already sets.

**Shown back to the admin exactly once**, via the same session-flash
pattern `routers/user.py` already uses for `flash_error`
(`request.session["flash_notice"]`, popped - not just read - by
`users_page`) - a page refresh must not keep re-displaying a credential
that's already been relayed. Styled with a new `.notice` class in
`base.html`, built from the same neutral `--detail-bg`/`--border-strong`
tokens `details.tech-detail` already uses rather than inventing a new
semantic color, since this is the only other place that needs any
highlight beyond plain text or `.error`.

**Logged like any other account action, deliberately without the PIN
itself in the log:** `log_event(session, None, _admin_actor(admin),
"pin_reset", detail=user.name)` - matching `user_disabled`/
`user_enabled`/`user_deleted`'s exact shape (see "Account actions in the
activity log"). The activity log is visible to every admin indefinitely;
a plaintext credential belongs in the one-time flash message an admin
sees and relays immediately, never in a permanent, broadly-visible
record.

Verified end-to-end against an isolated instance, through the real HTTP
routes: the old PIN logs in successfully before a reset, an admin reset
generates and displays a new one, the flash is gone on a second page
load, the old PIN is then rejected ("Name and PIN didn't match" - the
generic mismatch message, not a special "your PIN was reset" one, since
from the login form's own perspective this is indistinguishable from
any other wrong PIN), the new one logs in successfully, and the activity
log shows `admin:<username>` / `pin_reset` / the user's name - never the
PIN value.

### Admins creating other admins, and a permanently-unremovable bootstrap admin

**Why this exists:** a real, direct need, not a planned feature landing
on schedule - the user hit "No module named 'sqlmodel'" trying to run
`create_admin.py` on the actual Pi (wrong Python - needed the app's own
`.venv`, then needed to run as the `queue3d` service account with
`QUEUE3D_DATA_DIR` set, since the real database lives on the external
drive, owned by that account, not wherever a personal login happens to
have write access), and doesn't want to repeat that whole process for
every admin the site will ever need: "I will need to create 2 admin
accounts when I deploy on site. I want existing admins to be able to
successfully create other admin accounts."

**`/admin/admins`** (`routers/admin.py`'s `admins_page`/`add_admin`/
`delete_admin`, `templates/admin_admins.html`) - reachable from every
admin page's nav, same as Users/Colors/etc. Any already-signed-in admin
can create another one directly from here: username + password + confirm,
the same validation `create_admin.py` itself applies (non-empty,
not already taken, both password fields matching, 8+ characters).
Deliberately still not *open* self-signup the way `/signup` is for
users - reaching this page at all already requires `require_admin`, so
this only ever grows the admin group from inside it, never from outside.
No disable/reset-password for another admin here, unlike the Users page -
not asked for, and every admin today has identical, full permissions
with no scoping between them yet - other admin accounts with more
limited permissions is a possible future direction, not decided yet
(see README.md's to-do list).

**`models.Admin.unremovable`** (schema 6.4.0) is what makes any of this
safe to add at all: the admin created via `create_admin.py` is marked
unremovable, so no other admin can delete it. `create_admin.py` now sets it on
every admin it creates; a fresh admin made through the new web UI gets
the column's real default, `False`. Nothing anywhere can ever flip it
in either direction through the UI - not an oversight, the whole point:
since `create_admin.py` is the only way to get the very first admin at
all (there's no UI yet to log into before that), at least one admin
created that way has to exist for the deployment to be usable in the
first place, so marking every one of them permanent means a deployment
can never end up with zero surviving admins, no matter what happens to
any admin created afterward. `delete_admin` checks this before anything
else and refuses outright if it's set; separately (and for a completely
different reason - not permission, just avoiding invalidating the very
session the request is running under) it also refuses an admin deleting
their own currently-signed-in account, full stop, regardless of
`unremovable` - `admin_admins.html` doesn't even render a Delete button
on an admin's own row for exactly that reason, though the route itself
checks it too, not just the missing button.

**The migration backfills every *existing* admin row to `unremovable=1`**,
not the column's own `False` default the way a purely additive column
normally would get here (`_migrate_to_6_4_0`, `db.py`) - deliberate,
and it's the one migration in this project that isn't just "add the
column": every Admin row that exists at the moment this migration runs
was necessarily created via `create_admin.py`, since the web UI this
ships alongside is the *only* other way one can ever come to exist -
there was no such thing as a non-CLI-created admin before this exact
migration. Backfilling every existing admin this way needs no
username(s) singled out by hand, and stays exactly
consistent with the rule `create_admin.py` applies going forward.

A genuinely fresh database (the
`create_all()` path) starts a brand new admin with `unremovable=False`;
a pre-6.4.0 one migrates existing admin rows to `unremovable=True`. A
fresh admin created through the UI is listed with a working Delete
button and `unremovable=0` in the database. Deleting the original
CLI-created admin is refused with a clear message. An admin can't
delete itself (no button shown, and the same request crafted directly
against the real ID is still refused server-side), though a
*different* admin can delete it.

### Disable/reset-password for other admins, and self-service for everyone

**Why this exists:** the natural next step after the previous section
shipped - reset-password and disable/enable for other admins (not
permanent), plus letting every account (admins included) reset their
own password.

**`Admin.disabled`** (schema 6.5.0) is the same idea as `User.disabled`,
added for the same reason and enforced the same way: `auth.get_current_admin`
checks it on every request, not just at login, so disabling someone logs
them out of an already-open session immediately (logging in as a
second admin and disabling that same account from another session
bounces the disabled one's next request straight to `/admin/login`).
The admin login route
also refuses a disabled account outright, same wording pattern as the
user login route's own "This account has been disabled" message.

**"(not permanent)" - `disable_admin`/`reset_admin_password` both refuse
an `Admin.unremovable` target**, exactly like `delete_admin` already
does, and for the identical reason: disabling (or silently resetting the
password out from under) a permanent admin is a functionally-equivalent
way around the whole point of `unremovable` - it doesn't delete the
account, but it locks it out just as completely. `enable_admin` has no
such check (or a self-check) - re-enabling someone can't lock anyone out
of anything, so there's nothing to guard against.

**Self-targeting is split across three different rules, not one,
because each route has a different actual reason to care:**
- `delete_admin`/`disable_admin` both refuse your own currently-signed-in
  account outright, full stop - not a permission question (that account
  might not even be `unremovable`), purely because either action would
  invalidate the very session the request is running under.
  `admin_admins.html` doesn't even render the buttons on your own row for
  either, though both routes check it server-side too, not just the
  missing button: a request crafted against the real
  ID from that same session is still refused, not just hidden from the
  UI.
- `reset_admin_password` (another admin generating a random replacement
  for you) has **no** self-check - it doesn't touch `request.session` at
  all, so it can't lock anyone out - but `admin_admins.html` still hides
  the button on your own row anyway, pointing at the dedicated
  self-service form instead (see below), since resetting your own known
  password to a random one you'd have to go read off a flash message is
  just worse than picking your own.
- The self-service change-password/change-PIN routes below work
  regardless of `unremovable`, on purpose - that flag only ever
  restricts what *other* accounts can do to this one, never what it can
  do to itself.

**Self-service, for real this time:** `POST /settings/change_pin`
(`routers/user.py`) and `POST /admin/settings/change_password`
(`routers/admin.py`) - a new form on each account type's own Settings
page. Both require the *current* credential before accepting a new one,
unlike an admin resetting someone *else's* (`reset_user_pin`/
`reset_admin_password`, both pre-existing or added just above) - that
distinction is the actual point, not an inconsistency: an admin acting on
someone else's account is already gated behind a *different*, currently-
authenticated admin's own session, so there's nothing more to prove; this
route is reachable by anyone with an open, unattended session on the
account being changed, so proving the current PIN/password first is the
real security boundary standing between that and a silent takeover.
Logged the same minimal way as every other credential-change event in
this app (`pin_changed`/`password_changed`, no detail beyond who did
it) - the log records that a change happened, never the credential
itself, old or new, matching `pin_reset`/`admin_password_reset`.

**`auth.generate_password(length=12)`** is `generate_pin`'s admin-password
counterpart, for `reset_admin_password` - letters and digits only
(no punctuation, and no visually-ambiguous characters: no `0`/`O`,
`1`/`l`/`I`), since this is relayed in person off a screen or a
handwritten note, not pasted from a password manager. Comfortably clears
`create_admin.py`'s own 8-character minimum.

The migration itself does *not* backfill anything, unlike 6.4.0's
`unremovable` - every existing admin simply reads as "not disabled,"
which was already implicitly true of all of them. Disabling/resetting
an `unremovable` admin is refused with a clear message; a disabled
regular admin is refused at login, and an already-open session for that
same account is kicked to `/admin/login` on its very next request.
Self-service password change rejects a
wrong current password, rejects mismatched new passwords, rejects a too-
short new password, then succeeds and takes effect immediately (the old
password rejected, the new one accepted) - mirrored for a user's own
PIN change on the user side. Every new action type
(`admin_disabled`/`admin_enabled`/`admin_password_reset`/
`password_changed`/`pin_changed`) shows up correctly in the
activity log.

### A deleted admin's past reviews don't go silently orphaned

**Why this exists:** the last open item from the Accounts to-do list,
once admin deletion actually existed to make it a real question -
references to a deleted admin are replaced with that admin's name as a
plain string, with "(deleted)" alongside it.

**The actual reference in question turned out to be narrower than it
sounded** - `Job.reviewed_by_admin_id`, a real foreign key to `Admin.id`
set by `jobs.approve()`/`reject()`, is the *only* FK anywhere in this
schema pointing at `Admin` (every
`foreign_key="admin.id"` in `models.py` - there's exactly one).
`admin_note` (the rejection reason) doesn't reference an admin at all,
just what they typed. And the activity log's own "who did this" column
was never at risk in the first place: `JobEvent.actor` is a plain string
(`"admin:<username>"`) captured at write time, not a live FK - see that
model's own docstring - so a deleted admin's past approvals/rejections
already show up correctly on `/admin/jobs/{id}/log` regardless
(deleting an admin who'd approved a job, the per-job
log still reads "admin:teacher2 / approved," completely unaffected).
`reviewed_by_admin_id` itself isn't rendered anywhere today either - so
this was a real, but currently invisible, latent data-integrity gap, not
a visible bug.

**`Job.reviewed_by_name`** (schema 6.6.0) is the fix, mirroring
`JobEvent.actor`'s own already-correct design instead of patching the FK
in place: `approve()`/`reject()` now set this plain string alongside
`reviewed_by_admin_id`, every time. `routers/admin.py`'s `delete_admin`
finds every `Job` where `reviewed_by_admin_id` matches the admin being
deleted and, right before the row itself is actually removed, rewrites
`reviewed_by_name` to `"<username> (deleted)"` and clears
`reviewed_by_admin_id` to `None` - not left dangling, since SQLite can
reuse a deleted row's integer id for an unrelated admin created later
(no `AUTOINCREMENT` on this table), and a stale FK pointing at a
recycled id would silently resolve to the *wrong* account instead of
just being empty. From that point on, `reviewed_by_name` is the only
thing anything should ever display.

**The migration backfills `reviewed_by_name` for every already-reviewed
job**, not just new ones going forward (`_migrate_to_6_6_0`, `db.py`) -
by joining against whichever admin still exists with that id *right
now*. A job whose reviewer had already been deleted before this
migration ever ran has no admin row left to join against - genuinely,
permanently unrecoverable, not a bug in the migration - so those get a
generic `"(unknown - admin no longer exists)"` placeholder instead of a
real name, with `reviewed_by_admin_id` cleared the same way `delete_admin`
clears it going forward.

A pre-6.6.0 database with two
reviewed jobs - one reviewed by an admin who still exists (backfilled to
their real username) and one reviewed by an id that no longer resolves
to anything at all (backfilled to the generic placeholder, FK cleared) -
comes out exactly as designed. Approving a real job sets
`reviewed_by_name` to the reviewer's username immediately; deleting
that admin afterward clears the job's `reviewed_by_admin_id` and
updates `reviewed_by_name` to `"teacher2 (deleted)"`, while the per-job
activity log stays unaffected, still correctly showing
`admin:teacher2 / approved`.

### Duration estimates as days/hours/minutes

**Why this exists:** raw total minutes reads badly once a print's
estimate crosses an hour, and outright unreadable past a day - "1500
min" instead of "1d 1h" - per README.md's to-do list.

**`jobs.format_duration(seconds)`** is the one place this formatting
happens, called wherever a duration was previously rendered as
`(seconds / 60) | round | int` directly in a template
(`admin_dashboard.html`, `_jobs_table.html`) - both routers'
`_dashboard_context()` now compute `row.duration_display` once per row,
same pattern already established for `duration_estimate_s` itself (see
"A history-corrected time estimate"), rather than repeating the
formatting logic in Jinja. Rounds to the nearest whole *minute* first,
then decomposes that single number into days/hours/minutes - not each
unit rounded separately, which risks e.g. 59.6 minutes independently
rounding its own minutes-place to `"1h 0m"` from an input that should
just round to `"1h"` as a whole. Drops leading *and* trailing zero-value
units (`"2h"`, not `"0d 2h 0m"`), but always shows at least `"0m"` for
the (unrealistic but not impossible) case of an estimate under 30
seconds.

**`static/countdown.js`'s live "time remaining"/"over the estimate"
countdown gets the identical treatment**, via a parallel
`formatDuration()` written directly in JS rather than shared code -
this app has no build step to share a module between a Jinja-rendered
page and a plain `<script>` tag, and the logic is small and stable
enough that a second copy is the simpler choice. Same algorithm (floor/
modulo decomposition of one whole-number input, not per-unit rounding),
operating on the already-rounded `totalMin` the countdown already
computed from `Date` arithmetic, so this is genuinely the same
formatting rule applied twice, not two different ones that happen to
agree on short durations.

`format_duration()` handles the real boundary cases (under a minute,
exactly on an hour, exactly on a day,
a value that would round differently unit-by-unit than as a whole,
zero) correctly, and both dashboards render `"1d 1h"` correctly for a
sliced/queued/approved
job with a >24-hour estimate, end-to-end through the real routes and
templates. The `countdown.js` side matches by
direct algorithmic parity against the same boundary cases, not a live
browser render - this project has no JS runtime or browser-automation
tool available in the environment it's being built in right now.

### Submission timestamp and queue-wait for still-waiting jobs

**Why this exists:** per README.md's to-do list, right after the
duration-formatting item above and phrased almost identically ("the
days/hours/minutes display") - the two are adjacent but distinct asks.
This one is specifically about surfacing *when a job joined the queue*
and *how long it's been waiting since*, not the print's own estimated
length. Ties directly into the next to-do item (an admin-configurable
"old jobs" age threshold) - this is the timestamp/duration that feature
will actually split on.

**`jobs.queue_wait_seconds(job)`** - `job.queued_at` (when
`submit_draft()` actually moved it into the queue) is already recorded
and already used for `queue_position()`'s own ordering; this is the
first thing to actually *display* it. Deliberately `queued_at`, not
`created_at` (upload time) - same reasoning `queue_position()` already
documents: time spent sitting on a draft before submitting isn't queue
wait anyone actually experienced. Same naive/aware handling as
`auth.check_lockout()` (see that function's docstring) - `queued_at` is
always written as UTC but comes back tzinfo-naive once round-tripped
through SQLite, while a freshly-created "now" is tzinfo-aware; both
sides have tzinfo stripped before subtracting. Feeds the same
`jobs.format_duration()` the print-duration estimates already use (see
above) - "waiting 2d 3h 15m" is the identical formatting rule, not a
second one that happens to look similar.

**Scoped to `queued`/`approved` only, not `printing`** - both routers'
`_dashboard_context()` compute `row.queue_wait_display` unconditionally
(it's cheap, and `queued_at` is still set once a job starts printing),
but the templates only ever reference it inside the queued/approved
branch. A printing job already shows live progress and an ETA countdown
(see "Live print progress" and "What release does") - a "waiting since"
figure would read as stale or actively wrong once a job is no longer
waiting on anything, it's being acted on.

**Shown on the admin dashboard as a new "Queued" column** (date/time +
"waiting Xh Ym", the raw timestamp printed directly since `job.queued_at`
is already in scope - only the elapsed-time half needs server-side
computation) and **folded into the user's own dashboard's existing
"position N in queue" line** (`_jobs_table.html`) rather than a new
column there - that page's row already reads as one flowing sentence
per status, and this is one more clause in it, not a separate fact that
needs its own column.

Verified end-to-end against an isolated instance: two real queued/
approved jobs seeded with distinct `queued_at` values (one ~5 minutes
ago, one just over 2 days ago) rendered as `"waiting 5m"` and
`"waiting 2d 3h 15m"` respectively through the real routes/templates on
both dashboards, and a still-`sliced` draft (never queued) correctly
showed neither a timestamp nor a wait time on either page.

### Admin-configurable display timezone

**Why this exists:** per README.md's Appearance to-do list - every
timestamp shown anywhere in the app was UTC, unlabeled as such in most
places even though that's genuinely what was stored and compared
against internally. Applies everywhere at once, not per-page - a
site-wide admin setting, not a per-account preference like
theme/mode.

**`Settings.display_timezone`** (schema `4.4.0`, an IANA zone name
string, defaults to `"UTC"`) - the shared, site-wide `Settings` singleton
table already used for `draft_expiry_days` gets its second field, per
that model's own stated policy of adding columns there rather than
reaching for a generic key/value store until there's a real need.
Deliberately site-wide, not per-account: unlike theme/mode (see
"Themes"), there's no reasonable case here for two people looking at the
same job's timestamp to see two different times - a shared printer used
in one physical place has one real local time.

**`templates_env.local_time`** - a Jinja *filter*
(`{{ some_utc_datetime | local_time }}`), not a global function like
`current_theme`/`current_mode`, since this operates on a value being
displayed rather than reading `request` - most timestamp displays just
swap a raw `.strftime(...)` call for the filter directly. Converts to the
configured zone and formats with `%Z` by default, so what's shown is a
real zone abbreviation ("EST"/"EDT"/"UTC") rather than the old hardcoded
`"UTC"` string every display used to have baked into its own format
regardless of whether that was still accurate. Same naive/aware handling
as `auth.check_lockout()` and `jobs.queue_wait_seconds()` (see either's
docstring) - every stored datetime is UTC but comes back tzinfo-naive
from SQLite, while one just created in-process is still tzinfo-aware;
`.replace(tzinfo=None)` first normalizes either case the same way before
attaching real UTC tzinfo and converting. `dt=None` returns `""` rather
than requiring a separate `{% if %}` guard in every template that uses
it - several existing call sites (`admin_finished_jobs.html`'s
`finished_at`, for a job that hasn't finished yet) had exactly that
guard, now redundant and removed.

**Cached in-process, not re-read from the DB on every call - a real
design choice, not a premature optimization:** `local_time()` runs once
per *timestamp shown*, not once per page - `/admin/log` alone can render
hundreds of rows. A module-level global (`templates_env`'s
`_display_timezone`/`_display_timezone_name`, updated via
`set_display_timezone()`) avoids hundreds of redundant single-row
lookups for a value that only ever changes when an admin explicitly
saves a new one. Safe specifically because this app is single-process
(one Pi, one SQLite file - see "Deployment: zero internet access, by
design") - there's no other worker process that could see a stale
value. Primed once at startup (`main.py`, from the stored `Settings` row
- falling back to a fresh `Settings()`'s own "UTC" default on a brand
new database with no row yet) and updated immediately in
`routers/admin.py`'s `update_settings()` the moment a new value is
actually saved - a change takes effect for every viewer right away, no
restart required: saving a new
timezone through the real route immediately switches both the
dashboard and activity log, still in the same running process.

**Validated against Python's own `zoneinfo.available_timezones()`**
(`templates_env.is_valid_timezone`) - 598 real IANA names on this
machine, backed by the system's own tzdata (works with no
`tzdata` pip package installed - Python's `zoneinfo` module falls back
to the OS's `/usr/share/zoneinfo`, present by default on essentially
every Linux distribution, so this needs no extra dependency and no
internet access to work, consistent with this project's zero-internet
deployment target). An invalid submitted value is rejected with a clear
error and never saved, same pattern as every other settings-form
validation in this app; `set_display_timezone()` itself also falls back
to UTC defensively for a bad *stored* value (should never happen given
that validation, but a template filter is the wrong place to let a bad
value take down every page that shows a timestamp). The settings page
offers the full sorted list in a plain `<select>` rather than a curated
short list - a school deployment could be anywhere, and there's no way
to guess which handful of zones would actually be relevant.

**A genuinely different migration-ordering outcome than either previous
incident (see [[queue3d-version-policy]]) - this time following the
revised rule worked exactly as intended, worth recording precisely.**
The migration function was written and registered in `MIGRATIONS`
*before* `VERSION` was bumped, per that rule. Because `init_db()`
compares `MIGRATIONS`' own keys against the *stored* version - not
against `APP_VERSION` - the `4.4.0` migration actually ran on the very
next `.py`-triggered reload, *before* `VERSION` was bumped at all:
copying the real production database mid-task
found `display_timezone='UTC'` already present while
`schemaversion.version` still read `"4.3.0"`. This is a real, different
side effect from either prior incident (the first: a stored version
correctly bumped, no schema change; the second: a stored version bumped
too early, the promised column never added) - here the opposite
happened, an under-reported version with the column already genuinely
correct - and it's the *safe* direction to be wrong in: `VERSION`
merely lagged reality for one bump cycle rather than a table missing a
column it was recorded as already having. Self-correcting:
once `VERSION` was actually bumped to `4.4.0`, the next reload re-ran
`_migrate_to_4_4_0` (a safe no-op, guarded by the same "column already
exists" check every migration here uses) and `schemaversion.version`
caught up to the true state.

### Old jobs (age-threshold backlog view)

**Why this exists:** per README.md's to-do list - a still-undecided
queued/approved job could sit indefinitely with nothing surfacing that
it's been forgotten. Builds directly on the queue-wait timestamp/display
work above (same "Queued" section) - this is the exact data that feature
made visible, now actually split on.

**The one design question the to-do list itself left open:** the
threshold applies to `queued`/`approved` jobs only, not `printing`
ones. A printing job is being actively acted on, not sitting in
an undecided backlog, and already has its own live progress/ETA display
(see "Live print progress") - a second, different kind of staleness
signal mixed into the same view would just be confusing. `jobs.is_old_job()`
encodes this scoping in one place, matching the same reasoning
`queue_wait_seconds()` already uses.

**`Settings.old_job_threshold_days`** (schema `4.5.0`, defaults to 30 -
the to-do list's own example value) - the shared, site-wide `Settings`
singleton gets its third field, same pattern as `draft_expiry_days`/
`display_timezone`.

**Mutually exclusive, not just flagged - a real split:**
`_dashboard_context()` (the normal `/admin/dashboard` queue) now excludes
anything `is_old_job()` returns true for, and `/admin/jobs/old`
(`admin_old_jobs.html`) shows exactly that excluded set, computed by
`_old_jobs_context()` from the same `active_jobs(session)` query filtered
the other way - one shared source of truth, not two independently-built
lists that could drift apart. The main dashboard still flags the count
(`old_job_count`) with a link straight to the backlog view, so a growing
backlog doesn't go unnoticed just because it's out of the way.

**Fully actionable from the old-jobs page, not just a read-only list -
a real design wrinkle this raised:** since an old job is excluded from
the main dashboard entirely, approve/reject/release have to actually
*work* from `/admin/jobs/old` too - there's nowhere else left to reach
them from. `_perform_action()` (shared by every queue-action route)
gained a `return_to` form field and a small `_RETURN_TARGETS` lookup
(return path -> which template/context re-renders an error) - every
pre-existing form on the main dashboard keeps working unchanged (it
never sends the field, so it defaults to `/admin/dashboard`), while the
old-jobs page's own copies of those same forms send
`return_to=/admin/jobs/old` so a successful action - or an inline error,
same as always - lands back on the page the admin was actually looking
at, not silently back on the main dashboard.

**Two new actions specific to this page, added after the user tried it
and asked for both as immediate follow-ups:**
- **`jobs.requeue_job()`** - "move to back of queue" - resets
  `queued_at` to now without touching status, so the job goes back to
  being a normal, fully live queue entry (and, since `queue_position()`
  orders by `queued_at`, genuinely back of the line, not just redisplayed
  differently). The "still relevant, just needs another chance" option
  next to outright deleting one.
- **`jobs.delete_old_job()`/`delete_all_old_jobs()`** - a *genuine*
  delete, not another terminal status like `reject()` (which deliberately
  keeps the job and archives its files as a permanent record) - this
  removes the job and deletes the model files, with no undo,
  the same delete semantics as the separate (not yet built) to-do item
  for a user deleting their own queued job. `storage.delete_job_files()`
  is the one place this app actually unlinks files outright rather than
  archiving them. The job's own prior event history (submit, slice,
  queue-submission, etc.) is deleted right along with it - once the job
  itself is gone, an orphaned row a global log join can no longer resolve
  to a filename is clutter, not history worth keeping - and what actually
  persists is one new, `job_id=None` event recording the deletion itself
  (who did it, the filename, and who originally submitted it), the exact
  same pattern `user_deleted` already uses for a `User` that's gone by
  the time anyone reads that log entry back. `delete_all_old_jobs()` is
  the same logic looped over every currently-old job (re-checked fresh,
  not trusting whatever the page happened to render a moment earlier),
  one commit per job rather than a single batched one - simple over
  optimal for what's expected to be a handful of jobs at once, not
  thousands.

A queued job past the threshold and an approved one past a
different threshold are both excluded from the main dashboard and shown on
`/admin/jobs/old`; a job seeded as `printing` with an old `queued_at`
stays off the old-jobs list entirely. Approving and
rejecting from the old-jobs page redirects back to it, not
the main dashboard. Deleting one job removes its DB row,
its queued files, and its own prior event history, while leaving exactly
one `job_deleted` entry (with the right actor/filename/submitter) in the
global log. Requeuing resets `queued_at` to a fresh
timestamp, moves the job back onto the main dashboard, and logs a
`requeued` event; "delete all" removes every currently-
old job in one request while correctly sparing a job that was never old
to begin with.

### Delete your own queued job

**Why this exists:** per README.md's to-do list - a user submitting a
model they've since changed their mind about had no way to remove it
short of asking an admin. Directly completes the "Audit log" to-do item
about logging a delete, alongside the admin-side equivalent above.

**Genuinely shares its delete mechanics with `delete_old_job()`** (see
"Old jobs" just above) via a new private `_delete_job_genuinely()`
helper both now call - a real, unrecoverable delete (own event history
purged, files unlinked via `storage.delete_job_files()`, one new
`job_id=None` "job_deleted" event persisting), not another terminal
status like `reject()`. Only the actor and the log detail's wording
differ: `jobs.delete_own_job(session, job, user)` logs actor
`user:<name>` with just the filename in the detail (no "submitted by"
clause - the actor already says who, since here the actor and the
submitter are always the same person), while `delete_old_job()` logs
the admin's own actor plus who originally submitted it.

**Originally scoped identically to the admin version - `queued`/
`approved` only, not "any job the user owns."** Once released and
`printing`, an admin is already acting on that job; deleting it out
from under that would be a materially different, riskier action the
to-do item never asked for - `_delete_job_genuinely()`'s shared
`_require_status()` check enforces this the same way for both callers.
Since extended twice, each time to exactly what was actually asked for
rather than every terminal status at once: `slice_failed` (a draft that
never successfully sliced has nothing worth keeping and no "submit"
option either), and `rejected` (old USN `ddg.stl` jobs rejected back when the
supports calculations were off had no way to get rid of them, only
"Restore & edit," which leaves the original rejected record sitting
there regardless). Deliberately still not `done`/`failed`/`expired` -
those raise different questions of their own (a done job is a real
completed-print record; a failed one might be worth keeping to see why;
an expired draft never even reached a decision) worth their own
consideration, not bundled in by assumption.

Extending to `rejected` surfaced a real bug in
`storage.delete_job_files`, not just a one-line allowed-statuses
change: it only ever knew about `scratch/` (drafts) and `queue/`
(everything else) - a rejected job's files actually live in `archive/`
(moved there by `reject()`), so deleting one without fixing this would
have removed the database row while leaving the real files behind as
permanently orphaned garbage, unreachable by anything since nothing
else ever looks in `archive/` for a job that no longer exists. Now
branches on `TERMINAL_STATUSES` too, and removes the archived photo
file if one exists. A `done` job - deliberately still
out of scope - still refuses deletion.

**`routers/user.py`'s `_owned_draft()` helper got renamed to
`_owned_job()`** - it was always a plain ownership check with no actual
draft-specific logic in its body (the draft-status check itself always
lived in each *caller*, e.g. `edit_draft()`), and this route needed the
identical ownership check for a job that's very much not a draft
(`queued`/`approved`). Renaming the one shared helper to match what it
actually does, rather than adding a near-duplicate under a
draft-specific name, keeps `edit`/`reslice`/`submit`/`delete` sharing
one ownership check.

Verified end-to-end against an isolated instance through the real HTTP
routes: the delete button renders only for a `queued`/`approved` row and
not for a `printing` one; attempting to delete another user's job
returns a 404 (ownership enforced); attempting to delete one's own
`printing` job is rejected with the same inline flash-error pattern
every other job action already uses, leaving the job untouched;
deleting an owned `queued` job removes the DB row, its files, and its
own event history while leaving exactly one `job_deleted` entry (actor
`user:<name>`, just the filename) in the global log; and an unrelated
job belonging to a different user stays untouched throughout.

### Resize and auto-fit (model controls, part one)

**Why this exists:** the user's full "model controls" ask - rotate on
any axis, "snap to surface," resize maintaining aspect ratio, and a
one-click auto-fit - spelled out in full before pausing the OBJ feature
mid-session to build this instead. Sequenced deliberately: resize/
auto-fit first (a scale number, no new 3D interaction needed), rotation/
snap-to-surface as a separate, materially bigger follow-up (real
face-picking and rotation UI) - not attempted in the same pass.

**`Job.scale_factor`** (schema `5.5.0`, defaults `1.0`, always uniform -
never per-axis, so proportions can never distort and the aspect ratio
is always maintained). Applied in
`slicing/stl_to_3mf.build_3mf()` by scaling every vertex *before*
`center_vertices()` runs, not after - deliberate ordering: a uniform
scale from the origin doesn't change where a mesh's area-weighted
centroid sits relative to its own geometry, only its absolute size, so
scale-then-center gives the same result centering-then-scaling would,
but only if centering runs last against the already-final geometry.
Threaded all the way through the existing subprocess chain (`slice.py`
gains a `--scale` CLI flag, `pipeline.run_slice()` and
`jobs.slice_and_update()`/`start_reslice()` each gain a `scale_factor`
parameter) rather than becoming a second, parallel pipeline.

**Bounded** (`MIN_SCALE_FACTOR`/`MAX_SCALE_FACTOR`, 1%-10000%) and
validated in `start_reslice()` before anything about the job changes -
an out-of-range value is rejected with a clear message and the job's
previous state (status, scale) is left completely untouched, same
"validate before mutating" shape every other job action here already
uses.

**Where this lives: the existing draft edit page (`job_edit.html`),
not the upload form** - every motivating example for this feature
(a model that failed to slice, a model that doesn't fit) is about fixing
something *already uploaded*, which is exactly what this page already
exists for (re-slicing with new support settings). Scoped to
`sliced`/`slice_failed` drafts only, matching `start_reslice()`'s
existing status guard - not yet extended to an already-`queued`/
`approved` job, which raises the still-open "re-slice in place or count
as a new submission" question a different to-do item already flags.

**Live, before-you-commit preview - no server round trip to see the
effect of a scale change**, matching this app's existing "instant
client-side preview" philosophy (see "Upload and slicing progress").
`static/preview.js` now keeps the model exactly as loaded/parsed
(`rawGeometry`, never mutated) separately from what's actually
displayed, so a new exported function (originally `setPreviewScale(factor)`,
later folded into the combined `applyTransform()` once rotation joined it
- see "Rotate and snap to surface" below) can always compute fresh from
the true original size - repeated scale changes never compound - and a
new `autoFitScale()` computes the largest factor (up to the 10000% cap)
that would bring the *original* geometry within the build plate on all
three axes at once - shrinking an oversized model or enlarging a small
one. It used to be capped at 100%, so on a small model the button reset
the scale to 100%: a real 1.2 mm `ratatouille.stl` that needed enlarging
just snapped back to its original size.

**A model under 5 mm in every direction gets a "This model is very
small" note** on the edit page, since that's almost always a file saved
in centimetres or inches, read as millimetres. Its two buttons scale the
model ×10 (centimetres) or ×25.4 (inches). The scale cap is 10000% for
the same reason - the drag handles, the scale field, auto-fit and
`jobs.start_reslice()` all use the same bounds. The one-click "Auto-resize
to fit build plate" button in `job_edit.html` just calls that and
applies the result; the scale number field re-renders live on every
keystroke via the same function. The **read-only "View 3D" page for an
already-submitted job** (`job_preview.html`) needed the identical
treatment for a different reason: the stored model file is always the
original, unscaled upload (scaling only ever happens transiently inside
`build_3mf()`, never rewriting the file itself), so without reapplying
`job.scale_factor` there too, that page would have silently shown the
wrong size for anything actually sliced at a non-default scale.

Re-slicing
a real test model at 50% scale produces an actual `.makerbot` whose own
recorded print height is exactly half the unscaled version's (a
same-model X-axis comparison looks less clean at first - a
pre-existing skirt/purge-line artifact in the print profile inflates
the smaller print's proportional footprint, already documented
elsewhere in this project, not a scaling bug: the
input mesh's own vertex extents scale to exactly 50%
in both axes). An out-of-bounds scale is
rejected with the job's prior state intact; a valid 50% re-slice
persists correctly, producing a correctly half-sized real output
file. In the browser: live info-text updates as the scale
input changes, the "too large" error state appears and clears
correctly, and auto-fit computes the exact right shrink factor for a
genuinely oversized synthetic model (limited by whichever bed dimension
was tightest) with zero console/page errors throughout.

### Rotate and snap to surface (model controls, part two)

**Why this exists:** the second half of the user's "model controls" ask,
resumed the same session after a real slicing failure (`Flexi_Seal.stl`,
see "A real stuck-slicing incident" below) made it concrete: resizing a
genuinely asymmetric model can never fix `mbotmake`'s bed-centering
check (that check is a scale-invariant ratio), but *reorienting* it can
- shown by testing the actual failing file at a sweep of rotation
angles through the real pipeline before writing any UI for this at all.

**The highest-stakes correctness question this raised, verified
numerically before trusting any of it:** whether `THREE.BufferGeometry`'s
`.rotateX().rotateY().rotateZ()` (what the live preview already uses)
composes the same way as a matching sequence of rotation matrices in
Python (what has to run inside the actual slicing subprocess). This
holds true, to float32 precision, across 6 test cases including large/negative
angles - by actually loading this project's own vendored Three.js build
in a real browser and comparing its output point-for-point against
`slicing.stl_to_3mf.rotate_vertices()`, not by reasoning about
conventions from documentation. That numeric parity is what
`Job.rotate_x/y/z` (schema `5.6.0`, degrees, defaults `0.0`) and
`rotate_vertices()` depend on being true - a silent mismatch here
wouldn't just look wrong in the browser, it would mean an approved job
prints in a different orientation than whatever anyone actually looked
at and signed off on.

**A second, separate correctness trap found the same way, this time by
being *wrong* first and catching it before shipping:** "snap to
surface" needs to compose an *additional* rotation on top of whatever's
already dialed in, then express the combined result back as three
angles a future re-slice can reproduce. The natural-looking approach -
`new THREE.Quaternion().setFromEuler(new THREE.Euler(x, y, z, "XYZ"))`
to represent "the same rotation as calling `.rotateX(x).rotateY(y)
.rotateZ(z)`" - is simply false; verified this directly (built both,
compared results, they disagreed) before it ever reached working code.
Three.js's `"XYZ"` Euler order is *intrinsic* (each axis is the model's
own, already-tilted-by-the-previous-rotation axis); `rotateX/Y/Z` calls
compose *extrinsically* (each axis is the fixed world axis, unaffected
by earlier rotations) - two genuinely different rotations that happen
to share a label. The actual equivalent, established by a full compose-
then-decompose-then-reapply round trip (not just a single-stage check)
across three test cases including angles past 90°: Three.js's
*intrinsic* `"ZYX"` order. `preview.js`'s `computeSnapRotation()` is
built entirely on that equivalence, commented with the
reasoning directly in the code so a future change to this can't
casually reintroduce the mistake without at least reading why it's
there.

**Order of operations in `stl_to_3mf.build_3mf()`: rotate, then scale,
then center** - rotate first so scaling and centering both act on the
model's actual print orientation, not its as-authored one; rotate/scale
order between those two specifically doesn't matter (uniform scale
commutes with any rotation), but centering has to run last regardless,
since it needs the final, already-transformed geometry to compute the
right centroid and the right new Z-floor (rotating can change which
point is actually lowest). Threaded through the same subprocess chain
resize already established (`slice.py --rotate-x/-y/-z`,
`pipeline.run_slice()`, `jobs.slice_and_update()`/`start_reslice()`) -
no bounds check on the angles the way scale gets one, since sin/cos are
periodic and there's no such thing as "too rotated" the way there's a
"too small/too large" for scale.

**The UI: three degree fields (live preview per keystroke, same
`applyTransform()` resize already uses, now also taking `rotateX/Y/Z`)
plus a "Snap to surface" mode** - click the button, then click a face on
the model itself; a raycast against the currently-displayed mesh finds
which face was clicked, and `computeSnapRotation()` returns the new
total rotation that makes that face the new bottom. Click-vs-drag is
distinguished by movement distance between pointer-down and pointer-up
on the preview container (over ~5px counts as a drag, e.g. orbiting the
camera via `OrbitControls`, and is ignored) rather than by which DOM
element fired the event - the canvas is the same element either way.
`autoFitScale()` (see "Resize and auto-fit" above) was made
rotation-aware at the same time: reorienting a model changes its actual
footprint on the plate, so fitting it has to account for whatever
rotation is currently applied, not just the as-uploaded shape.

The actual `Flexi_Seal.stl` file, run
through the real production `--rotate-z 45` code path (not a one-off
script), reproduces the exact passing result found during the original
investigation and produces a genuine `.makerbot`. In the browser: manual rotation
inputs live-update the preview and correctly change reported
dimensions; a miss-click in snap mode changes nothing and stays in
snap mode; a genuine drag across the model also changing nothing
(the drag *did* orbit the camera separately, ruling out
"nothing happened because the drag didn't register" as a false
explanation); and a real click that hits the model updating all three
rotation fields, exiting snap mode, and changing the reported
dimensions to match the new orientation. Getting a *reliable* real click
onto the model at all took its own debugging - dead-center of the
preview canvas turned out to miss a hole in the middle of this
particular shape, and a synthetic `page.mouse.click()` at fixed
coordinates proved less trustworthy in this environment than Playwright's
own locator-relative `click(position=...)` - worth remembering as a
real, environment-specific quirk if this class of test needs writing
again, not evidence the underlying feature was ever broken.

### A real regression, found immediately after shipping the above: a canvas-sizing race condition

**What happened, reported directly:** "This is a major regression
failure" - the 3D preview rendered as a completely blank box, on pages
that had nothing to do with rotation at all (a previously-and-still
successfully-sliced plain `.stl`, viewed on the ordinary read-only
"View 3D" page). Investigated the obvious suspects first, and ruled
each out with real evidence rather than assumption: the real server was
serving byte-identical, correct files (diffed directly against a known-
good copy); the exact template rendered correctly server-side for the
real job in question; and the identical code, driven through a real
headless browser in an isolated test, produced a working preview with
correct dimensions. All of that pointed away from the code being
broken - until the user reported the actual fix that worked: switching
their browser to fullscreen and back made the preview reappear.

**That one detail was the real diagnosis.** `preview.js`'s scene setup
already had exactly the right idea - call `resizeToContainer()` once
immediately, so the canvas is sized correctly from the very first
frame, rather than waiting on the asynchronous `ResizeObserver` callback
that also keeps it sized correctly later. The bug was in the timing of
that *immediate* call: it runs right after `container.innerHTML = ""`
and appending a brand new `<canvas>`, reading `container.clientWidth`/
`clientHeight` at that exact moment - which can occasionally race the
browser's own layout pass and catch a transitional value before the
container has actually taken on its real, CSS-computed size. Whatever
wrong size that first call catches, the camera's aspect ratio and the
renderer's pixel buffer get locked to it, and nothing was ever queued to
correct it afterward - unless something else happened to trigger the
`ResizeObserver` later, which is exactly what a manual window resize
does. A live page that never gets resized by hand would have stayed
blank indefinitely.

**Fixed by scheduling one more, guaranteed-correctly-timed resize via
`requestAnimationFrame`, right alongside the existing immediate call -
not by replacing it.** `requestAnimationFrame` callbacks run after the
browser's next layout/paint pass completes, so this second call is
certain to see the container's real, settled size even on the rare
occasion the immediate one didn't. Cheap enough to always do rather than
trying to detect "was that first read actually wrong" from inside the
function, which isn't reliably knowable at all from there. Verified the
fix doesn't regress the ordinary, already-working case: loading a real
model in a real headless browser still produces a canvas sized exactly
to the container's CSS dimensions and a correctly-rendered preview.

**Explicitly not claimed as a deterministically-reproduced fix** - this
is a genuine browser layout timing race, not a logic bug with a fixed
input/output to assert against, and automated headless testing (this
project's main verification tool throughout) tends to run against an
already-fully-laid-out page, which is exactly the condition under which
this race doesn't occur - worth remembering as a real gap in what this
project's testing approach can catch on its own; a live user's
real-world page load remains the only way this particular class of bug
actually surfaces.

### On-canvas drag handles (model controls, part three)

**Why this exists:** the natural next step after the rotation feature
above shipped - on-canvas handles to resize and rotate the object in
the preview visually instead of only by numbers in the fields. The
number fields plus click-to-snap cover
precision and one specific reorientation, but not general-purpose
"grab it and turn/resize it by eye," which is how most 3D editors work.

**Built on Three.js's own `TransformControls` addon** (vendored at the
exact same r160 revision as the rest of this project's Three.js build,
per [[queue3d-deployment-network]]'s no-CDN rule - fetched once,
unmodified, and committed verbatim rather than hand-rolled, since
reimplementing a drag-gizmo's picking/highlighting/screen-space-sizing
logic from scratch would just be reproducing a well-tested library
worse). Two buttons, "Rotate (drag)" and "Resize (drag)", each toggling
the gizmo on in that mode - mutually exclusive with each other and with
"Snap to surface" (all three would otherwise fight over pointer events
on the same canvas), same pattern the existing snap-mode toggle already
used.

**The integration challenge, and how it resolves cleanly with this
app's existing architecture:** `TransformControls` expects to freely
manipulate an attached Object3D's own position/quaternion/scale - but
every other transform in this file is deliberately baked directly into
vertex data instead, with the displayed mesh's own Object3D transform
always kept at identity (see "Rotate and snap to surface" above, and
`computeSnapRotation`'s own comment on why). Rather than fight that
invariant, the gizmo is allowed to freely manipulate the mesh's
Object3D transform *during* a drag (cheap, and exactly what the library
expects), and only on release (`TransformControls`' own `"mouseUp"`
event - fired once a handle is actually let go, not on a mere hover)
does `commitGizmoTransform()` read the resulting delta back out,
compose it onto a running baseline, re-bake the combined result via the
same `applyTransform()` every other control uses, and re-attach the
gizmo to the freshly-created mesh `applyTransform` always produces -
restoring the identity-transform invariant before the next drag ever
starts. `dragging-changed` (a `TransformControls` event fired the
instant a drag actually starts/ends) disables `OrbitControls` for the
duration, so grabbing a handle can't also spin the camera - both listen
on the same canvas element.

**Reused, not reinvented, the rotation math this session had already
verified numerically:** the mesh's own quaternion after a drag session
(starting from identity, since it's always freshly rebaked before each
drag) *is* that drag's rotation delta - composing it onto the running
baseline via the established intrinsic-`"ZYX"`-Euler equivalence is
exactly `computeSnapRotation`'s own `snapQuat.multiply(currentQuat)`
pattern, reused rather than re-derived.

**A hard product requirement needed its own small fix, not a
work-around avoided:** "resize... while maintaining the aspect ratio"
- but `TransformControls`' scale mode ships with three independent
per-axis handles plus one uniform corner handle, matching a general-
purpose 3D editor's needs, not this app's specific one. Rather than try
to hide the individual X/Y/Z handles (their visibility logic is bound
up with the same flags used for rotate/translate axes too, and there's
no clean way to keep only the uniform corner visible), every drag in
scale mode is forced uniform directly: a listener on `TransformControls`'
own `"objectChange"` event (fired continuously *during* a drag, not
just at the end) copies whichever axis actually changed into the other
two, every frame - so which handle was grabbed stops mattering at all;
every scale drag behaves as one single resize.

**A real, numerically wild bug found by testing the actual drag
interaction, not just reading the code as correct:** `TransformControls`'
own free/uniform ("XYZ" corner) scale handle computes its factor as
`pointEnd.length() / pointStart.length()` - the ratio of distances from
the object's origin to where the drag's start/end points intersect an
invisible helper plane. A drag that happens to *start* very close to
that origin makes `pointStart.length()` near zero, and the resulting
ratio can come out wildly large, or even negative (dividing by a value
that crossed zero) - reproduced directly while testing this feature: a
single drag turned a 100% scale into `-558084917.9%`. This is a real,
known characteristic of the underlying library's own math (not a bug
introduced here, and not something hiding the handle would fix, since
any sufficiently-central click has the same issue) - but "resize while
keeping proportions" should never actually show a negative or
astronomical result regardless of what the widget's own math allows.
Fixed by clamping the committed result in `commitGizmoTransform()` to
the exact same `MIN_SCALE_FACTOR`/`MAX_SCALE_FACTOR` bounds
`jobs.start_reslice()` already enforces server-side (1%-10000%),
falling back to the pre-drag scale entirely for a non-finite or
non-positive result rather than clamping a meaningless number into
range. Verified directly: the same degenerate near-origin drag that
previously produced the billion-percent result now lands safely inside
bounds every time, while an ordinary, well-clear-of-center drag still
produces its genuine, unclamped ratio.

**A real test-harness bug worth remembering the shape of, caught while
verifying this rather than shipped as a false "it works":** an
automated click on the "Rotate (drag)"/"Resize (drag)" buttons -
sitting further down the settings form than the preview canvas -
scrolled that button into view, which pushed the canvas (much higher up
the page) entirely out of the viewport; screen coordinates computed
*before* that click were then stale, silently producing "hits" at
off-screen coordinates that a real drag can never reach. The actual
raycasting/projection math was correct throughout - the bug was in
trusting a canvas position computed before an intervening action that
could move it, the same general lesson this session's snap-to-surface
testing already hit once (a stale click position computed before a
drag had orbited the camera). Fixed in the test by re-fetching the
canvas's position (scrolling it back into view first) immediately
before every interaction, never reusing a position computed earlier in
the run.

Verified end-to-end in a real headless browser: a real drag on the
free-rotate handle changes all three rotation fields and exits nothing
else's mode; a real drag on the free-scale handle (from a well-clear-of-
center starting point) changes the scale field to a sane, positive
value; the same degenerate near-origin drag is safely clamped rather
than producing an absurd number; turning on either drag mode correctly
turns off "Snap to surface" (and vice versa, per the existing mutual-
exclusivity code); and zero console/page errors throughout.

### A real bug found using the feature for real: whole-number-only percent/degree fields

**User report, using "Auto-resize to fit build plate" on a real model
(a fighter jet): "The resize field accepts only whole number
percentages, not float with a decimal."** All four of the scale/
rotation `<input type="number">` fields (`scale-percent`, `rotate-x/y/
z`) had `step="1"` - a leftover from when these fields were first added
and always expected to be hand-typed in whole units, never revisited
once `autoFitScale()`, `computeSnapRotation()`, and the drag gizmo's
`commitGizmoTransform()` all started *computing* values to 2 decimal
places (`Math.floor(factor * 100 * 100) / 100`, `Math.round(x * 100) /
100`, etc.) and writing them straight into these same fields.

**The actual failure mode, not just the symptom description:** typing or programmatically setting a decimal
value into a `step="1"` number input is allowed - the field displays it
fine, and this app's own live-preview `"input"` listener fires and
updates the 3D view correctly regardless, since `parseFloat()` doesn't
care about `step` at all. The break is specifically at **submission**:
a plain `<form method="post">` submit (this page uses one, unlike the
upload form's manual XHR) runs the browser's native constraint
validation first, and a `step="1"` field holding a non-integer value
has `validity.stepMismatch === true` - the browser silently refuses to
submit at all, showing only its own native tooltip instead of doing
anything this app's code could catch or report.
Setting `63.47` into a `step="1"` copy of this field reports
`checkValidity() === false` / `stepMismatch: true` and never reaches
the server at all; the identical value against a `step="0.01"` field
reports valid and reaches `/jobs/{id}/reslice` correctly.

**Fixed, not documented as a limitation** - a real limitation would
need to be stated on the page, but the right call here was to check
whether it actually needed to *be* a
limitation first, and it didn't: the server side already accepted a
plain `float` for every one of these fields with no integer
requirement (`routers/user.py`'s `reslice()`, `jobs.start_reslice()`),
so the `step="1"` attributes were a client-side-only restriction with
no reason behind them once the auto-computed features existed.
Changed all four to `step="0.01"`, matching the exact precision every
value-producing feature already rounds to - min/max bounds (`min="1"
max="1000"` on scale) are untouched, so out-of-range values are still
caught the same way they always were, just no longer also silently
blocking any in-range value with more than zero decimal places.

### Auto-fit's blind spot: asymmetric models, and automatic rotation retry

**Real report, using "Auto-resize to fit build plate" on an actual F-35
fighter jet STL model, followed by a genuine slicing error:** OrcaSlicer
refused to slice the auto-fit result at all. Investigated the real
error directly rather than guessed at it - OrcaSlicer's own terse CLI
output ("run found error, return -50, exit...") gives almost nothing to
go on, but re-running it with `--debug 4 --logfile` produces a much more
detailed internal log, which named the actual reason plainly: `"Plate 1:
... Nothing to be sliced, Either the print is empty or no object is
fully inside the print volume before apply."`

**Root cause, from direct computation against the real mesh:**
`autoFitScale()` and the "too large" warning both measured the model's
raw bounding-box span against the bed dimensions, implicitly assuming
the model would end up centered by that same bounding box once placed.
It doesn't - `renderGeometry()` (and `stl_to_3mf.center_vertices()` on
the server side) center on the area-weighted surface centroid instead
(see "Rotate and snap to surface" above for why that centering exists
at all), which for a strongly asymmetric shape can sit nowhere near the
bounding-box middle. Computed directly for the real jet mesh: raw Y
span was 2000.8mm, needing a ~9.75% shrink to fit the bed's 195mm depth
by span alone - but the actual surface centroid sat at Y=297.9, while
the bounding box's own middle would have been roughly Y=-1.4 - a ~299mm
difference. At the auto-fit-computed 9.74% scale, the *span* fit
(194.9mm, just under 195mm) but the *centered* placement didn't:
Y ranged from -126.6mm to +68.3mm relative to the bed's own -97.5/+97.5
half-depth - one side alone extended ~29mm past the edge, even though
the total footprint was small enough to fit if it had been centered
some other way.

**Fixed by measuring the real constraint - not "does the span fit," but
"does each side, measured from the centroid, fit its own half of the
bed":** `autoFitScale()` now computes `halfExtentX/Y` as the larger of
`|min - centroid|` and `|max - centroid|` per axis, and divides the
bed's own half-width/half-depth by that instead of the old
`bedDimension / span`. This is a strict generalization, not a special
case bolted on: for any roughly-symmetric model (where the centroid
already sits at the bounding-box middle), `halfExtentX` reduces to
exactly `size.x / 2`, reproducing the old formula's result bit-for-bit
- only a genuinely asymmetric model gets a different (correct) answer.
`renderGeometry()`'s "does this fit" check (which drives the red/blue
model color and the info-text warning) got the equivalent fix: instead
of comparing the raw pre-centering span to the bed dimension, it now
recomputes the bounding box *after* centering and checks each side
against the bed's actual half-extent directly - the same shape of fix,
applied to the check that runs on every render rather than only on an
auto-fit click.

The corrected
formula computes 7.50% for this model (not the old, wrong 9.74%), and
re-centering the actual mesh at that scale through the real Python
pipeline shows all three axes now genuinely fit (Y lands exactly on
the boundary, -97.5, as expected for the axis that's the binding
constraint). Re-running the real OrcaSlicer CLI at the corrected scale,
it no longer refuses to slice, and auto-fit on the actual model
reports 7.5% and clears the
"doesn't fit" warning, with zero console errors.

**A second, separate, already-known failure surfaced right underneath
once the fit itself was fixed:** at the corrected scale, OrcaSlicer
proceeded but `mbotmake`'s own bed-centering safety check
(`assert -0.15 < yrel < 0.15` - see "A real stuck-slicing incident" and
the Flexi_Seal investigation elsewhere in this file) still rejected it,
with `yrel = -0.2995` - the same failure class as those two earlier
investigations, on a third, independent real model. Swept a handful of
Z rotations against the real file to check whether the same fix would
apply again: 45° and 60° both produced a genuine `.makerbot`; 15° and
30° did not. General, not a one-off.

**This is what prompted the automatic-rotation-retry feature, built the
same session:** rotating the object resolved the slicing error, which
motivated suggesting a rotation on a slicing error, then attempting
rotation automatically on one instead of just suggesting it - retrying
every reasonable rotation rather than stopping at the first one tried.

Which rotations are retried depends on the failure
(`jobs.rotation_candidates_for()`):

- **Setup problems** (a missing system library, an unwritable file, a
  slice that timed out) aren't retried at all - rotating can't fix them.
- **"Too big for the bed"** retries 90° and 45° about Z (onto the bed's
  long axis, or its diagonal), then lying on its side about X or Y.
  An orientation that still doesn't fit fails `slice.py`'s size check in
  seconds, before OrcaSlicer starts.
- **Any other slicer failure** retries lying it on each of its four
  sides (±90° about X or Y). Turning about Z slices the same layers, so
  it can't change these. The 45° Z turns that fixed the models above got
  past `mbotmake`'s bed-centering check, which is now a warning.

The retries share a **3-minute limit** (`AUTO_ROTATE_BUDGET_S`), after the
first attempt: each gets only the time left, and one doesn't start with
less time left than the first attempt took. While they run, the job's
row says which one ("trying another orientation (2 of 4)"). If none
works, the failure says how many were tried, and whether the limit
stopped it.
`jobs._slice_with_rotation_retry()` tries the orientation actually
requested first, and only sweeps
the candidates if that fails *and* `Job.rotation_manual` is still
`False` - i.e. this job's orientation has never been deliberately set
(typed, drag-rotated, or Snap-to-surfaced) on any past re-slice - see "A
real silently-overridden-orientation incident" below for why that can't
just be inferred from a single request's own value or a single page
load's own state. If a
candidate other than the requested one is what worked,
`slice_and_update()` updates `Job.rotate_x/y/z` to what was *actually*
sliced (not silently leaving the fields showing the orientation that
failed) and repurposes `Job.slice_error` - normally error-only - as a
one-time informational note on an otherwise-successful `sliced` job,
explicitly saying what was requested and what was substituted;
`job_edit.html` renders it as a plain note (not styled as an error) and
it clears itself the next time a re-slice succeeds without needing to
fall back to a candidate. If every candidate also fails, the *original*
requested orientation's own failure is what gets reported (not
whichever candidate happened to run last) - the one the user actually
asked for is the most relevant thing to show - and the `slice_failed`
page's own hint text says which rotations were already tried
automatically, so a user doesn't waste time retrying them by hand.

Uploading the Flexi_Seal model fresh (rotation
defaulting to 0/0/0, deliberately not pre-rotated) and letting the real
background slicing task run to completion lands it on
`sliced` (not `slice_failed`) with `Job.rotate_z` automatically set to
`45.0` and a clear note on the edit page explaining exactly what
happened and why the rotation fields show a value nobody manually
entered.

### Moving the model on the plate

A model is placed with its balance point (volume centroid, see
`slicing/stl_to_3mf.center_vertices`) at the middle of the plate. For a
lopsided model - a wrench with a solid head and a long handle - that
leaves the light end hanging off the edge even when the whole model is
shorter than the plate. Two edit-page controls under the preview move it:

- **Center on plate** puts the middle of the model's outline at the
  middle of the plate (`preview.js` `centerOnPlateOffset`).
- **Move (drag)** shows move handles on the model, limited to the plate
  (no up/down).

The result is stored as `Job.offset_x`/`offset_y` (mm, schema 9.5.0) and
applied after rotation and scale, the same way by the preview and by
`stl_to_3mf.build_3mf`. Restore and Reprint copy it. The edit page
recenters automatically after Snap to surface (a new face means a new
footprint) and after Auto-resize, which now fits the model centered by
its outline with 0.5 mm to spare, rather than around its balance point.

The slicer also moves a model nobody has moved: when the default
placement hangs off but the model fits centered by its outline, slice.py
(`--center-if-needed`, always passed by `pipeline.run_slice`) places it
that way and prints the offset it used. `jobs.py` records it on the job
and logs a `centered` event, so a lopsided upload slices on the first
try and its preview shows where it was actually sliced. A model that was
moved partly off the plate fails with "hangs off the edge" and a pointer
to Center on plate; that failure doesn't trigger the automatic rotation
retries, which would undo the move.

### Snap to surface lays the model on a whole face

Snap to surface turns the model so a whole flat face sits on the plate,
not the one triangle under the pointer. Much of what looks like a flat
side is really bevels, rounded rims and the walls of holes: on the
Voronoi-handle wrench (`wrench_v2_assembly_VORONOI_FIXED.stl`) only 53%
of a side, seen face on, is within 2° of flat and 32% is tilted 10-60°,
so laying it on the clicked triangle tilted the model to whatever slope
the click landed on.

`preview.js` `findRestFaces` lists, once per loaded model, the faces it
can lie on: a plane holding at least 0.5% of the model's surface with no
vertex past it. A side can be stepped - the wrench's handle is thinner
than its head - so only the outermost level touches the plate; the
parallel levels behind it count as the same side. Together the rest faces
wrap the model like a box, and `pickRestFace` takes the one the pointer's
line of sight enters that box through, so a click on a bevel or into a
hole still picks the side it's on. Where it enters off every rest face (a
dome, or a sphere with no flat face at all) it falls back to the triangle
under the pointer.

In Snap mode the face a click would pick lights up as the pointer moves
(`showSnapTarget`): bright amber where it will touch the plate, darker
amber for the rest of that side. On the wrench, pointing anywhere on the
side - flat, bevel or hole - now lays it flat on that side.

A face says how the model should lie, not which way round it should
point, so a snap that leaves it hanging off the plate also turns it about
the vertical (`preview.js` `fitTurnOnPlate`, added to Rotate Z) and
centers it. Of the turns that fit, it takes the one leaving the most room
to the nearest edge, to the mm, smaller turn first; a model that already
fits isn't turned, and one no turn can fit is left for Auto-resize. The
wrench laid on its side is 266 mm long and lay across the plate's 195 mm
depth; it's now turned -62°, 237 x 136 mm with about 57 mm to spare each
way, and slices there.

### Size reference: a coin or a bill

The preview's camera frames the model and plate together, so on its own
it's hard to tell a 3 cm print from a 30 cm one. A **Show size
reference** button in the top corner of every 3D preview (the upload
form, the edit page and View 3D - it's added by `preview.js` itself) puts
a US quarter (24.26 mm across, 1.75 mm thick) or a dollar bill
(155.96 x 66.29 mm) on the plate beside the model. They're objects in the
same scene, so they zoom and turn with the model, and follow it when it's
moved or reoriented. They're silver and green with their size printed on
top, unlike the model (blue, red when it doesn't fit) or the Snap to
surface highlight (amber), and they're never part of what's sliced.
Whether the reference is shown is remembered per browser
(`localStorage`, `queue3d.sizeReference`).

Only one is shown, the one closer to the model's size
(`placeSizeReference`): the longer side of the model's footprint against
each item's longer side, by ratio, so the switch-over is at about 62 mm.
Next to a 41 x 56 mm figure (`ratatouille.stl` at 50x) the bill is
three times its size and the quarter half of it.

It goes right beside the model, on the plate where there's room: in
front first (the side the camera starts on), then right, left and
behind, the bill also turned lengthways. For a big model - a 237 mm
wrench laid diagonally, say - there isn't, and it goes in front anyway,
hanging off the plate, since next to the model is what makes the
comparison.

### Printing on a raft

A model with no flat bottom - a ship's round hull - touches the plate
along one thin line, so it rocks and the first layer squashes that line
flat. **Print on a raft** (edit page, `Job.raft_enabled`, schema 9.6.0)
slices it on OrcaSlicer's raft: `slice.py --raft` sets `raft_layers` to
`RAFT_LAYERS` (3), 0.9 mm of base a little wider than the model
(`raft_expansion`), with the model starting `raft_contact_distance`
(0.1 mm) above it so it snaps off. With supports on as well, the supports
under the hull stand on the raft instead of on separate feet. On the
Stalwart-class DDG (job 42's settings: 27.4%, tree_slim supports) the
first layer went from a 23 x 151 mm spread of support feet plus a tiny
hull contact to a solid 27 x 155 mm raft, with the hull starting 1.0 mm
up; about 2 g of filament and 12 minutes more. OrcaSlicer can't slice a
model floating in mid-air - it always drops it onto the plate - so a raft
is how a model is raised.

The raft is drawn in the preview with the supports: gcode tags raft
layers as `Support`/`Support interface`, so `supports.py` already picks
them up, and its JSON is generated whenever supports *or* a raft is on.
That file is now `{"segments": [...], "model_lift": mm}` (a bare list
before 9.6.0, still read): `model_lift` is the top of the last layer
printed before any of the model, and `preview.js` draws the model that
far up so it sits on its raft instead of inside it. Restore and Reprint
copy the setting.

### A real silently-overridden-orientation incident

**What happened:** a model sliced lying on its side by default; the
submitter used "Snap to surface" to deliberately reorient it standing
upright instead, since it prints better that way. Re-slicing with that
chosen orientation failed the printer's own bed-centering check
(`mbotmake`'s `assert -0.15 < xrel < 0.15`, same check "A real
stuck-slicing incident" and the Flexi_Seal investigation elsewhere in
this file already cover) - and the job came back lying on its side
again anyway, `Job.rotate_x/y/z` silently reset to whatever candidate
in the retry list happened to pass that check first. Every
further attempt at a different upright orientation met the identical
fate.

**Root cause: the retry sweep never actually distinguished "the
requested orientation is the untouched default" from "someone chose
this on purpose."** `_slice_with_rotation_retry()`'s own docstring
always claimed "respecting an explicit user choice, not second-guessing
it," but the code only ever honored that for the *first* attempt at
whatever orientation was requested - the instant that attempt failed,
it swept every retry candidate regardless of whether the
requested orientation came from a genuinely untouched upload or from
someone deliberately dragging/snapping it into place, silently landing
on and saving whichever candidate happened to pass the bed-centering
check. That check has nothing to do with which orientation actually
prints *better* - only the person who clicked Snap to surface can judge
that - so a real, considered choice was being overridden by a check
that was never meant to adjudicate print quality, with no way to say
"no, I want it this way even if that check fails" and no clear
indication it had happened beyond a note most people would only find
by opening the edit page's own collapsed error detail.

**First fix attempt (insufficient): only sweep when the requested
orientation is still exactly `(0, 0, 0)`.** Any other requested value
was respected all the way through: if it failed, it was reported as a
failure, in full, rather than silently replaced. This shipped, and a
real re-slice of the same job proved it wrong within minutes: **the
sweep still ran, and the job still came back lying on its side.**

**Real root cause: a deliberate choice can itself compute out to
exactly `(0, 0, 0)`, and value alone can't tell that apart from "never
touched."** Snap to surface doesn't produce a fixed number - it
computes whatever absolute rotation makes the clicked face the new
bottom. For this job, the face the submitter clicked to "stand it back
up" was the one that restores the model's own original, as-designed
orientation - which is `(0, 0, 0)`, the exact same value an untouched
upload starts at. The activity log proved it directly:
`reslice_started`'s own detail string only omits its `rotate=(...)`
suffix when the three values it was actually given are precisely
`(0.0, 0.0, 0.0)` - and that's exactly what every re-slice attempt
logged, confirming the server received the deliberately-chosen `(0, 0,
0)` and, by the first fix's own value-only test, treated it as an
untouched default and swept right past it - overriding the exact
choice it was supposed to protect.

**Second fix attempt (also insufficient): track *intent* for one
submission at a time.** A hidden `rotation_touched` field on
`job_edit.html`'s settings form starts at `"0"` on page load and is set
to `"1"` by every control that actually changes rotation - typing a
value, a drag-rotate commit, or a Snap-to-surface click.
`routers/user.py`'s `reslice()` read it and skipped the sweep whenever
either that flag was set or the value was non-default - so the
deliberately-chosen `(0, 0, 0)` above was finally respected, on that
one re-slice. It still wasn't enough: this flag lived only in that page
load's own DOM, reset to `"0"` the moment the page reloaded for any
reason - including the redirect back to the edit page after that very
re-slice finished, success or failure. A second real report proved it:
re-slicing an *already-deliberately-oriented, already-successfully-sliced*
job a second time - without touching rotation at all, just re-submitting
the same settings, which is a completely ordinary thing to do - looked
exactly like a fresh untouched default again on that second submission,
and got swept right back to lying on its side.

**Real fix: make the choice persist on the job, not the page.** A new
`Job.rotation_manual` column (schema 8.1.0) is set `True` the first time
any re-slice arrives with `rotation_touched`, and stays `True` for the
rest of that job's life regardless of how many page loads or
not-about-rotation-at-all re-slices happen afterward -
`jobs.start_reslice` ORs the incoming per-request flag into it rather
than replacing it, and `slice_and_update` reads it fresh from the job
row (never passed through as a stale parameter) when deciding whether
`_slice_with_rotation_retry` may sweep. This closes the real gap above:
a job's orientation, once deliberately chosen, is respected across
every re-slice from then on, not just the one that set it. The one way
back is now explicit rather than incidental: `job_edit.html` shows an
"Let this app search for a working orientation automatically" checkbox
whenever `rotation_manual` is set, and checking it (`auto_orient` in the
form) resets the flag to `False` for that re-slice - reloading the page
alone no longer does it, since that was exactly the accident this fix
closes. A plain no-JS form post can't set either field, so it falls
back to the original, imperfect value-only heuristic - a real but
narrow regression versus the JS path, accepted because every real
editing action on this page is already JS-driven (the 3D preview
itself requires it). The genuinely-untouched-upload case (a fresh
file, never rotated, `rotation_manual` still `False`) is completely
unchanged either way.

**A real remaining gap: the preview always shows the model
centered in the frame, even when it's off-center on the bed.** True, and distinct
from the calculation bug above (which is fixed - the red/blue color and
info text are now numerically correct for exactly this case). The
camera itself still frames around the *model's own* size and centroid
(`camera.position.set(radius * 1.4, ...)`, `radius` derived from the
model, not the bed), not the bed's fixed physical dimensions - so every
model, whether it comfortably fits or genuinely hangs off one edge,
gets framed to look similarly "centered in the picture," and the bed's
true, fixed-size rectangle can be easy to miss as the actual frame of
reference. The color/text warning is real and correct, but a viewer
who's only glancing at the picture rather than reading the info line
could still miss an overhang. Not addressed here - would need the
camera (or at least the bed-plate rendering) to hold a consistent,
recognizable scale/position across every model rather than re-framing
per-model, which is a real design change to how the preview frames
itself, not a quick follow-up to this fix.

### Browsing finished jobs, and the audit log

**Why this exists:** a real report, not a planned feature landing on
schedule. A rejection recorded correctly
in the database (`status='rejected'`, the note, timestamps, all there)
but there was nowhere in the UI to go see that, since `active_jobs()`
(deliberately, for the queue view) only ever shows `QUEUE_STATUSES` -
so the row just vanished, and from the admin's side that read as "nothing
happened" rather than "it worked, and here's where it went."

Three views, kept separate on purpose (they answer different questions):

- **`/admin/jobs/finished`** (`jobs.finished_jobs`, most-recently-finished
  first) - browsing past jobs: everything in `TERMINAL_STATUSES`
  (rejected/done/failed/expired), with the rejection note if there is one
  and a working "View 3D" link, since a job's files and preview are
  completely unaffected by its status leaving the active queue list - it's
  easy to mistake "the row is gone"
  for "the data is gone," which it isn't.
- **`/admin/log`** (`jobs.all_events`, most-recent first, capped at
  `ACTIVITY_LOG_LIMIT` = 500) - **the actual "admin log view"**: one flat
  table
  of every event across every job, not something you have to open one job
  at a time to see - "what's been happening, at a glance," across
  everything, not just a log of each submission. Filtering this
  down by actor/action/date range was explicitly deferred at the time
  ("I will ask for log filters later") - now built, see "Filters" below.
- **`/admin/jobs/{id}/log`** (`jobs.job_events`, oldest first) - one job's
  complete history in isolation, for when the global log's job link is
  clicked, or the "Log" link is followed straight from a queue/finished-
  jobs row: every submit, slice attempt, re-slice, queue-submit, approve,
  reject (with the note), release, and outcome for *that job specifically*,
  each with who did it and when. `Job` itself only ever holds the
  *latest* review snapshot (`reviewed_at`/`reviewed_by_admin_id`/
  `admin_note`) - this (and the global log above, which draws on the same
  underlying table) is the full sequence that snapshot alone can't show.

Both log views read from the same `models.JobEvent` table rather than
cramming a whole history into more columns on `Job`. `jobs.log_event()`
is the one place every entry gets written, called
right alongside the `session.add(job)`/`commit()` for whatever change
it's recording (never as an afterthought in a different transaction),
from every function in `jobs.py` that changes a job's status, plus
`routers/user.py`'s `upload()` (the initial `submitted`) and
`cleanup_drafts.py` (`expired`, actor `"system"` - the one case with no
person behind the action). `actor` is a plain label
(`"user:<name>"`/`"admin:<username>"`/`"system"`) rather than a real
foreign key to either `User` or `Admin` - simpler than a polymorphic FK
for something only ever displayed, never joined against.

Every action type - submit, slice success, slice failure, re-slice
(both outcomes), queue
submission, approve, reject, and both `mark_finished` outcomes -
produces the right log entry with the right actor. A rejected job
correctly disappears from the active queue *and* shows up in the
finished-jobs list as `rejected` with its note, closing the actual gap
that was reported; the global log (`/admin/log`) shows entries from
multiple different jobs and users interleaved in true most-recent-first
order, not grouped by job.

### Filters, on every job/log/user listing

**Filters** cover every job/log/user listing table, on whichever fields
a given table actually has: substrings, color, status, est print time,
user (if admin), date/time
range, action (activity log), etc. A
plain GET query-param form, fields laid out left-to-right in the same
order as the table's own columns, sitting on the same page directly
above the table rather than a separate page - there's no meaningful
performance
difference between that and an htmx-based live-filter approach: the
underlying SQL query cost is identical either way;
only the response payload size differs, and negligibly at this app's
realistic scale - plus an explicit "Clear filters" link back to the
bare, unfiltered URL on every one of these forms.

**Why GET, not POST, and why query params at all:** a filtered view's URL
is bookmarkable and shareable this way, and works with zero JavaScript -
consistent with this app's general server-rendered-page philosophy (see
e.g. the plain `<form method=post>` uploads elsewhere). It's also what
makes "carry the current filter forward through an action" (below)
possible at all: a query string is just part of the URL, so redirecting
or re-rendering with it intact is a plain string operation, not session
state to manage.

**`app/filters.py`** is the shared layer every listing route builds on -
built once here rather than a slightly different version in each of the
six-plus routes that need some subset of it:

- **`apply_job_filters(query, ...)`** - the workhorse, applied to a
  `select(Job)`-based query by `jobs.jobs_for_user`/`active_jobs`/
  `finished_jobs` alike. `q` (filename substring), `color` (exact match,
  plus a `"__any__"` sentinel meaning "no color set at all" - a real
  `Color.name` can never equal this), `status` (exact match), `min_minutes`/
  `max_minutes` (compare against `Job.duration_estimate_s` converted from
  stored seconds, matching what every duration this app displays is
  already rendered in), a date range on whichever single timestamp
  column that particular view already shows as its own "date" (
  `created_at` for the user's own dashboard - the closest thing a draft
  that's never been queued has; `queued_at` for the live queue and old-jobs
  view, matching their "Queued" column; `finished_at` for finished jobs,
  matching its "Finished" column), and `user` (a submitter-name
  substring, admin views only - a user's own dashboard has no submitter
  column to filter on at all).
- **`local_date_bounds(date_from, date_to)`** - turns two plain
  `YYYY-MM-DD` strings into the UTC instants bounding that whole range of
  *local* calendar days, in the admin-configured display timezone (see
  `templates_env.local_time`, and the new `get_display_timezone()`
  accessor added alongside it) - not literal UTC midnight, which would
  silently shift the filtered range by however many hours the display
  timezone is offset from UTC. `date_to` is inclusive of the entire day
  (bounded by the start of the *next* local day) - "through the end of
  that day," matching what someone picking an end date actually means.
- **`apply_event_filters(query, ...)`** - the activity log's own version,
  since `JobEvent` isn't a `Job` listing at all: `q` matches either the
  joined job's filename or the event's own `detail` text (an
  account-lifecycle event has no job to match a filename against at
  all), `actor` a substring, `action` an *exact* match (the log page
  offers this as a dropdown of real recorded actions - see
  `jobs.distinct_event_actions` - not a freeform field), plus the same
  date-range handling as above, against `JobEvent.at`.
- **`apply_user_filters(users, ...)`** - deliberately a plain in-Python
  filter over an already-fetched `list[User]`, not a SQL `WHERE` builder
  like the two above: the users table is realistically tiny for a
  single-printer, single-school deployment (unlike `Job`/`JobEvent`,
  exactly why those two got real indexes - see below), so there's no
  performance reason to push this into SQL.
- **`job_filter_params`/`event_filter_params`/`user_filter_params`** -
  plain functions used as FastAPI dependencies (`Depends(...)`) on every
  listing route, so the full set of query params a filter form can ever
  submit is bound in exactly one shared place. `min_minutes`/
  `max_minutes` are typed `str | None`, not `float | None`, on purpose:
  typing them as `float` lets FastAPI's
  own query-param coercion reject `""` with a 422, and a GET form submits
  *every* one of its fields regardless of whether it has a value - so
  leaving either field blank (the overwhelmingly common case) would break
  *every* ordinary use of the filter form outright - not obvious from
  reading the code
  alone, since a hand-built query string with only the params actually
  wanted (exactly what manual testing tends to do first) never
  reproduces it.
- **`job_filters_from_query_params(request.query_params)`** - same
  result as `job_filter_params`, but reading from a plain
  `request.query_params` instead of FastAPI's own binding - needed by
  `routers/admin.py`'s queue-action routes (approve/reject/release/...),
  which are POSTs with no query-param dependency injection of their own.

**Carrying a filter through an action, not just a page load:** every
admin queue
action (approve/reject/release/mark done/mark failed/requeue/delete) is
a `POST` to a fixed URL, and a plain `RedirectResponse("/admin/dashboard")`
after one would silently drop back to unfiltered every single time, even
though the action itself succeeded. Handled two ways together:
`routers/admin.py`'s `_query_suffix(request)` appends the current
request's own query string to a redirect target, and every action
`<form>`'s own `action=` attribute in `admin_dashboard.html`/
`admin_old_jobs.html`/`admin_users.html` does the same, so the POST
itself arrives carrying the filter along too (`request.query_params` is
otherwise empty on a POST to a bare relative URL - a browser does *not*
inherit the current page's query string into a form's `action` unless
it's explicitly there). Approving a job
from a `?color=Red`-filtered dashboard redirects back to
`/admin/dashboard?color=Red`, and triggering a real `JobActionError` from
that same filtered view re-renders with both the error
*and* the filter's own submitted value still showing in the form.

**...unless the action itself empties that filter.** An action
performed with a filter in place keeps that filter afterward, unless
the action leaves 0 records still matching it. Keeping
`?status=queued` after approving the *only* queued job matching it would
land back on a real page that just looks broken - the filter's own
fields still showing what was typed, the table showing nothing, with no
obvious way back to everything else. `filters.filtered_redirect(path,
request, still_has_rows)` (shared by both routers - see below) re-runs
the exact same filtered query right after the action (a real, fresh
count - not the pre-action count minus one, which would be wrong the
instant the action itself changes whether another row matches too, not
just removes the acted-on row some other way) and only keeps the query
string if that still returns at least one row. Against
a real queue with two jobs sharing a color: rejecting the first (one
still matches) keeps `?color=Red` on the redirect; rejecting the second
(now the last match) redirects to the bare, unfiltered
`/admin/dashboard` instead. Same on the users page: disabling
the one remaining user matching `?status=active` drops that filter on
redirect, rather than keeping it pointing at an empty table.

**A real gap in the first version of this fix, caught by the user
directly:** "The delete operation is not retaining the filter when there
were 2 before the operation. The filter I'm using is `status=slice_failed`
as a user." `filtered_redirect`/`query_suffix` had only been wired into
`routers/admin.py` - the equivalent user-side actions
(submit/delete/restore/reprint on `/dashboard`, and the reported one)
were still doing a plain, unconditional `RedirectResponse("/dashboard")`
with no filter carried at all, and `_jobs_table.html`'s own action
`<form>`s (unlike `admin_dashboard.html`/`admin_old_jobs.html`/
`admin_users.html`, all fixed the first time) never got a query-string
suffix on their `action=` attribute either - meaning `request.query_params`
would have been empty on those POSTs even if the redirect logic had been
there. Fixed by moving `query_suffix`/`filtered_redirect` out of
`routers/admin.py` into `filters.py` itself (both are generic - neither
one ever referenced anything admin-specific), and wiring them into
`routers/user.py`'s four dashboard-returning actions the same way, plus
adding the missing `{{ qs }}` suffix to `_jobs_table.html`'s forms. The
upload flow's client-side redirect (`user_dashboard.html`'s upload JS,
which navigates on its own after the XHR completes rather than
following the server's actual redirect target) got the equivalent fix -
`window.location.search` appended - though with no "still has rows"
check, since an upload only ever *adds* a job, never removes one a
filter was already matching. Verified by reproducing the user's exact
report: two `slice_failed` jobs, `?status=slice_failed` active - deleting
the first (one still matches) kept the filter on redirect; deleting the
second (now the last match) correctly dropped it.

**"Delete all" bulk actions respect the active filter, not just the
display:** `jobs.delete_all_old_jobs` and `delete_all_users` used to
always operate on the *entire* backlog regardless of what a page
happened to be showing. Once a filter could hide part of that backlog
from view, an unfiltered "delete all" became a real trap - the button's
own confirm() text already said "delete ALL N jobs/users **shown here**"
(true before filters existed, since nothing could hide anything then),
so leaving the underlying action unfiltered would have made that text a
lie the moment someone actually used a filter. Both now take the same
filter kwargs as the read side and only touch what's actually displayed.

**Indexes (schema 6.3.0):** `Job.color_name`/`created_at`/`queued_at`/
`finished_at` and `JobEvent.at`/`action` all gained `index=True` -
`_migrate_to_6_3_0` in `db.py` is the migration, since `CREATE INDEX IF
NOT EXISTS` still needs a real migration function even though it doesn't
touch a column: `create_all()` happily builds every index a *new*
database needs from the current model definitions, but (same limitation
it has for columns) never retrofits one onto a table that already
exists. `User`/`Admin`/`Color` were deliberately left unindexed - a
realistic deployment's users/colors lists stay small for years, and nothing
in the user's own filter description emphasized those tables the way it
did "every job table." A genuinely fresh database (the `create_all()` path) and
a simulated pre-6.3.0 one (dropping the six indexes and rolling
`schemaversion` back, to force the actual migration path to run) both
produce the identical final index set, and running `init_db()` a second
time changes nothing (`CREATE INDEX IF NOT EXISTS` is idempotent by
construction).

On a real seeded database (several users, jobs
across every status/color/duration/date combination, and a mix of job
and account-lifecycle log events), every one of the six filtered
pages - substring, color (including the "no color set" sentinel), status,
duration range, date range, and submitter - independently narrows
the result to exactly the expected rows, not just returning a 200.

**The user-facing dashboard table got a real "Date" column too**, its
own dedicated column rather than buried inline. Before this, the
only date/time ever actually shown on that table was `queued_at`, buried
inline in the Details column's prose for a queued/approved row only
(`"position N in queue - queued <timestamp>, waiting <duration>"`) -
every other status showed no date at all. Unlike the admin queue/
finished-jobs views (each scoped to one status subset, so a single
"Queued"/"Finished" column heading always applies to every row), this
table mixes every status a job can ever be in at once, so a bare "Date"
heading needs a per-row label to say what it's actually showing:
`created_at` ("uploaded", for submitted/sliced/slice_failed - the one
timestamp that's never null, since these predate ever being queued),
`queued_at` ("queued", for queued/approved/printing), or `finished_at`
("finished", for rejected/done/failed/expired) - the same three columns
`filters.apply_job_filters` already understands (see above), just always
shown here per-row instead of picked one-at-a-time by view. The raw
`queued_at` stamp is gone from the Details column now that it lives in
its own; the computed "waiting `<duration>`" text stays there, since
that's a derived duration, not the stamp itself. Verified against a real
seeded job in each of the nine statuses: every row showed the correct
label and timestamp for its own status, and the queued/approved Details
text no longer repeated it.

### Filament color selection, and a best-effort low-inventory notice

Admins manage a color list (`/admin/colors` -
add/remove, set rolls and grams on hand, enable/disable which ones
users can currently pick from), a user picks exactly one color per job
at upload time from whatever's currently enabled (or "Any available,"
so an admin doesn't have to change filament for them) and can change it
later from the job's edit page, and an admin sees a clear notice when a
job's own recorded filament use exceeds what's tracked as available for
its color. Explicitly **best effort**, stated in the UI itself (the
colors page, the upload form) not just here: the printer has no way to
report what's actually loaded or how much is left, so the whole
low-inventory check is only ever as fresh as the last time an admin
updated it by hand.

Before building any of it, investigated whether "how much filament will
this use" was even answerable at all - real test slice,
not assumed: OrcaSlicer's gcode already carries `; filament used [g] =
5.67`-style comments, but the sliced `.makerbot`'s own `meta.json`
(mbotmake's real output, the same file `read_makerbot_duration_s`
already reads `duration_s` from) carries the identical number as
`extrusion_mass_g` - no pipeline changes needed at all, just a new
`storage.read_makerbot_filament_g` parallel to the existing duration
reader. `jobs.slice_and_update` (and `reprint_job`, which copies an
already-sliced `.makerbot` byte-for-byte) sets `Job.filament_grams` from
it the same moment `duration_estimate_s` gets set.

`Job.color_name` is a plain string snapshot - **not** a foreign key to
the new `Color` table. An admin renaming or removing a color later must
never silently change what an already-submitted job says it was printed
in; that job's own history is whatever was actually selected, at the
time it was selected, full stop. The tradeoff this accepts: once a
color is deleted, there's no live row left to check a job's usage
against any more.

**Real bug, caught by the user immediately after uploading a job with
"Any available" selected: the required-filament figure itself was
disappearing, not just the inventory comparison.** `jobs.filament_status`
originally returned `None` outright - hiding the *entire* result,
required amount included - the moment there was no specific color with
a tracked gram total to compare against (no color selected, that color
since deleted, or an admin simply never entered a gram total for it).
That conflated two genuinely different things: the required amount
(known the instant slicing succeeds, exactly like the duration estimate
that kept showing fine right alongside it) needs neither a color nor
any inventory data at all; only the *comparison* against how much is on
hand does. Fixed: `filament_status` now returns `{required_g,
available_g, enough}` in every case where the job's actually been
sliced, with `available_g`/`enough` staying `None` (not the whole
result) whenever there's nothing to compare against - "unknown," not
"not enough." Every caller checking `.enough` had to change from `not
X.enough` to `X.enough == false` accordingly, since `not None` is `True`
in both Python and Jinja - the original check would have shown the
"not enough" warning for precisely the "nothing to compare" case this
fix exists for, the moment the required amount started rendering there
too. All four real cases (no color, an
untracked color, a tracked-but-short color, a tracked-and-sufficient
one) land on exactly `None`/`None`/`False`/`True`, both from the function
directly and in the rendered page over real HTTP.

Changing a job's color (`POST /jobs/{id}/color`, reachable from the
edit page) is deliberately a separate, lightweight route from
`/reslice`, not one more field bundled into that same form - color has
zero effect on the actual sliced geometry, so routing a pure color
change through a full OrcaSlicer+mbotmake re-slice would be pure wasted
CPU/memory on a Pi for something that changes nothing about the print
itself. `makerbot_path`/`filament_grams` are
provably untouched by a color-only change (identical values before and
after) - this path never re-slices.

A color's full add/
update/delete lifecycle works from the admin page; the user-facing dropdown
reflects only currently-enabled colors; a real upload with a
color selected lands `filament_grams` at the exact value the real
`.makerbot`'s `meta.json` reports; the low-filament notice
renders on the admin dashboard once a color's tracked amount is set
below what a real job needs; and, after deleting that color outright,
the job's `color_name` still reads correctly while
`jobs.filament_status` cleanly returns `None` for it rather than
erroring.

### Full editing for a queued/approved job, not just color

A real course-correction, not the original design: the first version of
"can a queued job's color be changed" reused `job_edit.html` but
deliberately scoped it to color only for anything past draft status,
reasoning that resize/rotate/supports all genuinely require a re-slice
and a queued job shouldn't need one. That scoping was wrong: editing
should offer the same full capability both before and after queuing -
it was this project's own unstated assumption, not a decision that had
actually been made.

Reopening full editing for an already-queued job raises two real
questions this project's own to-do list had already flagged as open
(the "does editing an active job re-slice in place, or count as a new
submission" question), and both are answered explicitly here rather
than left to guesswork:

- **While it's mid-reslice** (a real background operation - can take
  minutes, same as a draft's own first slice), the job is pulled out of
  admin view/action entirely, not left approvable/releasable. Achieved
  for free, no new status value needed: `jobs.start_reslice` puts a
  queued/approved job into the exact same `'submitted'` status a brand
  new upload already sits in while its first slice runs - not in
  `models.QUEUE_STATUSES`, so `active_jobs()` (the admin dashboard's own
  query) already excludes it automatically. It genuinely can never be
  safe to let an admin release a file that's still being written to the
  same path a background task is writing it to.
- **On success, it rejoins the queue with a fresh `queued_at`** - any
  edit sends it to the back of the line, the same as a genuinely new
  submission, not the position it already held.

Mechanically: `start_reslice` now accepts `queued`/`approved` as valid
starting statuses too (alongside the existing `sliced`/`slice_failed`),
and when it's one of those, moves the job's files from `queue/` back to
`scratch/` first - the mirror image of what `submit_draft` does going
the other way - before doing anything else, so every step downstream of
that point can treat every starting status identically. It returns
`(stl_path, was_queued)` rather than just `stl_path`, since by the time
the background `slice_and_update` task actually runs, `job.status` has
already been flipped to `'submitted'` and there's no way to recover
"was this queued a moment ago" from the job itself any more - `was_queued`
has to be threaded through explicitly (as `resubmit_to_queue`) from
`routers/user.py`'s `reslice()` route into that task's own arguments.

On success, `slice_and_update` checks `resubmit_to_queue`: if set, it
moves the freshly-sliced files `scratch/` -> `queue/` inline (right
there, not via a separate call to `submit_draft`) and sets
`status = queued`, `queued_at = now()` - never back to `approved`, even
if that's what it was a moment ago, since a materially different file
hasn't been re-reviewed by anyone yet. If it's *not* set (an ordinary
draft re-slice), behavior is completely unchanged: lands on `sliced`,
waiting for the existing manual "Submit to queue" button. On failure,
also unchanged either way: `slice_failed`, a draft, invisible to admins
until fixed and resubmitted - for the queued case specifically, this
means the job genuinely and correctly gives up its claim on a print
slot until it can actually produce a valid file again, not a bug: an
unprintable file has no business still holding a place in line.

`job_edit.html` itself no longer branches on draft-vs-queued at all -
the full settings form, 3D preview, and gizmo editor render identically
regardless, exactly matching "the edit before queuing." The dashboard's
existing "Edit" link now sits alongside a new "Change color" link -
same page, same route, just anchored straight to its `#color` section
(a plain HTML fragment, no new backend route) for anyone who only wants
that without scrolling past the full settings form.

Against the real slicing pipeline, not stubbed: a real re-slice at 150%
scale immediately pulls the job off the admin dashboard while its files
move to `scratch/`; once the real background slice completes, status
returns to `queued`, files land back in `queue/`, `scale_factor` is
actually applied (`1.5`), `queued_at` is strictly later than the
original, the job reappears on the admin dashboard, and the full audit
trail (`submitted` -> `sliced` -> `queued` -> `reslice_started` ->
`sliced` -> `queued`) is exactly right. The failure path (a
deterministic, instant slice failure) correctly
lands on `slice_failed` with the job still gone from the admin
dashboard, and the new "Change color" link renders with the
correct `#color`-anchored `href`.

### Self-service help pages

Two separate routes, not one page that shows different content by
role: a shared `/help` (`routers/help.py`, template `help.html`),
reachable with or without a login, covering registration/login,
submitting a job (uploads, supports/style, color, scale/rotate), job
statuses, editing/restoring/reprinting a job, and account settings; and
a separate admin-only `/admin/help` (`routers/admin.py`, template
`admin_help.html`, gated by `require_admin` like every other admin
page) covering reviewing/approving/rejecting/releasing, printer
pairing, users/admins/colors, and site settings/history/backups. Every
user-facing page links to `/help` (deep-linked to the section actually
relevant to it - e.g. the job-edit page links to `#submitting` and
`#statuses`); every admin page links to `/admin/help`.

**Never one route branching on which session-derived role happens to
be present.** This app's session is one shared browser cookie holding
`user_id`/`admin_id` independently - both can be valid at once in the
same browser (an admin session in one tab, a user session in another),
which every other page already handles correctly by requiring exactly
one role (`require_user` or `require_admin`). A help page's content
depends only on which of those two routes was requested and that
route's own real, DB-backed role check - never on inspecting more than
one optional session-derived dependency and picking whichever is
truthy, which is the one thing this needs to never do again.

### System performance dashboard

`/admin/system` - live CPU, memory, and network activity on the Pi
itself, refreshing every couple seconds: an `htop`-style "top" section
(per-core CPU bars, memory/swap/disk bars, load average, uptime, task
counts, SoC temperature) above a set of history graphs in the style of
a desktop system monitor's own Resources view (per-core CPU lines,
memory & swap, network received/sent) - the last 5 minutes at a
glance, not just the instant a page happened to load.

**Straight from `/proc` and sysfs, not a `psutil` dependency
(`sysmetrics.py`).** Everything this needs - per-core CPU times,
memory, load average, network byte counters, process counts, uptime -
is already exposed there in a few lines of parsing each;
`shutil.disk_usage` (standard library) covers disk space. A real
dependency for something this small would need its own cross-compiled
wheels staged through `deploy/fetch_bundle_assets.sh` (see "Deployment:
zero internet access" above) for no real gain over reading the same
kernel interfaces `psutil` itself reads internally - the same
minimal-real-dependency precedent as calling `bcrypt` directly instead
of through `passlib`, or this project's own from-scratch OBJ/STL
parsing instead of a mesh library.

**A background daemon thread, not computed per-request
(`sysmetrics.start_metrics_sampler()`, started once from `main.py`'s
startup handler - the same shape as `jobs.start_auto_finish_poller()`).**
Samples every `SAMPLE_INTERVAL_S` (2s) into a bounded in-memory deque
(`HISTORY_LENGTH` = 150, five minutes of history) independent of
whether anyone's actually looking at the dashboard - the history graphs
already have real recent data the moment an admin opens the page,
rather than starting from blank and building up only from page-load
onward. CPU% and network rates are only meaningful as a delta between
two reads, so the very first sample after a restart reports zeros
rather than a nonsensical since-boot average; `load average`/`uptime`/
`disk usage`/`process counts`/`temperature` don't need a delta the way
those two do, so `sysmetrics.snapshot()` computes them fresh on every
request instead of only on the sampler's own cadence.

**Charts are plain server-rendered SVG, no charting library
(`sysmetrics.svg_polyline_points`, a Jinja global).** One `<polyline>`
per series (one per CPU core, plus memory/swap/network's two
directions), points computed directly from each series' own values -
oldest sample first so the line reads left-to-right as a timeline,
newest at the right edge, matching the convention every real system
monitor uses. `_system_metrics.html` re-renders the whole fragment via
htmx every `SAMPLE_INTERVAL_S`, matching the sampler's own cadence
exactly - a faster poll would just re-render identical numbers for
nothing. Unlike `_printer_status.html`/`_print_progress.html`'s
self-terminating polling, this never stops on its own - there's no
"finished" state for a live system dashboard, just however long the
page stays open.

**A fixed, theme-independent categorical palette
(`--chart-1`..`--chart-8` in `base.html`)**, reused across all three
charts (core 0/received get `--chart-1`, core 1/swap/sent get
`--chart-2`, and so on) rather than each theme's own accent color:
these identify *which series is which* on one chart, not a brand
color, and a viewer comparing this dashboard against itself over time
benefits more from "core 2 is always orange" than from that shifting
with whatever theme happens to be active.

Disk usage shows the OS drive (`/`) and, only when it's a genuinely
different device (`st_dev` compared directly, not assumed from the
path alone), the app's own `DATA_DIR` - showing the same numbers twice
under both labels in a dev setup (single disk, no `QUEUE3D_DATA_DIR`
set) would be clutter, not information.

**A dedicated "Disk space" section (`sysmetrics.disk_mounts()`) covers
all four mountpoints a real deployment actually has, always, unlike
the quick two-gauge glance above.** The OS drive, the app's own data
drive, and both rotating backup drives (`backup.backup_targets()`'s
`a`/`b`, the same two USB targets `backup.py` itself writes to) each
get their own bar and percentage - deliberately not collapsed by
"is this actually a different device" the way the top section's single
Data gauge is, since a real deployment has four physically separate
drives and this section exists specifically to watch all four at
once. A backup drive's own directory may not exist yet (nothing's
been backed up there, or - on the real device - it's unplugged) -
shown as a clear "not available" line for that one mountpoint rather
than the whole section failing.

**Periodic disk-space alerts, not just a page an admin has to go
check.** `sysmetrics.low_disk_mounts()` (90% used or more, reusing
`disk_mounts()` above) is the one shared check behind two separate
surfaces, so a low mountpoint is never only discoverable by whoever
happens to be looking at `/admin/system` at the right moment:

- **`jobs.start_disk_space_poller()`** - a background daemon thread
  (started once from `main.py`'s startup handler, the same shape as
  `start_auto_finish_poller`), checking every 5 minutes and logging a
  `"system"`-actor `low_disk_space` activity-log entry the moment a
  mountpoint crosses the threshold. Edge-triggered per mountpoint
  (`jobs._disk_space_logged`, the same shape as
  `_log_untracked_print_once`'s own set) - one entry when a mountpoint
  first goes low, silence on every later tick while it's still low, and
  a fresh entry if it clears and fills up again later. A permanent
  record even if nobody's watching the dashboard at all that day.
- **The admin dashboard's own live banner** (`routers/admin.py`'s
  `_dashboard_context`) - the same `low_disk_mounts()` call, computed
  fresh on every dashboard load, so whoever's actually looking at the
  dashboard right now sees it immediately rather than needing to go
  read the activity log.

Deliberately checks all four `disk_mounts()` entries, not just the two
the original to-do item named (the OS disk and the backup drives) - the
data drive matters just as much for "the queue can't accept new
uploads," the other half of what this exists to prevent.

## 3D preview

Two different views, both in `static/preview.js` (Three.js, vendored
locally - see the deployment section above on why):

- **Pre-submission** (on the upload form): renders a chosen file entirely
  client-side - parsed straight from the browser's `File` object via
  `FileReader`, no server round-trip - on a grid sized to the printer's
  real build plate, with orbit/zoom. Flags a model that exceeds the build
  volume. Since nothing has been sliced yet, there's no supports or
  duration estimate to show here.
- **Job preview** (`/jobs/{id}/preview`, a "View 3D" link on both the
  user's and the admin's job list): the same viewer, but loading the
  already-sliced job's model from the server
  (`GET /jobs/{id}/model.stl`), plus generated support material overlaid
  as orange line segments if the job was sliced with supports enabled
  (`GET /jobs/{id}/supports.json`). Both endpoints check that the
  requester is either the job's owner or an admin (`routers/jobs.py`);
  anyone else is redirected to log in, whether or not the job exists.

Enabling supports is a checkbox on the upload form, threaded through
`pipeline.run_slice()` into an `enable_support` override on the OrcaSlicer
profile for that one job (`slicing/stl_to_3mf.build_3mf`'s `overrides`
param) - it doesn't touch the shared default profile. A support style
dropdown (`routers/user.py`'s `SUPPORT_STYLES` - Automatic/Grid/Snug/
Organic/Tree-hybrid/Tree-slim, matching OrcaSlicer's own `support_style`
values) goes along with it.

**Support style is pickier than it looks - read this before changing
either list.** OrcaSlicer silently ignores a `support_style` that isn't
compatible with the currently-active `support_type` (our profile defaults
to `tree(auto)`), rather than erroring - so picking a style has to co-set
the type, or the choice does nothing and nobody's told. `slicing/slice.py`'s
`SUPPORT_STYLE_TYPE` maps each style to the type it actually needs; every
entry in both that mapping and `SUPPORT_STYLES` is established by slicing
`models/overhang_test.stl` and diffing the real gcode output, not guessed.
One entry is deliberately *not* offered: "organic" is PrusaSlicer's name
for the plain tree-support algorithm itself (not a further variant
alongside hybrid/slim), so under `tree(auto)` with no other style set it
correctly matches "Automatic" - that's the right answer once you know what
"organic" means here, not a sign it's broken.

**Where the support geometry actually comes from:** the final `.makerbot`
file has no concept of "this move was a support" - `mbotmake`'s conversion
collapses every move into an undifferentiated command (see
`slicing/mbotmake/mbotmake`). OrcaSlicer's *intermediate gcode* does mark
feature types with `;TYPE:X` comments, though, including `;TYPE:Support`
and `;TYPE:Support interface`, shown by slicing
`slicing/models/overhang_test.stl`, a shape deliberately designed to need
support. `slice.py --gcode-out` preserves that gcode (normally thrown
away once converted), and `app/supports.py` parses it for support-tagged
extrusion moves into a simplified list of line segments - deliberately not
a faithful toolpath reproduction or a per-layer scrub control (see
README.md's To do list for why that's out of scope for now).

Downsampling for that has to happen **by whole layer, never by individual
segment** - an earlier version sampled every Nth segment out of one flat
chronological list spanning the whole print, which for a support-dense
model produces isolated, disconnected fragments scattered across many
unrelated layers: each one too short to read as a line at normal zoom
(renders as a dot), with no visual relationship to its neighbors - a real
bug, isolated dots with no visual connection to the actual support
structure. `supports.py` now groups by layer
(Z) first and drops whole layers, never partial ones.

**Render every real layer whenever it fits the budget - don't thin
pre-emptively.** A second real bug, on a genuinely complex model (a
detailed 262k-triangle ship hull): the layer-selection logic started by
thinning to a target count *before* even checking whether the full set
would fit, so it stayed artificially sparse even when there was budget to
spare. Two real consequences against that model:
skipped layers can jump between two entirely different, unrelated support
towers (a detailed model has many separate overhangs, each with its own
column near the bed, converging higher up - centroid position jumped
30-45mm between "adjacent" kept layers before the fix), and rendering as
thin lines rather than solid tubes made even correctly-placed supports
look like a scatter of dots rather than material (not
a data problem: PrusaSlicer's organic supports really are
individual rings stacked on each other, but its *rendering* shows their
sides as gap-free). Fixed by rendering tubes (`preview.js`'s
`SUPPORT_TUBE_RADIUS`, InstancedMesh so it stays cheap per-instance) sized
comparably to a real layer height, and by fixing `supports.py` to try
every real layer first, only thinning via `MAX_SEGMENTS` as a last resort
for a pathological case - this model's real 310 layers (0.2mm
apart) all fit comfortably under it. Worth watching on lower-power
hardware: full density here means several million triangles just for
supports on a model this complex.

**A third, more fundamental bug turned up after both of those were fixed:
OrcaSlicer was silently rotating the model during slicing.** The model and
its own generated supports still looked perfectly aligned in isolation, but
disagreed with `preview.js`'s render of the raw uploaded STL - a rotation
mismatch, not the translation/rendering issues above (visible as the model
and its supports pointing in visibly different headings in the live
preview). Root cause: OrcaSlicer's CLI defaults `--arrange` and `--orient`
to "auto" unless told otherwise, and reoriented the single object on the
plate during `--slice` even though nothing asked it to - shown by
comparing the raw STL's own bounding box (198mm x 37mm, a long thin hull)
against the sliced gcode's (came out ~147mm x ~148mm, nearly square - only
rotation does that, translation can't). Fixed in `slicing/slice.py` by
passing `--arrange 0 --orient 0` explicitly: we already center the model
onto the bed ourselves (`stl_to_3mf.center_vertices`) and every profile
here is one plate/one object, so auto-arrange/orient never had anything
useful to do. **Lesson for next time a "generated alongside the model"
artifact needs verifying: checking it against the model pulled from the
*same* output only proves internal self-consistency, not correctness -**
both were produced by whatever transform OrcaSlicer chose, so of course
they agreed with each other. The only check that catches a systematic
transform bug is comparing against an independent third source (here: the
original STL's own dimensions) directly.

### A real bug found by the user: zooming out (or in) far enough hid the model entirely

**Orbit worked fine; only zoom showed the symptom - a real clue, not a
coincidence.** `renderGeometry()`'s own camera framing scales
`camera.near`/`camera.far` to each model's radius (needed so a tiny
calibration cube and a bed-filling model both start in frame - a fixed
far plane would clip a large model, a fixed near plane would swallow a
small one - see the comment right above it), but `OrbitControls`' own
zoom distance was never bounded to match. Its defaults (`minDistance`
`0`, `maxDistance` `Infinity`) let the camera dolly straight past
either clipping plane on a big-enough scroll/pinch - orbiting doesn't
change distance at all, so it was never affected, which is exactly why
turning kept working while zooming made the model vanish. `git blame`
shows this as a genuine pre-existing bug from the original centroid-fix
commit (`3592f35`), not a regression from anything built this session.

First fix (`controls.minDistance`/`maxDistance` scaled to the same
`radius` `near`/`far` already use) turned out to be real but
**incomplete** - a follow-up screenshot (one mouse-wheel
click zoomed in enough to fill the entire frame with a single flat
close-up surface, camera essentially jammed against the model) didn't
match "unbounded zoom eventually clips," it matched "one click jumped
almost instantly to the closest point allowed." That pointed at the
zoom *step* itself, not just the missing bounds.

**The actual root cause, found by reading `OrbitControls.js`'s real
dolly math rather than guessing again:** `getZoomScale()` computes
`normalized_delta = |delta| / (100 * (window.devicePixelRatio | 0))`.
`x | 0` truncates toward zero - so any `devicePixelRatio` below `1` (a
browser zoomed under 100%, some display-scaling/remote-desktop setups)
collapses the denominator to literal `0`, dividing by zero, giving
`Infinity`, which collapses `Math.pow(0.95, Infinity)` to `0` - the
zoom scale for *every* wheel event, not just large ones. One click was
enough to send the camera essentially straight to whichever bound
(`minDistance` or `maxDistance`, depending on scroll direction) was in
place, rather than the intended gradual ~5%-per-click step.

Patched the one line (`Math.max(window.devicePixelRatio, 1)` instead of
the truncating `| 0`) directly in the vendored `OrbitControls.js` -
consistent with this project's existing precedent of patching a
vendored dependency in place when a real bug surfaces (see the vendored
`mbotmake` bugfix) - since this file will never receive upstream
updates anyway and the fix is minimal, well-understood, and doesn't
change behavior for `devicePixelRatio >= 1` (the overwhelming common
case). The `minDistance`/`maxDistance` bounds from the first fix stayed
in place too, as a legitimate safety net independent of this root
cause.

**A real regression is
worth a real test, not a second guess:** a throwaway Playwright
install (never the project's own venv - cleaned up after, including
the browser cache), with `device_scale_factor=0.75` specifically to
reproduce the exact failure condition
(`page.evaluate("window.devicePixelRatio")` reads back
`0.75`), driving a real page through the exact upload-preview code path
(`previewFile` → `showModel` → `renderGeometry`, the same camera setup
every viewer in this app shares) and a real simulated mouse-wheel
click. With the patch, a single click produces a small, gradual
zoom, exactly as intended. With the original unpatched line (reverted
in this isolated copy only, to close the loop on the diagnosis itself),
one click sends the camera rocketing to the opposite extreme instead
(the cube shrinks from filling the frame to a tiny distant speck) -
the same underlying collapse-to-zero bug, manifesting as a jump to
whichever bound the scroll direction pointed at, matching both the
original report (zooming either direction made the model
disappear) and this exact screenshot (one click, jammed up against the
model) precisely.

**Even after that fix was genuinely pushed, the identical broken
behavior kept recurring - a third real report, not the same one
repeated.** Turned out the fix was correct both times; the browser was
silently serving the *pre-fix* `OrbitControls.js` from its own cache the
whole time, never even asking the server. `StaticFiles` sends no
`Cache-Control` header at all by default, so browsers fall back to
heuristic caching - especially aggressive for ES module imports like
this one - with nothing forcing a revalidation on each load. A
`@app.middleware("http")` in `main.py` now sets `Cache-Control: no-cache`
on every `/static/` response - forces a round-trip to check with the
server on every load, but doesn't disable caching or force a full
re-download: `StaticFiles` already sends a real content-based `ETag`,
so an unchanged file still comes back as a fast `304` either way.
A fresh request carries the header, and a
conditional request with a matching `ETag` still correctly returns
`304`, not a full body. **A real-browser retest is
what actually established the zoom fix itself was right all along** -
this caching fix exists so that verification loop can't cost this much
back-and-forth again for any future change to a vendored/static asset.

## Security checks (CI)

`.github/workflows/security.yml` runs on every push and pull request -
automatic, per the README's To do list, rather than relying on remembering
to check by hand. Three independent jobs, each answering a different
question:

- **`dependency-audit`** (`pip-audit -r app/requirements.txt`) - does
  anything the app depends on have a known CVE. Run locally first before
  writing the gate: clean, no known vulnerabilities, at the time this was
  added.
- **`static-analysis`** (`bandit -r app slicing test-print -ll`) - does the
  code itself do anything bandit flags as risky. `-ll` fails the build on
  medium/high severity only; low-severity informational findings (mostly
  "you imported subprocess" - true, and necessary, since this app shells
  out to OrcaSlicer/mbotmake by design) still print in the log but don't
  block anything.
- **`secret-scan`** (`gitleaks`, full history via `fetch-depth: 0`) - did a
  credential/token/key almost get committed. This repo also has GitHub's
  own native secret scanning enabled already (a free default for a public
  repo) - gitleaks here makes the same check an explicit, visible part of
  the pipeline itself, not just a separate alert somewhere else.

**Known, reviewed findings are suppressed inline, not globally, and only
the specific ones actually reviewed:** two `urllib.request.urlopen()`
calls (`app/printer.py`, `test-print/pairing.py`) trip bandit's B310
check, which generically flags urlopen as an SSRF-style risk - a
reasonable default, but a false positive here specifically, since `host`
in both cases is always the printer's own LAN address from local
config (an admin-configured setting, `Settings.printer_host`), never
web request input. Marked
`# nosec B310` right at each call, with a comment explaining why - not a
blanket exemption for B310 everywhere, so a *new* urlopen call elsewhere
in the codebase still fails the build until it's reviewed the same way.

`.github/dependabot.yml` complements the audit job: `pip-audit` catches a
*known* vulnerability on every push; Dependabot proactively opens a PR to
bump a dependency (the pip ones in `app/requirements.txt`, and the GitHub
Actions themselves, e.g. `actions/checkout`) on a weekly schedule, before
a scan even has to catch one.

## Feedback and the support bundle

**Why this exists:** a free-text support/bug-report channel, from either
account type, reachable from every page's own nav (`/feedback` for a
user, `/admin/feedback` for an admin - two separate routes/templates,
not one shared route detecting role from the session, the same reasoning
`routers/help.py`'s own docstring already explains at length for this
app). A "decent size" `<textarea>` (this app's first - every other free-
text field until now has been a single-line `<input>`) for what happened,
an optional dropdown of the submitter's own recent jobs ("if applicable"
- plenty of real feedback, a login problem or a UI complaint, has no
specific job behind it at all) for precisely which model/job it's about,
and an optional `<input type="datetime-local">` for approximately when.
Every submission also writes a matching activity-log entry
(`action="feedback_submitted"`) - the same "all actions should be
captured" reasoning every other account/job action already logs one for.

**Folded straight into the downloadable support bundle - the real
motivation for building this at all.** This deployment has zero internet
access (see "Deployment: zero internet access" above), so there's never
been a way to relay a live issue back for help the normal way; an admin
generating a `.tar.gz` on the spot and handing it off physically has been
the only channel, and diagnosing a real bug has repeatedly depended on
having the actual model file in hand (the fighter jet, Flexi_Seal, and
Christmas tree investigations, among others - see support_bundle.py's
own docstring). Feedback closes the other half of that gap: now the
*context* around a problem (what the submitter was doing, roughly when,
in their own words) travels in the same bundle as the file, instead of
being a separate conversation an admin has to remember and reconstruct
by hand later. `support_bundle.build_support_bundle` adds one new
`feedback.txt` (every report, most recent first, in one block each -
kept separate from `activity_log.txt` rather than folded into its
one-line-per-event format, since a report's own description can run to
many lines) and extends the existing `models/` folder to include the
model file for any job a feedback report references, not just one that
recorded its own slice error - a report can be about anything, not only
a failed slice. The two inclusion reasons are merged into one set before
writing the tarball, so a job matching both (a real, common case:
someone reports exactly the failure the error column already recorded)
never ends up duplicated. Verified directly: a job with no slice error
at all, referenced only by a feedback report, showed up in the
downloaded bundle's `models/` folder alongside every job that qualified
the older way.

**The job dropdown shows each job's number** (`#14 planeTRJ.stl
(failed, ...)`), so duplicate uploads of the same file can be told
apart. **"When did this happen" can't be in the future** - the input's
`max` is the current time in the display timezone, and the server
rejects a later one too. A real report came in with a time nine days
after it was submitted.

**The bundle includes the service journal** (`journal.txt`, the last 14
days of `queue3d` and its backup/cleanup timers): the app's own output
and tracebacks, which the database doesn't record.
`deploy/remote_install.sh` adds the `queue3d` user to the
`systemd-journal` group so it can read it; if it can't, `journal.txt`
says why instead.

It ends with every boot on record and the kernel's warnings. The manifest
lists each point where the clock went backwards.

**`job_id` is a real FK, but `job_filename` is also snapshotted alongside
it at submission time** - the same "stay readable even if the thing it
points at is ever gone" reasoning `Job.reviewed_by_name` already
established for a reviewing admin's own username. A user submitting
feedback can only reference one of their *own* jobs (checked server-side,
not just hidden from the dropdown - confirmed live: referencing another
account's job id directly is rejected outright); an admin can reference
any job, since admins already have full visibility across every user's
submissions.

**Schema 8.2.0 - a purely new table (`models.Feedback`), no existing one
touched**, so unlike most entries in `db.py`'s `MIGRATIONS` dict this one
needed no migration function at all - `create_all()` already creates any
missing table from scratch, the same reasoning schema 6.2.0's own
migration function never had to cover the new `Color` table it shipped
alongside. `VERSION` still bumped regardless - a schema change (a new
table counts) always needs one, whether or not it happens to need a real
`ALTER TABLE` too.

## Layout

- `main.py` - app setup: session middleware, static files, the
  `AuthRedirect` -> real HTTP redirect exception handler, router mounting,
  and closing the printer's persistent connection on shutdown (see
  "Persistent printer connection" above).
- `templates_env.py` - the one shared `Jinja2Templates` instance every
  router renders through (rather than each router making its own, as
  before), so a Jinja global set once - `APP_VERSION`, read from the
  `VERSION` file - reaches every template. Every page extends
  `templates/base.html`, which is what actually prints the footer.
- `models.py` - `User`, `Admin`, `Job` (with `JobStatus`), `BackupRecord`
  tables (SQLModel).
- `db.py` - SQLite engine/session (one file, no separate DB server - this
  runs on one Pi next to one printer), plus `init_db()`'s own small
  migration mechanism - see "Database migrations" above.
- `storage.py` - the scratch/queue/archive directory layout and file-moving
  helpers (including moving a draft's files, not just a queued job's -
  see "Drafts and expiry" above), plus reading a `.makerbot`'s slice-time
  duration estimate back out of its `meta.json`.
- `pipeline.py` - calls `../slicing/slice.py` as a subprocess (deliberately
  not imported - see the module docstring for why) to turn an uploaded STL
  into a `.makerbot`, optionally with supports enabled and the intermediate
  gcode preserved for `supports.py`.
- `supports.py` - parses that gcode into the simplified support-material
  line segments shown in the 3D preview (see "3D preview" above).
- `jobs.py` - queries (`jobs_for_user`, `active_jobs`, `finished_jobs`,
  `queue_position`, `job_events`, `all_events`) and the actual
  state-transition logic
  (`approve`/`reject`/`release`/`mark_finished`/`submit_draft`/
  `start_reslice`), kept out of the routers so it's independently
  testable. Also `slice_and_update`, run as a background task by
  `routers/user.py`'s `upload()` and `reslice()` so neither request
  blocks on slicing - see "Upload and slicing progress" above - and
  `log_event`, the one function that writes to the audit log
  (`models.JobEvent`), called by every state-transition function here plus
  `routers/user.py`'s `upload()` and `cleanup_drafts.py` - see "Browsing
  finished jobs, and the audit log" above.
- `cleanup_drafts.py` - expires abandoned drafts past the admin-configured
  age threshold; see "Drafts and expiry" above. Same run-from-cron
  pattern as `backup.py` below.
- `printer.py` - the printer's network protocol client (vendored from
  `../test-print/`, see its docstring for why not imported),
  `_PersistentConnection` (see "Persistent printer connection" above),
  and `send_print_job()`, the real hardware call behind `jobs.release()`.
- `pair_printer.py` - CLI for the printer pairing step - see "Persistent
  printer connection" above for why this isn't actually one-time-ever.
- `auth.py` - hashing (bcrypt, called directly - see note below) and the
  `require_user`/`require_admin` FastAPI dependencies that redirect to
  the right login page when not authenticated.
- `routers/user.py` - signup/login/logout/dashboard/upload, plus a
  draft's own edit page and actions (`GET /jobs/{id}/edit`,
  `POST /jobs/{id}/reslice`, `POST /jobs/{id}/submit`) - user-only, so
  they live here rather than in `routers/jobs.py` even though they share
  that URL prefix.
- `routers/admin.py` - login/logout/dashboard (the queue view), the
  approve/reject/release/mark_done/mark_failed actions, user account
  management (`/admin/users`), settings (`/admin/settings` - currently
  just `Settings.draft_expiry_days`), the finished-jobs view
  (`/admin/jobs/finished`), and the two log views - the global activity
  log (`/admin/log`) and one job's own (`/admin/jobs/{id}/log`).
- `routers/jobs.py` - serves a job's model/supports and the 3D preview
  page, usable by either the job's owner or any admin (not role-specific
  like the two routers above).
- `feedback.py` - the shared feedback logic (`create_feedback`,
  `list_feedback`, the datetime-local parser) used by both routers'
  `/feedback` and `/admin/feedback` routes - see "Feedback and the
  support bundle" above.
- `create_admin.py` - CLI to provision an admin account.
- `templates/`, `static/htmx.min.js`, `static/vendor/three/` - htmx and
  Three.js are both vendored locally rather than loaded from a CDN, since
  this may run on a network that restricts external domains and the whole
  point is it works reliably on the LAN.

## Note: bcrypt directly, not passlib

`passlib` (unmaintained since 2020) ships a self-test for an old bcrypt
wraparound bug that hashes a >72-byte string to detect it - current
`bcrypt` releases (>=4.1) now raise `ValueError` on inputs over 72 bytes
instead of silently truncating, which crashes that self-test on first use.
Calling `bcrypt.hashpw`/`bcrypt.checkpw` directly (see `auth.py`) sidesteps
the dead wrapper entirely - our secrets (PINs, passwords) are always well
under 72 bytes anyway, so there's no capability lost.
