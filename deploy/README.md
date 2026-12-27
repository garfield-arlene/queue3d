# Deploying queue3d to the Raspberry Pi

Everything here assumes the target from project memory: a Raspberry Pi
4B running Raspberry Pi OS Lite, 64-bit (required, not a preference -
the vendored OrcaSlicer build only ships aarch64 Linux binaries). Initial
setup happens here, at home, with internet - the whole point of this
directory is that **after** that one-time setup, the Pi never needs
internet access again, matching the actual school deployment (an
isolated "island" LAN with zero internet access - see project memory
`queue3d-deployment-network`).

## Why this shape

Two things about the deployment target drove every decision here:

1. **"I don't want anyone to login to the Pi except me."** No shared
   root login, no password authentication, no second human account -
   just your own key-authenticated account with sudo, plus a dedicated
   `queue3d` system account (created by `remote_install.sh`) that runs
   the actual service and can never itself be used to log in at all (no
   shell, no password).
2. **Zero internet at the deployment site.** Every Python dependency and
   the OrcaSlicer binary the app needs get fetched *here*, ahead of
   time, and bundled into the deploy - the Pi's own `pip`/`apt` never
   run against the real internet. Ongoing updates go over the local
   network from your own machine (SSH + rsync), the same access you
   already need for systemd/service management - not a new surface.

## One-time initial setup (do this here, with internet, before the Pi
## ever reaches its actual deployment location)

### 1. First boot and SSH access

If you used Raspberry Pi Imager's advanced options (the gear icon /
Ctrl+Shift+X before writing) to set a hostname, enable SSH with your own
public key, and configure WiFi, the Pi should come up reachable over SSH
on first boot with no keyboard/monitor needed at all. If you didn't set
those options during flashing, the simplest fix is to re-flash with them
set - much less fiddly than configuring a headless Pi after the fact.

Verify you can reach it:

```bash
ssh <your-user>@<hostname-or-ip>.local
```

Worth setting up a `~/.ssh/config` entry on your own machine at this
point too, rather than typing `user@host` every time from here on:

```
Host q3d
    HostName q3d.local
    User <your-user>
    IdentityFile ~/.ssh/<your-key>
```

Every command below (including `deploy.sh <target>`) just takes
whatever you pass as the SSH target verbatim - with this in place, that
means every one of them can just be `q3d`, with the actual user and key
resolved from the config file instead of typed out each time.

### 2. Lock SSH down to just your own key

On the Pi (`/etc/ssh/sshd_config`, or a drop-in under
`/etc/ssh/sshd_config.d/`):

```
PasswordAuthentication no
PermitRootLogin no
```

Then `sudo systemctl restart ssh`. Confirm you can still log in with
your key in a **second** terminal before closing the first - if
something's wrong with the key setup, you want a still-open session to
fix it from, not a locked-out Pi.

If the image's default account still has a password set, either disable
it (`sudo passwd -l <username>`) or delete the account entirely once
your own key-only account is confirmed working - the requirement is "no
password auth works for anyone," not just "you have a key."

### 3. Install `rsync` on the Pi (needs internet)

```bash
sudo apt update
sudo apt install -y rsync
```

`openssh-server` is normally already present/enabled on a Pi Imager
image with SSH turned on; `python3` itself ships with Raspberry Pi OS
Lite by default. `rsync` has to be a manual, separate step because
`deploy.sh` needs it already present on the Pi just to sync files there
at all in step 5 below - nothing later in the process can bootstrap it.

`nginx` (the reverse proxy that makes the app reachable on a plain
`https://<host>/` with no port number - see step 6) and `python3-venv`
are installed automatically by `remote_install.sh` itself in step 5, on
demand, over whatever internet the Pi has at the time - no separate
manual step needed for those. That only works right now, during this
initial setup at home; once deployed to a genuinely offline site,
`remote_install.sh` will fail clearly if it ever needs one of these and
can't reach the internet to get it (it never needs to, in practice, once
they're already installed here first).

Nothing else here needs installing from the internet by hand - every
*application* dependency (Python packages, OrcaSlicer) is fetched on
your own machine instead and bundled through `deploy.sh` below,
deliberately, since the real deployment site never has internet for
those at all.

### 4. Set up the three storage drives

Per the original storage plan (three USB flash drives, already owned,
no new hardware purchase needed): the microSD card boots the OS only:
one flash drive holds the live database and every job's files, the
other two rotate as daily backup targets (see `backup.py`'s own
docstring for why day-parity rotation between two always-plugged-in
drives, rather than a manually-swapped one). Plug in all three, then
identify them:

```bash
lsblk -o NAME,SIZE,MODEL,SERIAL,MOUNTPOINT
```

