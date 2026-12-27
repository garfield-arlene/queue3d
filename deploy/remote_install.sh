#!/bin/bash
# Runs ON the Pi (invoked by deploy.sh over SSH, via sudo - never run this
# by hand unless you're deliberately re-running just the install step).
# Everything here is idempotent: safe to run on a bare filesystem (fresh
# install) or a hundred times against an already-running service (upgrade)
# - the whole point, since the same script has to cover both per the
# deployment requirement ("install if not already; upgrade if already
# installed"). Every *application* dependency (Python packages,
# OrcaSlicer) always comes from what's already been bundled alongside this
# script, never the network - the real deployment site never has internet
# at all. A plain OS package (nginx) is the one exception: it gets
# apt-installed here too, on demand, since it only ever needs internet
# once (during initial setup) - see below. (openssl used to be in this
# same list, for generating a self-signed TLS cert - no longer needed at
# all now that a real certificate is transferred in instead - see the TLS
# section further down.)
set -euo pipefail

# Pinned explicitly rather than trusting whatever sudo/ssh -t happens to
# inherit - useradd/nginx both live under /usr/sbin, and a real run hit
# "useradd: command not found" despite the binary being present on disk,
# almost certainly because that directory wasn't on PATH in that
# particular invocation. This removes the whole class of problem outright
# rather than depending on the caller's environment being right.
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

APP_DIR=/opt/queue3d
STAGING_DIR=/tmp/queue3d-deploy-staging  # must match deploy.sh's own STAGING_DIR
DATA_MOUNT=/mnt/queue3d-data  # must match queue3d.service's QUEUE3D_DATA_DIR
# Exported for the whole script, not just queue3d.service's own copy of
# this same setting - the pre-upgrade backup step below runs a plain
# `python3 -c` invoking backup.py's own backup_database() directly, and
# needs this in its environment too. Safe against code from before this
# variable existed at all too: an old db.py simply ignores env vars it
# doesn't know about and resolves its hardcoded local path exactly like
# it always did - this only takes effect once the rsync further down has
# actually deployed the new, env-var-aware db.py.
export QUEUE3D_DATA_DIR="$DATA_MOUNT"

if [ "$(id -u)" -ne 0 ]; then
  echo "Must run as root (deploy.sh invokes this via sudo)." >&2
  exit 1
fi

# --clock-offset=N: how many seconds this Pi's clock is behind the
# laptop's, measured by deploy.sh just before running this.
CLOCK_OFFSET=""
for arg in "$@"; do
  case "$arg" in
    --clock-offset=*) CLOCK_OFFSET="${arg#--clock-offset=}" ;;
    *) echo "Unknown argument: $arg" >&2; exit 1 ;;
  esac
done
if [ -n "$CLOCK_OFFSET" ] && ! [[ "$CLOCK_OFFSET" =~ ^-?[0-9]+$ ]]; then
  echo "Invalid --clock-offset: $CLOCK_OFFSET" >&2
  exit 1
fi

# The live database + scratch/queue/archive live on a dedicated external
# drive (see queue3d.service's own RequiresMountsFor/QUEUE3D_DATA_DIR),
# not the SD card - this script itself writes there directly too (the
# one-time migration below), so it needs the same guard db.py enforces at
# app startup: refuse to proceed against an unmounted path rather than
# silently treating an ordinary empty directory on local disk as if it
# were the real drive.
if ! mountpoint -q "$DATA_MOUNT"; then
  echo "$DATA_MOUNT is not currently a mounted filesystem - refusing to" >&2
  echo "continue. Check the live-data USB drive is plugged in and set up" >&2
  echo "in /etc/fstab (see deploy/README.md's storage setup section)." >&2
  exit 1
fi

# nginx/python3-venv are plain OS packages, not application
# dependencies - unlike the Python packages and OrcaSlicer (which must
# stay bundled forever, since the real deployment site never has
# internet at all), these only ever need internet once, right now,
# during this initial setup phase - so it's fine, and more genuinely
# "remote", for this script to just apt-get them itself rather than
# making you SSH in separately first. Every later run at the real
# (offline) deployment site is a no-op here, since by then they're
# already installed - this never reaches the network on an ordinary
# upgrade. (rsync isn't included here even though it's the same kind of
# package - deploy.sh's own rsync calls, from your machine to this Pi,
# have to succeed just to get this script onto the Pi at all, so rsync
# genuinely has to already be present beforehand; nothing later in this
# script can bootstrap it.)
MISSING_PKGS=""
command -v nginx >/dev/null 2>&1 || MISSING_PKGS="$MISSING_PKGS nginx"
dpkg -s python3-venv >/dev/null 2>&1 || MISSING_PKGS="$MISSING_PKGS python3-venv"
if [ -n "$MISSING_PKGS" ]; then
  echo "Installing missing OS packages ($MISSING_PKGS) - needs internet..."
  if ! (DEBIAN_FRONTEND=noninteractive apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y $MISSING_PKGS); then
    echo "" >&2
    echo "Could not install:$MISSING_PKGS - most likely no internet is" >&2
    echo "reachable from the Pi right now. This only needs to succeed once," >&2
    echo "so if this is a genuinely offline deployment, install these" >&2
    echo "manually the next time the Pi has internet:" >&2
    echo "  sudo apt install -y$MISSING_PKGS" >&2
    exit 1
  fi