If they're all the same size, it genuinely doesn't matter which
physical drive gets which role - everything below mounts by the
filesystem's own UUID, not by device letter (`sda`/`sdb`/`sdc` can
shift across reboots/reconnects depending on enumeration order, but a
UUID is embedded in the filesystem itself at format time and travels
with the physical drive regardless of which port it's plugged into).
If they differ, give the largest one the live-data role - it's the one
that only ever grows over a school year, while the two backups just
mirror that same content on rotation.

**Formatting wipes whatever's currently on each drive - confirm you
don't need that data first.** Reusing each drive's existing single
partition (already spanning the whole disk) rather than repartitioning:

```bash
sudo mkfs.ext4 -F -L q3d-data /dev/sda1        # live data - adjust device letter as identified above
sudo mkfs.ext4 -F -L q3d-backup-a /dev/sdb1    # backup A
sudo mkfs.ext4 -F -L q3d-backup-b /dev/sdc1    # backup B
```

Get each partition's UUID and add persistent mounts by UUID, not
`/dev/sdX` - the `nofail` option matters specifically here since these
are removable USB drives, not permanent internal storage: without it, a
drive that's unplugged or slow to enumerate would hang or fail the
whole boot:

```bash
sudo blkid /dev/sda1 /dev/sdb1 /dev/sdc1
sudo mkdir -p /mnt/queue3d-data /mnt/queue3d-backup-a /mnt/queue3d-backup-b
```

Add one line per drive to `/etc/fstab` (substitute the real UUIDs from
`blkid` above):

```
UUID=<data-uuid>       /mnt/queue3d-data       ext4  defaults,nofail,noatime  0  2
UUID=<backup-a-uuid>   /mnt/queue3d-backup-a   ext4  defaults,nofail,noatime  0  2
UUID=<backup-b-uuid>   /mnt/queue3d-backup-b   ext4  defaults,nofail,noatime  0  2
```

Then mount and hand ownership to the `queue3d` service account (the
same dedicated no-login user everything else runs as - without this,
the app gets permission denied trying to write its own database):

```bash
sudo mount -a
sudo chown -R queue3d:queue3d /mnt/queue3d-data /mnt/queue3d-backup-a /mnt/queue3d-backup-b
```

`queue3d.service` (step 6 below) refuses to even start if
`/mnt/queue3d-data` isn't actually mounted (`RequiresMountsFor`,
backed up by the same check inside `db.py` itself) - deliberately, so a
drive that's unplugged or not yet mounted at boot can never look like a
successful start against a silently-empty, freshly-created local
directory instead of the real data. The first `remote_install.sh` run
after this is set up also migrates any existing local database onto
this drive automatically, one time only - nothing already submitted
gets lost by moving to this setup partway through.

### 5. Build the deploy bundle (on this machine, or your Mac - wherever
### you actually have internet)

```bash
cd deploy
./fetch_bundle_assets.sh
```