fi

# Set the clock before anything below uses the date: the pre-upgrade
# backup is named by it, and the oldest of those are deleted by it. A jump
# forward also makes the daily backup and cleanup timers fire at once, in
# the middle of the upgrade, so they're stopped first. The timer step
# further down starts them again; the trap covers a run that fails before
# reaching it.
if [ -n "$CLOCK_OFFSET" ]; then
  if [ "${CLOCK_OFFSET#-}" -gt 2 ]; then
    trap 'systemctl start queue3d-backup.timer queue3d-cleanup.timer 2>/dev/null || true' EXIT
    systemctl stop queue3d-backup.timer queue3d-cleanup.timer 2>/dev/null || true
    echo "Setting the clock from the laptop. Was: $(date)"
    # `date`, not `timedatectl set-time`, which refuses while NTP is on.
    date -s "@$(( $(date +%s) + CLOCK_OFFSET ))" >/dev/null
    echo "Now: $(date)"
  else
    echo "The clock already matches the laptop: $(date)"
  fi
  # Tells queue3d_clock.py the system clock is the one to trust, so it
  # sets a clock module from it, not the other way round.
  mkdir -p /run/queue3d-clock
  touch /run/queue3d-clock/rtc-adopted
fi

# A dedicated, unprivileged, no-login system account for the service
# itself - never the account you actually log in with. Created once;
# harmless to "recreate" on every run since useradd just no-ops if it
# already exists.
if ! id -u queue3d >/dev/null 2>&1; then
  echo "Creating the queue3d system user (no login shell, no password)..."
  useradd --system --no-create-home --shell /usr/sbin/nologin queue3d
fi
# Lets the app read its own service journal, for the admin support
# bundle (see app/support_bundle.py). Re-run every deploy; a no-op once
# it's a member. Takes effect when queue3d restarts further down.
usermod -aG systemd-journal queue3d

# Per the user, asked directly before ever relying on this for a real
# upgrade rather than after a bad one: "does the upgrade process trigger
# a backup in case it fails? I don't want to leave it in an unstable
# state." It didn't, until now - the rsync --delete calls just below this
# would otherwise overwrite the previous working code with no way back,
# and a bad upgrade could leave a broken service with nothing to restore
# from. Skipped entirely on a genuine first install (nothing exists yet
# to back up) - only runs when $APP_DIR/app is already a real install.
# Checks both possible database locations: the old local path (still
# where it lives on the very first deploy that introduces the external
# data drive - see the migration step below) and the new mount (every
# deploy after that one).
BACKUP_ROOT=/opt/queue3d-backups
if [ -d "$APP_DIR/app" ] && { [ -f "$APP_DIR/app/data/queue3d.db" ] || [ -f "$DATA_MOUNT/queue3d.db" ]; }; then
  BACKUP_DIR="$BACKUP_ROOT/$(date -u +%Y%m%dT%H%M%SZ)"
  echo "Existing install found - backing up code and database to $BACKUP_DIR before upgrading..."
  mkdir -p "$BACKUP_DIR"
  # Code: a plain snapshot, never touched again unless actually restoring
  # from it - not the same rsync --delete the real sync below uses. Skips
  # data/ (backed up properly, below, not just file-copied) and .venv/
  # (fully regenerated from the bundled wheels either way, nothing
  # meaningful to preserve there).
  cp -a "$APP_DIR/app" "$BACKUP_DIR/app"
  rm -rf "$BACKUP_DIR/app/data" "$BACKUP_DIR/app/.venv"
  cp -a "$APP_DIR/slicing" "$BACKUP_DIR/slicing"
  rm -rf "$BACKUP_DIR/slicing/tools"
  # Database: the exact same safe, consistent online-backup-API copy
  # backup.py's own backup_database() uses (not a raw file copy, which
  # could grab a half-written page) - run via the OLD venv, still fully
  # intact at this point since nothing has touched it yet.
  if "$APP_DIR/app/.venv/bin/python3" -c "