Populates `deploy/cache/` with aarch64 Python wheels for every
dependency in `app/requirements.txt` and the matching aarch64 OrcaSlicer
AppImage - both verified for real while building this, not assumed: a
real cross-platform `pip download` targeting linux aarch64 + Python
3.13 (confirmed via `python3 --version` on the real Pi - Raspberry Pi OS
Lite had moved to a Debian 13 "Trixie" base, Python 3.13.5, by the time
it was actually imaged, one major version past the Debian 12/Python
3.11 this was first built against; re-verified cleanly against 3.13
rather than assumed to still work) resolved every single dependency
with a genuine prebuilt wheel (no source builds needed, ~13MB total),
and the aarch64 OrcaSlicer AppImage was downloaded and extracted
cleanly (confirmed `ARM aarch64` ELF, correct `AppRun`/`bin`/`lib`
layout matching the x86_64 build). Neither could be executed to confirm
full runtime behavior from this x86_64
machine - that still needs the real Pi. `prep_deploy.sh` (see "TLS
certificate" below) re-runs this automatically right after pulling the
latest code, so the cache always matches the code being deployed -
anything already cached is skipped, so it's cheap to repeat. Run it by
hand only when deploying without `prep_deploy.sh`. Either way,
`deploy.sh` checks every pin in `requirements.txt` against
`deploy/cache/wheels/` before touching the Pi, and stops with the list
of missing wheels if the cache is stale.

Also populates `deploy/cache/debs/` with `dnsmasq` (arm64) and its full
dependency closure, for `remote_install.sh`'s own offline `apt-get
install --no-install-recommends ./*.deb` - **a real incident, not a
hypothetical precaution**: `dnsmasq` was originally apt-get installed
live, directly on the Pi, on the theory that (like `nginx`/
`python3-venv`) it only needed internet once, during initial setup.
Wrong for `dnsmasq` specifically - it was added long after the real
Pi's initial setup had already happened, on a network that by then had
none, and the live install just failed outright the first time this
actually ran there; the failure mode was subtle rather than an obvious
crash, since `command -v dnsmasq` can return true for a system that
only has `dnsmasq-base` (a different package, no systemd unit) already
present some other way, so `systemctl status dnsmasq` came back "unit
not found" well after the deploy had otherwise "completed." **Any
future new OS package dependency needs this same treatment** (staged
here, installed offline in `remote_install.sh`), not the live
`apt-get install` nginx/python3-venv still correctly use for their own,
genuinely-once, initial-setup-only case.

Verified by actually installing this exact package set with a real,
network-blocked `apt-get install --no-install-recommends ./*.deb` in a
throwaway container and confirming `dnsmasq` ends up genuinely
`install ok installed` with its systemd unit present on disk - not
just that dependency resolution looked plausible on paper (a first,
less careful pass silently omitted two real dependencies, `netbase`/
`runit-helper`, caught only because this install test failed without
them). One thing this verification could *not* cover: actually
executing the real arm64 `.deb` files' own maintainer scripts on arm64
hardware - this dev machine has no arm64 execution capability
(`qemu-user-static`/binfmt isn't set up here) - so the completed test
above used the equivalent amd64 packages of the exact same names and
versions to prove the *dependency graph* is complete (architecture-
independent - Debian declares the same `Depends` relationships for
both), while the real arm64 files were separately confirmed to be
genuine, valid, correctly-architected `.deb` archives. The real Pi
itself is still the final confirmation, the same honest caveat the
wheels/OrcaSlicer verification above already carries.

**A second real incident, caught on the actual Pi:** the very first
real run of this failed outright with `apt-get`'s own "Packages were
downgraded and -y was used without --allow-downgrade" - the Pi's own OS
image already had newer point-release versions of some bundled
dependency (unsurprising; security patches for things like `libc6`/
`libsystemd0` roll out constantly, independent of whenever this bundle
happened to be built). **`--allow-downgrades` is deliberately not the
fix** - force-downgrading core system libraries on a live Pi is a
genuinely risky operation, not something to wave through with a flag.
`remote_install.sh` instead compares each bundled `.deb`'s version
against whatever's already installed (`dpkg-deb`/`dpkg-query`/`dpkg
--compare-versions`) and skips exactly the ones that would be a real
downgrade, installing only what's genuinely missing or newer - verified
with three synthetic packages in a throwaway container (one older than
what's "installed," one newer, one not installed at all) confirming
each is handled correctly, plus the all-skipped edge case exits cleanly
with nothing left to install rather than erroring on an empty argument
list.

Also populates `deploy/cache/debs-orcaslicer/` with OrcaSlicer's host
libraries. The aarch64 OrcaSlicer AppImage bundles almost none of its
own: `bin/orca-slicer` links against GTK3, WebKitGTK 4.1, GStreamer,
libsoup3, libsecret and the OpenGL/Mesa stack, and expects the host to
provide all of them. Raspberry Pi OS Lite has no desktop, so it has none
of them. Every slice on the field install failed with `missing host
OpenGL runtime library libOpenGL.so.0` from its first day on site until
9.2.2. `fetch_bundle_assets.sh` names one package per group of
libraries (`ORCASLICER_HOST_PACKAGES`, with how the list was derived),
and `resolve_debs.py` resolves the full dependency closure - about 300
packages, ~190MB - against the same archives Raspberry Pi OS itself
uses: Debian trixie (plus its updates and security suites) and
`archive.raspberrypi.com`, taking the highest version of each package
across them, as apt does. Raspberry Pi's archive ships its own newer
Mesa and GTK builds, which the closure has to match. The result is a
small local apt repository (`Packages`, `Release`, `roots.txt`).
`remote_install.sh` points apt at only that repository and installs the
packages in `roots.txt` with `--no-upgrade`, so apt installs what's
missing, upgrades an installed package only when something new needs a
newer version of it, and otherwise leaves the Pi's packages alone.

Verified in a network-blocked `debian:trixie` container: the same
resolution for amd64 (`resolve_debs.py --arch amd64`) installed cleanly
offline (250 new packages), a second run was a no-op, and the x86_64
OrcaSlicer AppImage then sliced `slicing/models/testcube.stl` through
`slice.py` with no display at all. The arm64 run on the real Pi is the
final confirmation, which every deploy now performs itself (see step
7).

### 6. Deploy

```bash
./deploy.sh <hostname-or-ip>.local
```

(or `./deploy.sh q3d`, or whatever `Host` alias you gave it in
`~/.ssh/config` per step 1 - `deploy.sh` just passes this straight
through to `ssh`/`rsync`, so anything they'd accept works here too.)

Syncs the app, bundled wheels, OrcaSlicer, and the TLS certificate to
the Pi, then runs `remote_install.sh` there via `sudo` - creates the
`queue3d` system user and venv if this is the first run, installs/
upgrades Python dependencies from the bundled wheels only (no network)
*before* syncing the new code into place - so a dependency failure
leaves the previous version's code and venv untouched - extracts OrcaSlicer, installs and enables the systemd unit (and the
`queue3d-backup`/`queue3d-cleanup` timers - daily backup and
draft-expiry cleanup, actually wired in and running rather than left as
a "run manually, or wire into cron" note in each script's own
docstring), installs the TLS certificate (every run - see "TLS
certificate" below), configures nginx as an https reverse proxy in
front of it, and (re)starts everything. The exact same command is both
"install" and "upgrade" - every step is idempotent, so there's no
separate first-time mode to remember (see `remote_install.sh`'s own
comments for why each step is safe to re-run). Refuses to proceed at
all if step 4's live-data drive isn't actually mounted at
`/mnt/queue3d-data`, or if the TLS certificate isn't staged - check
those first if this exits early with either message.

The app itself (`queue3d.service`) only ever listens on `127.0.0.1:8000`
- never directly reachable from the network at all. `nginx` is the
actual public-facing listener, terminating TLS and proxying to the app
(see `nginx-queue3d.conf`) - so everyone on the deployment network
reaches this at `https://q3d.home.mygarfield.us/`, no port number to
remember, and the app itself has one less thing directly exposed to the
network regardless. Plain port 80 just redirects to https, for anyone
who types a bare `http://` URL.

### TLS certificate

**This used to be a self-signed certificate, generated once on the Pi
itself.** That's what the rest of this file described for a while, with
an open caveat right here: "on a **managed** Chrome install..., that
'Proceed anyway' option can be disabled entirely by district policy - if
so,... the fix has to happen elsewhere (a real CA-signed cert for a
domain you actually own, with local DNS set up to resolve it on the
island network)." Confirmed directly on a real school-issued Chromebook
on the actual island network: exactly that - a hard certificate warning
with no "Advanced" / "Proceed anyway" option at all, on any page, ever.
No amount of regenerating a self-signed cert can ever fix this; only a
certificate from a publicly-trusted CA does, so that's what this now
uses.

**Where the certificate comes from.** This deployment has no internet
access at all, by design - it can never run its own ACME client
(certbot or similar) to request or renew a certificate itself. Issued
instead on a machine that does have internet, for a real domain the
user already controls (a subdomain of an existing personal domain,
`q3d.home.mygarfield.us`), then copied here.

**`./prep_deploy.sh`** does this, and also pulls the latest code and
refreshes `deploy/cache/` to match it (via `fetch_bundle_assets.sh`).
Run it on your Mac before `./deploy.sh` whenever you're about to deploy,
or the cert is due for renewal.

It reads where the certificate lives from **`deploy/prep_deploy.conf`**,
a local file that is gitignored, so the cert host and path never reach
this (public) repo. Set it up once:

```bash
cp prep_deploy.conf.example prep_deploy.conf
# then edit the two lines:
CERT_HOST=certadmin@your-home-server
CERT_DIR=/etc/letsencrypt/live/your-domain
```

`CERT_HOST` is the machine that runs certbot - a *third* machine,
distinct from both the Pi and this Mac - and is passed straight to
ssh/scp: a bare hostname, `user@host`, or a `~/.ssh/config` Host alias.
`CERT_DIR` is the directory on it holding the current certificate and
key: certbot's `live/<domain>/` (bare `fullchain.pem`/`privkey.pem`,
symlinks into `archive/`) or `archive/<domain>/` (numbered
`fullchain1.pem`, `fullchain2.pem`, ... one per renewal; the highest is
used, by natural sort). For a one-off run against somewhere else, pass
both on the command line instead and the file is ignored:
`./prep_deploy.sh <cert-host> <remote-cert-dir>`.

Needs your own SSH key on that machine, as an account that can read
both files directly - no sudo, no elevation.

The certificate is handled first, before the slower code and cache
steps, so a problem shows up within seconds, with a message naming it:

- the host can't be reached or logged in to (usually a typo in
  `CERT_HOST`),
- `CERT_DIR` doesn't exist, or the account can't open it,
- no `fullchain*.pem`/`privkey*.pem` there, or one of them can't be read
  (each unreadable file is listed with its owner and permissions),
- a file in `live/<domain>/` is a link to a path that doesn't exist on
  the host. When certbot runs in a container, those links can point at
  the container's own paths (`/etc/letsencrypt/archive/...`), which
  only resolve inside it. The message gives the `archive/<domain>/`
  path to use as `CERT_DIR` instead; it holds the real files,
- the certificate and key don't belong together (the public key in each
  is compared, so RSA and ECDSA keys both work),
- the certificate expires in under 30 days. certbot renews at 30 days
  left, so this means renewal is failing on the cert host or `CERT_DIR`
  points at an old copy - and the Pi, with no internet, would keep
  serving it until it expired.

Only once all of that passes does the pair go into `deploy/cache/tls/`.
Like `deploy.sh`, every run ends with one large **SUCCESS** (showing the
certificate's expiry date) or **FAIL** (with the reasons).

**Doing it by hand instead** (what `prep_deploy.sh` above actually
automates) still works fine, if you'd rather not set up SSH access
between your Mac and the cert-issuing machine directly:

```bash
# On the machine that ran certbot (a home server, in this case) -
# only fullchain.pem and privkey.pem are actually needed; cert.pem and
# chain.pem are subsets already folded into fullchain.pem.
scp /etc/letsencrypt/live/<domain>/fullchain.pem  you@this-machine:deploy/cache/tls/fullchain.pem
scp /etc/letsencrypt/live/<domain>/privkey.pem    you@this-machine:deploy/cache/tls/privkey.pem
```

`deploy/cache/tls/` is gitignored, same as `deploy/cache/wheels/` and
the OrcaSlicer AppImage - a real private key must never end up in this
(public) repo. `deploy.sh` refuses to proceed at all if either file is
missing there, rather than silently falling back to anything weaker.

**Renewal.** Let's Encrypt certificates are valid 90 days. There is no
automatic renewal path here - by the time this cert is due to expire,
get a fresh one the same way (wherever it was originally issued), then
either re-run `prep_deploy.sh` (above) or overwrite the two files in
`deploy/cache/tls/` by hand, and run `./deploy.sh <host>`; the
certificate is reinstalled on *every* run (unlike the self-signed one
this replaced, which was deliberately generated once and left alone),
so this is the entire renewal process - no separate "just update the
cert" flag needed.

**DNS - the other half of this, and just as necessary.** A trusted
certificate only fixes whether a connection is *trusted* once a client
already reached it - it does nothing for whether `q3d.home.mygarfield.us`
actually *resolves* to this Pi's LAN IP in the first place, and the
island network has no route to the public DNS record for that name at
all (zero internet access, the same reason this deployment can't request
its own certificate). The router on the actual deployment network turned
out to have no usable DNS service of its own to add that record to
directly, so the Pi answers it instead: `remote_install.sh` installs and
configures `dnsmasq` on every run, resolving *only*
`q3d.home.mygarfield.us` (to the Pi's own current IP, detected fresh
each time - `no-resolv`, no upstream forwarding at all, since there's
nothing else worth resolving on a network with zero internet access
anyway). `nginx-queue3d.conf`'s `server_name` is set to that same
hostname to match.

That alone doesn't make Chromebooks *use* the Pi for DNS, though -
**one manual, router-specific step is still required**: log into the
router's own admin page and set its DHCP-advertised DNS server to the
Pi's LAN IP (exactly where "DNS server" or "DNS 1" lives varies by
router - look under DHCP or LAN settings). Once that's done, every
device that renews its DHCP lease on that network starts asking the Pi
for DNS, and `q3d.home.mygarfield.us` resolves correctly for all of
them.

**This deliberately replaces relying on the Pi's own mDNS/Avahi hostname
(`<host>.local`) for the real deployment network** - either isn't
reliable there or isn't part of what a locked-down Chromebook will
resolve/trust in the first place. mDNS is still exactly how every step
in *this* file reaches the Pi during initial at-home setup (see the
`.local` examples throughout) - `remote_install.sh` never disables it on
its own, since that would break this very setup process the moment it
first ran. Turning it off is instead the last manual step, done once,
right before the Pi actually leaves for the deployment site - see
"Before the move: disable mDNS" below.

**If Chrome (specifically, and only Chrome) shows `ERR_ADDRESS_UNREACHABLE`
while testing via `.local` from your own Mac during setup** - this isn't
a queue3d, nginx, or cert problem at all, even though it looks like one.
It's almost always macOS's own **Local Network privacy permission**
(Apple menu -> System Settings -> Privacy & Security -> Local Network):
apps have to be individually granted permission to connect to devices
on your local subnet, tied specifically to resolving/connecting via
mDNS (`.local` names) - and unlike Firefox, Chrome doesn't reliably
prompt for it. Diagnosed for real, not guessed: a `chrome://net-export/`
capture showed DNS resolution succeeding correctly
(`q3d.local` -> `192.168.1.x`), then the actual TCP connect immediately
failing with `os_error 65` (`EHOSTUNREACH`) - the kernel itself refusing
the connection for that app, not a network or server problem. Fix:
find Chrome in that Local Network list (it may appear more than once -
harmless, both are Chrome-related) and enable it, fully quit and
relaunch Chrome, and retry. If toggling it doesn't visibly take effect,
`tccutil reset LocalNetwork` from Terminal resets it for every app and
forces a fresh permission prompt next time each one tries. This is a
macOS-specific gatekeeper with no ChromeOS equivalent (Chrome effectively
*is* the OS on a Chromebook, not a sandboxed app requesting permission
from a layer above it), so it should not recur on the real deployment
devices.

### 7. Confirm it's actually running

`deploy.sh` already checks the essentials at the end of every run, and
fails the deploy with the details if any of them don't pass: the app
answers on its internal port, nginx serves it over https, dnsmasq
answers the site's hostname, and a **real test slice** of
`slicing/models/testcube.stl` succeeds. The test slice runs `slice.py`
as the `queue3d` user inside the same systemd sandbox
`queue3d.service` uses, so a pass means the app itself can slice, not
just root from a shell.

The very last thing `deploy.sh` prints is a large **SUCCESS** or
**FAIL**. SUCCESS needs one more check after everything above: the
restarted app has to be serving this checkout's own `app/VERSION` (read
from the version footer on its login page), with the version before and
after shown underneath. Anything else - a failed check, the install
stopping partway, ssh dropping, the Pi serving a different version -
ends in FAIL, with the reasons listed under it. If the before and after
versions match on an upgrade you expected to change something, the
Mac's checkout wasn't on the release: re-run `prep_deploy.sh` from
`main`. To look for yourself:

```bash
ssh <hostname-or-ip>.local sudo systemctl status queue3d nginx
ssh <hostname-or-ip>.local sudo systemctl list-timers queue3d-backup.timer queue3d-cleanup.timer
curl -k https://<hostname-or-ip>.local/login
```

(`-k` is still needed here even with a real, trusted certificate now -
it's issued for `q3d.home.mygarfield.us` specifically, not for whatever
`.local` mDNS name you're actually testing through at this stage, so
curl would otherwise refuse it on a hostname mismatch. That mismatch is
expected and fine during this at-home setup step; once the real DNS
override is in place at the deployment site and everyone reaches it by
the real hostname, this stops being an issue and a plain `curl
https://q3d.home.mygarfield.us/login` with no `-k` at all would succeed
cleanly.) The `list-timers` output shows when each is next scheduled to
run (3am/4am)
- worth a manual run of each once, too, rather than waiting until 3am to
find out if either has a problem:

```bash
ssh <hostname-or-ip>.local sudo systemctl start queue3d-backup.service
ssh <hostname-or-ip>.local sudo systemctl start queue3d-cleanup.service
ssh <hostname-or-ip>.local sudo journalctl -u queue3d-backup.service -u queue3d-cleanup.service -n 20 --no-pager
```

### Before the move: disable mDNS

Everything up to here, including every `.local` example in this file,
depends on the Pi's own mDNS/Avahi hostname - that's deliberate, and
`remote_install.sh` never touches it on its own, since disabling it
automatically would break this exact setup process the moment it first
ran. Once dnsmasq (above) is confirmed working and the router's DHCP
is pointed at it, mDNS has nothing left to do on the real deployment
network - turn it off as the actual last step here, not before:

```bash
ssh <hostname-or-ip>.local sudo systemctl disable --now avahi-daemon.service avahi-daemon.socket
```

After this, `<host>.local` stops resolving *at all* on this Pi - correct,
not a bug, and exactly the point (nothing should be relying on it once
the deployment network's own DNS is doing the real job). Reach the Pi
by its plain LAN IP or, once the router's DHCP change has taken effect,
`q3d.home.mygarfield.us` from here on, including for every future
`./deploy.sh` run.

Only now, once this all checks out, move the Pi to its real deployment
location and connect it to the isolated LAN instead of your home
network. From this point on, every future update is just steps 5-6
again, run from wherever your laptop happens to be *on the same LAN as
the Pi* - the Pi itself never needs internet again.

## Releasing a new version

Change `app/VERSION` in the pull request. Once it's merged to `main` and
the security checks pass, `.github/workflows/release.yml` tags the commit
`v<version>` and publishes a GitHub release, using the pull request's
description as the notes, so write that for whoever will read the
release. A merge that doesn't change `app/VERSION` releases nothing.

A release doesn't touch the Pi. Deploying is still the two steps below.

## Ongoing updates

Every upgrade is the same two commands, from `deploy/` on the Mac:

1. **`./prep_deploy.sh`** - needs internet and the cert host, so run
   it before leaving for the site. Fetches the current TLS certificate
   (from the host and path in `prep_deploy.conf` - see "TLS
   certificate" above), pulls the latest code, and refreshes
   `deploy/cache/` to match it (wheels, OrcaSlicer, every `.deb`). Don't
   go on to step 2 unless it ends in SUCCESS.
2. **`./deploy.sh q3d.local`** - on the site's network. Checks the
   cache against the code before touching the Pi, then installs,
   restarts, and checks the result, test slice included (see step 7).
   It asks for your sudo password on the Pi, offers an optional
   printer check (see "Printer pairing" below) that skips itself after
   30 seconds if nobody answers, and ends with a large SUCCESS or FAIL.

Nothing on the Pi side changes about this process whether it's the
first deploy or the fiftieth.

## The clock, and cutting the power

The Pi 4 has no battery-backed clock and the site has no internet, so
the Pi can't know how long it was switched off. After a power cut it
starts from the last time it saved. In a real field bundle it came back a
week in the past.

**Avoid cutting the power.** Plug the Pi into an outlet that stays on,
not the power strip that's switched off at the end of the day; the
printer can stay on the strip. If the Pi does have to go off, shut it
down first with `sudo poweroff` and wait for its green light to stop.

**Every deploy sets the clock.** `deploy.sh` compares the Pi's clock
with your laptop's and `remote_install.sh` corrects the Pi before doing
anything else, so check that your laptop's own clock is right.

**Between deploys**, the admin dashboard warns when the Pi's clock
doesn't match the browser's, and shows the command that fixes it. Give
the date *and* the time: `date -s 2026-12-11` alone sets midnight.

**Fitting a clock module (the real fix).** Any DS3231 module for the
Raspberry Pi works, with its battery (usually a CR2032 or a soldered
cell). With the Pi shut down and unplugged, fit it on the header pins its
instructions show (3.3V, SDA, SCL, GND: pins 1, 3, 5 and 9). Then, once:

```bash
echo 'dtoverlay=i2c-rtc,ds3231' | sudo tee -a /boot/firmware/config.txt
sudo reboot
ls /dev/rtc0            # should exist now
```

Run `./deploy.sh` again, which sets the module from your laptop. (Or set
the time with `sudo date -s "..."`, then `sudo systemctl start
queue3d-clock-save`.) From then on `queue3d-clock.service` sets the Pi's
clock from the module at every boot. To check:

```bash
cat /sys/class/rtc/rtc0/date /sys/class/rtc/rtc0/time    # UTC
journalctl -b -u queue3d-clock -u queue3d-clock-save
```

Then test it with the power off: run `sudo poweroff`, unplug the Pi for
10 minutes, plug it back in, and run `date`. If the time is right, the
module is working. If it's about 10 minutes behind, the Pi is still using
its last saved time: check that `/dev/rtc0` exists, the module is on the
right pins, and its battery is good.

## Printer pairing

Required before any job can actually be released to print - the app
itself starts and serves the dashboard/queue fine without this, but
`jobs.release()` can't reach the printer at all until it's done.

**First, tell the app where the printer actually is on *this*
deployment's network.** Unlike everything else on this page, this
isn't a server-side file edit: the printer's IP and port are an
admin-configurable setting, stored in the database (so it survives a
redeploy/upgrade exactly like the rest of the app's own data does), set
from `/admin/settings` in the dashboard itself - no server access
needed. The default baked into a fresh database already matches this
site's real printer (`192.168.0.254`); only change it there if the
printer's address on this network is actually different, or if its
JSON-RPC port isn't the default `9999`.

**A real incident, not a hypothetical, this setting exists to prevent:**
`printer.py` used to read the printer's address from an env var with a
hardcoded fallback - the dev network's own printer - when unset. That
silently "worked" through every round of dev/testing, right up until
the actual deployment site's real, different network needed a
different address. Pairing failed with no indication why until the
source was edited directly on the Pi as an on-the-spot workaround - an
edit the *next* redeploy would have silently reverted, since the app's
own source is reinstalled fresh from git on every run. A database
setting doesn't have that problem: it's admin-editable from the
dashboard, and nothing about a redeploy ever touches it.

**The one upgrade that actually makes this transition carries the old
address forward automatically, with nothing to do here.**
`remote_install.sh` reads whatever address the old, pre-upgrade
printer.py was actually resolving to - including a manual, on-the-spot
edit like the one above, hardcoded directly on this Pi outside git -
and seeds the new setting with it, before the old source ever gets
overwritten. Only matters for that one upgrade; every later redeploy
leaves the setting alone regardless; see `db.py`'s `_migrate_to_9_1_0`
for the full mechanism.

**Then, physically pair with the printer** - needs someone actually
standing at it, since its own screen prompts for a dial press to
accept:

```bash
cd /opt/queue3d/app
sudo -u queue3d .venv/bin/python3 pair_printer.py
```

Saves an access token to `data/printer_auth.json` (on the live data
drive, so it survives a redeploy same as the database does). Not
actually a one-time-ever step despite how that reads - a pairing token
is only good for one authenticated session, so an app restart or the
printer being power-cycled needs one more dial-press before the next
release; see `app/README.md`'s "Persistent printer connection" section
for the full account of what is and isn't fixed by the app's own
persistent-connection handling. The admin dashboard's own "Pair
printer" button does the same thing, no server access needed, for every
pairing after this first one.

**After every deploy**, `remote_install.sh` asks whether to test the
printer - never automatically, and the question skips itself after 30
seconds, so a quick deploy can be left unattended. Answering yes runs
an unauthenticated handshake against the configured address, which
spends no pairing token and prints the printer's name and firmware. It
then asks whether to re-pair right away: the deploy's restart just
ended the app's printer session, so the next release needs a re-pair
either way - here (someone presses the dial) or later from the admin
dashboard.

## If an upgrade goes wrong: rolling back

Per the user, asked directly before ever relying on this for a real
upgrade: every upgrade (not a fresh install - there's nothing to back up
yet on the first one) automatically backs up the previous code and
database to `/opt/queue3d-backups/<timestamp>/` *before* touching
anything, and checks that the service actually comes back up and
responds afterward. If it doesn't, `remote_install.sh` stops and tells
you plainly rather than leaving you to discover it later - it
deliberately does **not** try to roll back automatically (an unattended
automatic restore has its own real failure modes; the backup exists so
a person can make that call with the actual situation in front of them).

To actually roll back by hand, pick the backup you want (they're named
by UTC timestamp, most recent last) and, on the Pi:

```bash
sudo systemctl stop queue3d
BACKUP=/opt/queue3d-backups/<the-timestamp-you-want>
sudo rsync -a --delete "$BACKUP/app/" /opt/queue3d/app/ --exclude data --exclude .venv
sudo rsync -a --delete "$BACKUP/slicing/" /opt/queue3d/slicing/ --exclude tools
sudo cp "$BACKUP/db/queue3d.db" /mnt/queue3d-data/queue3d.db
sudo chown -R queue3d:queue3d /opt/queue3d /mnt/queue3d-data
sudo systemctl start queue3d
sudo systemctl status queue3d
```

Note this restores the **database** to exactly how it was right before
that upgrade too, not just the code - any jobs submitted/changed between
that backup and now would be lost. That's an inherent tradeoff of
restoring a consistent snapshot, not a bug: the alternative (roll back
code but keep the newer database) risks the old code not understanding
data the new code already wrote. The last 5 pre-upgrade backups are kept
automatically (oldest pruned first) so this option stays available
without accumulating unboundedly on the Pi's limited storage.

## Disaster recovery: restoring from backup

The rollback above is for a *failed upgrade* - a different scenario
from the one this section covers: the live data itself is gone or
corrupted (a dead SD card, a failed drive, anything that leaves
`/mnt/queue3d-data` empty or unusable), and you need to restore from
one of the two backup USB drives (`backup.py`'s own rotating,
~3-week-deep dated snapshots - see `app/README.md`'s "Backups"
section). If the Pi itself is dead, redo steps 1-6 above on fresh
hardware first (a normal install, same as the very first deploy) - once
the app is installed and the drives are mounted, the steps below are
identical either way.

Check `/admin/backups` first if the app is still reachable at all - it
shows exactly what each drive actually has before you commit to a
date. If the app itself is down, `restore_backup.py`'s own interactive
mode lists the same information.

```bash
sudo systemctl stop queue3d
ssh <hostname-or-ip>.local
cd /opt/queue3d/app
sudo -u queue3d .venv/bin/python3 restore_backup.py
```

Run with no arguments for the guided flow: it lists every snapshot on
both drives, asks which drive and which date (blank picks that drive's
newest), shows exactly what it's about to overwrite, and requires
typing `restore` to actually proceed - nothing is touched before that.
Non-interactively (for scripting): `restore_backup.py --drive a --date
2026-10-07 --yes`, or `--latest` instead of `--date` for that drive's
newest.

The current database is copied aside first automatically (to
`queue3d.db.before-restore`, right next to the live one) in case the
restore itself turns out to be the wrong call - that safety copy is
overwritten by name on every run, so it only ever protects against
undoing the single most recent restore, not a deeper history.

```bash
sudo chown -R queue3d:queue3d /mnt/queue3d-data
sudo systemctl start queue3d
sudo systemctl status queue3d
```

Same inherent tradeoff as the upgrade rollback above: restoring to a
given snapshot loses anything submitted or changed after that
snapshot's own date - up to about two days, given the day-parity
rotation between drives, not "since the last upgrade" this time.