import sys; sys.path.insert(0, '$APP_DIR/app')
from pathlib import Path
from backup import backup_database
backup_database(Path('$BACKUP_DIR/db'))
"; then
    echo "Pre-upgrade backup complete."
  else
    echo "WARNING: pre-upgrade database backup failed - continuing anyway, but there is no database rollback point for this particular upgrade." >&2
  fi
  # Keep the 5 most recent pre-upgrade backups, not an unbounded pile on
  # a Pi's limited SD card - oldest deleted first.
  ls -1dt "$BACKUP_ROOT"/*/ 2>/dev/null | tail -n +6 | xargs -r rm -rf
else
  echo "No existing install found - nothing to back up (this is a fresh install)."
fi

# One-time carry-forward of the printer's address, for exactly the one
# upgrade that moves printer_host from printer.py's own source (a plain
# env var with a hardcoded fallback) to an admin-configurable database
# setting (see models.Settings.printer_host's own comment, and
# db.py's _migrate_to_9_1_0, for the full account) - a real incident on
# this app's own real deployment is exactly why this exists: that
# fallback had to be hand-edited directly on the Pi, outside git
# entirely, to the real site's actual printer address, and the plain
# rsync --delete below would otherwise silently discard that edit in
# favor of a fresh checkout, leaving the printer unreachable again
# until someone fixes it a second time. Calls the OLD, about-to-be-
# overwritten printer.py's own printer_host() directly (via its still-
# intact old venv) rather than trying to regex the source - whatever
# that function actually resolves to right now is, by definition,
# today's real working address, however it got set. Gated on the
# database not already having a printer_host column: once this
# migration has actually run once, the column exists for good, so this
# never fires again on any later redeploy - critical, since re-running
# it would otherwise blow away an admin's own later change made right
# from the dashboard.
if [ -f "$DATA_MOUNT/queue3d.db" ] && [ -f "$APP_DIR/app/printer.py" ] && [ -x "$APP_DIR/app/.venv/bin/python3" ]; then
  HAS_PRINTER_HOST_COL="$(python3 -c "
import sqlite3
conn = sqlite3.connect('$DATA_MOUNT/queue3d.db')
cols = [row[1] for row in conn.execute('PRAGMA table_info(settings)')]
print('yes' if 'printer_host' in cols else 'no')
" 2>/dev/null || echo no)"
  if [ "$HAS_PRINTER_HOST_COL" = "no" ]; then
    OLD_PRINTER_HOST="$("$APP_DIR/app/.venv/bin/python3" -c "
import sys
sys.path.insert(0, '$APP_DIR/app')
try:
    from printer import printer_host
    print(printer_host() or '')
except Exception:
    print('')
" 2>/dev/null || true)"
    if [ -n "$OLD_PRINTER_HOST" ]; then
      echo "Carrying forward the currently-configured printer address ($OLD_PRINTER_HOST) into the new admin setting..."
      printf '%s' "$OLD_PRINTER_HOST" > "$DATA_MOUNT/.printer_host_migration_seed"
    fi
  fi
fi

# Python dependencies go in BEFORE the new code is synced over, not
# after - read straight from the staged requirements.txt rather than the
# installed copy. A real field upgrade (8.2.0 -> 9.2.0) died right here
# on a stale wheel cache ("No matching distribution found for
# idna==3.20"), and with the old order that left 9.2.0's code already on
# disk next to 8.2.0's dependencies: still serving fine only because the
# running process hadn't been restarted yet, and one reboot away from a
# service that couldn't start at all. Failing here instead leaves the
# old code and its old venv exactly as they were. deploy.sh also checks
# the wheel cache against requirements.txt before anything leaves the
# Mac, so this should now only ever be a second line of defense.
mkdir -p "$APP_DIR/app" "$APP_DIR/slicing"

# OrcaSlicer's host libraries (GTK3, WebKitGTK 4.1, GStreamer, the
# OpenGL/Mesa stack) - its aarch64 AppImage bundles almost none of its
# own, and Raspberry Pi OS Lite has no desktop, so none of them are here
# to begin with. Without them every slice fails ("missing host OpenGL
# runtime library libOpenGL.so.0"), which is exactly how the field
# install ran from its first day on site until 9.2.2. Staged by
# fetch_bundle_assets.sh/resolve_debs.py as a small local apt repository
# (see resolve_debs.py for why a repository, not a plain list of .debs):
# apt is pointed at *only* that repository - its own lists, cache and
# sources, nothing from the Pi's real configuration - and asked for just
# the packages in roots.txt. --no-upgrade leaves those alone if they're
# already installed; apt still upgrades a dependency when something
# being installed genuinely needs a newer one, and otherwise touches
# nothing. A no-op once everything's in. Placed before the code sync for
# the same reason as pip below: a failure here leaves the previous
# version untouched.
ORCA_DEBS="$STAGING_DIR/debs-orcaslicer"
if [ ! -f "$ORCA_DEBS/Packages" ] || [ ! -f "$ORCA_DEBS/roots.txt" ]; then
  echo "ERROR: $ORCA_DEBS is missing or incomplete - deploy.sh should have" >&2
  echo "synced deploy/cache/debs-orcaslicer/ here. Run ./fetch_bundle_assets.sh" >&2
  echo "on a machine with internet, then redeploy." >&2
  exit 1
fi
echo "Installing OrcaSlicer's host libraries from the staged packages (offline, no network needed)..."
APT_TMP="$(mktemp -d)"
mkdir -p "$APT_TMP/lists/partial" "$APT_TMP/cache/archives/partial"
echo "deb [trusted=yes] file:$ORCA_DEBS ./" > "$APT_TMP/sources.list"
APT_LOCAL=(
  -o Dir::Etc::SourceList="$APT_TMP/sources.list"
  -o Dir::Etc::SourceParts=-
  -o Dir::State::Lists="$APT_TMP/lists"
  -o Dir::Cache="$APT_TMP/cache"
  -o APT::Get::List-Cleanup=0
  -o APT::Sandbox::User=root
)
apt-get "${APT_LOCAL[@]}" update -qq
# shellcheck disable=SC2046 - one package name per line, word-splitting intended
DEBIAN_FRONTEND=noninteractive apt-get "${APT_LOCAL[@]}" install -y -q --no-install-recommends --no-upgrade \
  $(cat "$ORCA_DEBS/roots.txt")
rm -rf "$APT_TMP"

if [ ! -d "$APP_DIR/app/.venv" ]; then
  echo "Creating the virtualenv (first install)..."
  python3 -m venv "$APP_DIR/app/.venv"
fi

echo "Installing/upgrading Python dependencies from the bundled wheels only (no network)..."
"$APP_DIR/app/.venv/bin/pip" install --no-index --find-links="$STAGING_DIR/wheels" -r "$STAGING_DIR/app/requirements.txt"

echo "Syncing staged files into $APP_DIR..."
# Two separate calls, not one rsync given both source dirs at once -
# exclude-pattern anchoring gets ambiguous across multiple sources in a
# single call, and getting this wrong (deleting app/data, say) would be a
# real, serious problem, not just cosmetic. --delete never removes
# something excluded on the source side unless --delete-excluded is
# passed (not passed here) - data/ at the destination (the live database
# and every job's files) survives every deploy untouched, deliberately.
rsync -a --delete --exclude 'data' --exclude '.venv' --exclude '__pycache__' \
  "$STAGING_DIR/app/" "$APP_DIR/app/"
rsync -a --delete --exclude 'tools' --exclude '__pycache__' \
  "$STAGING_DIR/slicing/" "$APP_DIR/slicing/"

mkdir -p "$APP_DIR/app/data"

# One-time migration of the live data from local disk to the external
# drive, per the user's original storage plan (see project memory
# queue3d-app-progress: microSD boots the OS, one flash drive holds the
# live data, the other two rotate as backups) - never actually wired up
# until now. Only triggers the first time this runs after $DATA_MOUNT
# exists but has no database of its own yet (idempotent - a no-op on
# every later run) and there's actually something on local disk to bring
# over (nothing to migrate on a genuinely fresh install, which never had
# a local database in the first place).
if [ -f "$APP_DIR/app/data/queue3d.db" ] && [ ! -f "$DATA_MOUNT/queue3d.db" ]; then
  echo "Migrating existing live data from local disk to $DATA_MOUNT (one-time)..."
  cp -a "$APP_DIR/app/data/." "$DATA_MOUNT/"
  chown -R queue3d:queue3d "$DATA_MOUNT"
fi

echo "Extracting OrcaSlicer..."
ORCA_APPIMAGE=$(ls "$STAGING_DIR"/OrcaSlicer-aarch64-*.AppImage 2>/dev/null | head -1)
if [ -z "$ORCA_APPIMAGE" ]; then
  echo "No OrcaSlicer AppImage found in $STAGING_DIR - skipping (leaving whatever's already extracted, if anything)." >&2
else
  mkdir -p "$APP_DIR/slicing/tools"
  rm -rf "$APP_DIR/slicing/tools/squashfs-root"
  ( cd "$APP_DIR/slicing/tools" && "$ORCA_APPIMAGE" --appimage-extract >/dev/null )
fi

echo "Setting ownership..."
chown -R queue3d:queue3d "$APP_DIR"
# Defensive, not just for the migration step above - keeps ownership
# correct even on a run where nothing needed migrating (idempotent, same
# as everything else here).
chown -R queue3d:queue3d "$DATA_MOUNT"

echo "Installing the systemd unit..."
cp "$STAGING_DIR/queue3d.service" /etc/systemd/system/queue3d.service
systemctl daemon-reload
systemctl enable queue3d

# Keeps the clock right across power cuts - see queue3d_clock.py. In
# /usr/local/lib, owned by root, not $APP_DIR: it runs as root, and
# everything in $APP_DIR belongs to the app's own account.
echo "Installing the clock service..."
install -D -m 755 "$STAGING_DIR/queue3d_clock.py" /usr/local/lib/queue3d/queue3d_clock.py
cp "$STAGING_DIR/queue3d-clock.service" "$STAGING_DIR/queue3d-clock-save.service" \
  "$STAGING_DIR/queue3d-clock-save.timer" /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now queue3d-clock.service queue3d-clock-save.timer
systemctl start queue3d-clock-save.service

# Keep the system journal across power cuts, for the support bundle.
install -D -m 644 "$STAGING_DIR/journald-queue3d.conf" /etc/systemd/journald.conf.d/90-queue3d.conf
mkdir -p /var/log/journal
systemctl restart systemd-journald
journalctl --flush

# Daily backup (backup.py) and draft-expiry cleanup (cleanup_drafts.py),
# now actually wired in rather than left as "run manually to test, or
# wire into cron for real deployment" in each script's own docstring -
# systemd timers instead of plain cron, for the same systemctl/
# journalctl visibility everything else here already has. Installing the
# .service units too (not just the .timer units) since the timer
# activates them by name.
echo "Installing the backup/cleanup timers..."
cp "$STAGING_DIR/queue3d-backup.service" /etc/systemd/system/queue3d-backup.service
cp "$STAGING_DIR/queue3d-backup.timer" /etc/systemd/system/queue3d-backup.timer
cp "$STAGING_DIR/queue3d-cleanup.service" /etc/systemd/system/queue3d-cleanup.service
cp "$STAGING_DIR/queue3d-cleanup.timer" /etc/systemd/system/queue3d-cleanup.timer
systemctl daemon-reload
systemctl enable --now queue3d-backup.timer queue3d-cleanup.timer

# Real TLS cert for nginx's https listener - not self-signed. Per the
# user, directly: managed Chromebooks on the actual deployment network
# hard-block a self-signed cert outright, with no "proceed anyway"
# option at all, so no amount of self-signing could ever satisfy them -
# only a certificate from a publicly-trusted CA does. This deployment
# still has no internet access itself (by design), so it can never run
# its own ACME client (certbot or similar) to obtain or renew one - the
# cert is issued elsewhere instead (see deploy/README.md's "TLS
# certificate" section) and staged into deploy/cache/tls/ before running
# deploy.sh, same pattern as the offline wheels/OrcaSlicer cache.
# Installed fresh on *every* run, unlike the self-signed cert this
# replaced (which was deliberately generated once and left alone) -
# there's no "everyone already clicked trust on this one" concern for a
# real cert, and overwriting it every time is exactly what makes renewal
# as simple as "drop the new files in the cache dir, run deploy.sh
# again," with no separate first-run-vs-upgrade logic to remember.
SSL_DIR=/etc/nginx/ssl
if [ ! -f "$STAGING_DIR/fullchain.pem" ] || [ ! -f "$STAGING_DIR/privkey.pem" ]; then
  echo "ERROR: deploy/cache/tls/fullchain.pem and/or privkey.pem are missing." >&2
  echo "This deployment needs a real TLS certificate (see deploy/README.md's" >&2
  echo "'TLS certificate' section) - there is no self-signed fallback." >&2
  exit 1
fi
echo "Installing the TLS certificate..."
mkdir -p "$SSL_DIR"
cp "$STAGING_DIR/fullchain.pem" "$SSL_DIR/queue3d-fullchain.pem"
cp "$STAGING_DIR/privkey.pem" "$SSL_DIR/queue3d-privkey.pem"
chmod 600 "$SSL_DIR/queue3d-privkey.pem"

# dnsmasq itself, installed offline from the .deb files
# fetch_bundle_assets.sh staged (deploy/cache/debs/, synced by deploy.sh
# to $STAGING_DIR/debs/) via `apt-get install ./*.deb`, NOT a live
# `apt-get install dnsmasq`. Real incident, not a hypothetical: this
# used to be grouped with nginx/python3-venv above under "only needs
# internet once, during initial setup" - wrong for dnsmasq specifically,
# since it was added long after this deployment's Pi had already lost
# internet access for good, so the live install just failed outright
# the first time this actually ran on the real, offline network. `apt-
# get install ./*.deb` (not `dpkg -i`) resolves the bundled dependency
# set against what's already installed and needs no network access for
# local file arguments - safe to run on every deploy, not just the
# first: it reports "already the newest version" and does nothing once
# installed. `--no-install-recommends` matches how the bundled
# dependency set itself was resolved (see fetch_bundle_assets.sh's own
# comment) - without it, apt also wants a dbus/libapparmor1/
# dns-root-data/adduser cluster that dnsmasq doesn't actually need for
# anything this app uses it for. Any future new OS package dependency
# needs this same treatment, not the nginx/python3-venv one.
if [ ! -d "$STAGING_DIR/debs" ] || [ -z "$(ls -A "$STAGING_DIR/debs" 2>/dev/null)" ]; then
  echo "ERROR: $STAGING_DIR/debs is missing or empty - deploy.sh should have" >&2
  echo "synced deploy/cache/debs/ here. Run ./fetch_bundle_assets.sh on a" >&2
  echo "machine with internet, then redeploy." >&2
  exit 1
fi
echo "Installing dnsmasq from the staged .deb files (offline, no network needed)..."
# Real incident, not a hypothetical: apt-get install refuses a plain
# `-y` the moment any given .deb's version is *older* than what's
# already installed ("Packages were downgraded and -y was used without
# --allow-downgrade") - a real Pi's own OS image can easily have newer
# point-release library versions than whatever Debian mirror snapshot
# this bundle happened to be built from (security updates for things
# like libc6/libsystemd0 roll out constantly). --allow-downgrades is
# deliberately NOT the fix here: force-downgrading core system
# libraries on a live Pi is a genuinely risky operation (can reintroduce
# fixed bugs/security issues, break other already-installed software
# that expects the newer version) - never something to wave through
# with a flag. Instead, skip exactly the .deb files that would actually
# be a downgrade, installing only what's genuinely missing or newer;
# anything already present at an equal-or-newer version is correctly
# left alone.
INSTALL_DEBS=()
for deb in "$STAGING_DIR"/debs/*.deb; do
  pkg="$(dpkg-deb -f "$deb" Package)"
  new_ver="$(dpkg-deb -f "$deb" Version)"
  cur_ver="$(dpkg-query -W -f='${Version}' "$pkg" 2>/dev/null || true)"
  if [ -n "$cur_ver" ] && dpkg --compare-versions "$new_ver" lt "$cur_ver"; then
    echo "  Skipping $pkg: bundled $new_ver is older than the $cur_ver already installed."
    continue
  fi
  INSTALL_DEBS+=("$deb")
done
if [ "${#INSTALL_DEBS[@]}" -gt 0 ]; then
  DEBIAN_FRONTEND=noninteractive apt-get install --no-install-recommends -y "${INSTALL_DEBS[@]}"
else
  echo "  Everything already present at an equal-or-newer version - nothing to install."
fi

# Local DNS override for q3d.home.mygarfield.us -> this Pi - per the
# user: the router on the real deployment network has no usable DNS
# service to add this record to itself, so the Pi answers it directly
# instead (the router's own DHCP just needs pointing at the Pi's IP as
# the DNS server for its clients - a manual, router-specific step, see
# deploy/README.md). Deliberately narrow, not a general-purpose
# resolver: `no-resolv`/no upstream `server=` at all means dnsmasq never
# forwards anything it doesn't already know - there is nothing else to
# resolve on a network with zero internet access anyway, so refusing
# outright is more honest than pretending to be a real DNS server that
# just happens to fail every other lookup.
#
# The IP is detected fresh on every run, not hardcoded once - a Pi
# reassigned a different DHCP lease (or moved to a different network
# entirely) would otherwise silently keep answering with a stale,
# now-wrong address. `hostname -I`'s first entry is the primary
# non-loopback IPv4 address; this works with zero network path to
# anywhere external (unlike `ip route get <public-ip>`, which needs one),
# matching a deployment that may have no route out at all.
PI_IP="$(hostname -I | awk '{print $1}')"
if [ -z "$PI_IP" ]; then
  echo "ERROR: couldn't determine this Pi's own LAN IP (hostname -I gave" >&2
  echo "nothing) - can't configure local DNS without it." >&2
  exit 1
fi
echo "Configuring local DNS (dnsmasq) - q3d.home.mygarfield.us -> $PI_IP ..."
cat > /etc/dnsmasq.d/queue3d.conf <<EOF
# Generated by remote_install.sh - do not edit by hand, it's overwritten
# on every deploy. See deploy/README.md's "TLS certificate" section (the
# "DNS" part) for why this exists.
no-resolv
no-hosts
address=/q3d.home.mygarfield.us/$PI_IP
EOF
systemctl enable --now dnsmasq
systemctl restart dnsmasq

echo "Configuring nginx..."
cp "$STAGING_DIR/nginx-queue3d.conf" /etc/nginx/sites-available/queue3d
ln -sf /etc/nginx/sites-available/queue3d /etc/nginx/sites-enabled/queue3d
rm -f /etc/nginx/sites-enabled/default
# Verified before ever reloading, not after - a broken config left in
# place by `nginx -t` failing loudly here is far better than silently
# restarting into a state where nginx won't come back up at all. This
# config couldn't be syntax-checked on the machine that wrote it (no
# nginx installed there) - this is the first real check it ever gets.
nginx -t
systemctl enable nginx
systemctl restart nginx

echo "Restarting queue3d..."
systemctl restart queue3d
sleep 3

# Deliberately reports clearly rather than attempting an automatic
# rollback - an automatic rollback has its own real failure modes (what
# if the restore itself goes wrong, unattended?), and the whole backup
# above exists precisely so a person can make that call with the actual
# situation in front of them, not have a script guess at 3am. This is
# the moment that tells you whether it worked at all. Checks both the
# app directly on its own internal port (isolates whether queue3d itself
# is the problem) and through nginx on 80 (the thing anyone on the
# network actually reaches) - reporting exactly which one failed rather
# than one combined pass/fail is worth the extra few lines here.
APP_OK=0; PROXY_OK=0; DNS_OK=0; SLICE_OK=0
systemctl is-active --quiet queue3d && curl -sf -o /dev/null http://127.0.0.1:8000/login && APP_OK=1
# A real test slice, every deploy - the page loading says nothing about
# whether slicing works, which is how the field install went from its
# first day on site until 9.2.2 with every slice failing while each
# deploy still reported success. Runs the same slice.py the app does,
# as the same user, inside the same systemd sandbox queue3d.service
# applies (ProtectSystem=strict, no home directory, private /tmp), so
# a pass here means the app itself can slice - not just root, from a
# shell. The output lands in the throwaway private /tmp and is gone
# when the run ends. Slicing testcube.stl takes well under a minute.
SLICE_LOG="$(mktemp)"
echo "Running a test slice (slicing/models/testcube.stl)..."
if systemd-run --quiet --wait --pipe --collect \
    -p User=queue3d -p Group=queue3d \
    -p WorkingDirectory="$APP_DIR/app" \
    -p Environment=QUEUE3D_DATA_DIR="$DATA_MOUNT" \
    -p NoNewPrivileges=true -p PrivateTmp=true \
    -p ProtectSystem=strict -p ProtectHome=true \
    -p ReadWritePaths="$DATA_MOUNT" \
    "$APP_DIR/app/.venv/bin/python3" "$APP_DIR/slicing/slice.py" \
    "$APP_DIR/slicing/models/testcube.stl" /tmp/deploy-test-slice.makerbot \
    </dev/null >"$SLICE_LOG" 2>&1; then
  SLICE_OK=1
fi
# -k: even with a real, publicly-trusted certificate now, this check
# still deliberately connects via 127.0.0.1 rather than the real
# hostname - the cert is issued for that hostname specifically, not this
# loopback IP, so curl would otherwise refuse it on a hostname mismatch
# every time regardless of whether the cert itself is trusted. This check
# only cares that TLS itself terminates and the app answers behind it,
# not that the whole chain matches end to end from here.
curl -sfk -o /dev/null https://127.0.0.1/login && PROXY_OK=1
# Queries dnsmasq directly on this Pi (not through whatever the router is
# actually configured to hand out yet - that's a separate, manual,
# router-specific step this script can't perform or verify) - this only
# confirms dnsmasq itself is up and answering the one record it's
# actually responsible for, most importantly catching the case where
# something else got to port 53 first (unlikely on Raspberry Pi OS,
# which doesn't run systemd-resolved by default, but worth a real check
# rather than assuming).
if command -v dig >/dev/null 2>&1; then
  [ "$(dig +short @127.0.0.1 q3d.home.mygarfield.us)" = "$PI_IP" ] && DNS_OK=1
else
  systemctl is-active --quiet dnsmasq && DNS_OK=1
fi

if [ "$APP_OK" -eq 1 ] && [ "$PROXY_OK" -eq 1 ] && [ "$DNS_OK" -eq 1 ] && [ "$SLICE_OK" -eq 1 ]; then
  rm -f "$SLICE_LOG"
  echo "queue3d is up and reachable through nginx at https://<host>/, and slicing works."
else
  echo "" >&2
  echo "WARNING: something is not right after this deploy:" >&2
  [ "$APP_OK" -eq 1 ] || echo "  - queue3d itself is not running/responding on its internal port" >&2
  [ "$PROXY_OK" -eq 1 ] || echo "  - nginx is not proxying https to it successfully" >&2
  [ "$DNS_OK" -eq 1 ] || echo "  - dnsmasq is not answering q3d.home.mygarfield.us correctly (check 'systemctl status dnsmasq' - port 53 may already be in use by something else)" >&2
  if [ "$SLICE_OK" -ne 1 ]; then
    echo "  - the test slice failed - the app can't slice anything. Its output:" >&2
    tail -n 25 "$SLICE_LOG" | sed 's/^/      /' >&2
  fi
  rm -f "$SLICE_LOG"
  if [ -n "${BACKUP_DIR:-}" ]; then
    echo "This was an upgrade - the previous working version was backed up to:" >&2
    echo "  $BACKUP_DIR" >&2
    echo "See deploy/README.md's rollback section to restore it." >&2
  else
    echo "This was a fresh install, so there is no previous version to roll back to." >&2
  fi
  systemctl --no-pager status queue3d || true
  systemctl --no-pager status nginx || true
  systemctl --no-pager status dnsmasq || true
  exit 1
fi

# Optional printer check - asked, never automatic, and skipped on its own
# if nobody answers within 30 seconds, so a quick deploy can be walked
# away from. Two separate steps, because they cost different things:
#
# 1. Reachability: an unauthenticated JSON-RPC handshake against the
#    printer address set on the admin settings page. Spends nothing -
#    no pairing token involved - and shows the printer's own name and
#    firmware, proving the address is right and the printer is up.
# 2. Re-pairing: a pairing token is good for exactly one session (see
#    printer.py), and the restart above just ended the app's session -
#    so until someone re-pairs, the next release fails asking for it.
#    Re-pairing now needs a person at the printer to press its dial;
#    skipping it here is fine, an admin can do the same from the
#    dashboard later. An authenticated "status read" is deliberately
#    not offered as a test: it would spend the fresh token itself and
#    leave the app needing yet another re-pair.
ask() {
  local answer=""
  [ -t 0 ] || return 1
  read -r -t 30 -p "$1 [y/N] " answer || echo
  [[ "$answer" =~ ^[Yy] ]]
}
as_app() {
  sudo -u queue3d env QUEUE3D_DATA_DIR="$DATA_MOUNT" "$APP_DIR/app/.venv/bin/python3" "$@"
}
echo
if ask "Test the printer connection now? (doesn't print anything; skipped after 30s)"; then
  if (cd "$APP_DIR/app" && as_app -c "
import sys
from printer import _MakerBotClient, printer_host, printer_port
host = printer_host()
if not host:
    sys.exit('No printer address set - set it on the admin settings page first.')
try:
    with _MakerBotClient(host, printer_port()) as client:
        info = client.handshake()
except Exception as e:
    sys.exit(f'Could not reach the printer at {host}: {e}')
print(f\"Printer reachable at {host}: {info.get('machine_name', '?')}, firmware {info.get('firmware_version', '?')}\")
"); then
    if ask "Re-pair now, so releases work right away? (someone must press the printer's dial)"; then
      (cd "$APP_DIR/app" && as_app pair_printer.py) || echo "Pairing didn't complete - an admin can re-pair from the dashboard later." >&2
    else
      echo "Skipped - re-pair from the admin dashboard before the next release."
    fi
  fi
else
  echo "Printer check skipped. Remember: the next release needs a re-pair from the admin dashboard first."
fi
