#!/bin/bash
# Run this on your Mac before ./deploy.sh, whenever you're about to deploy
# or the TLS cert is due for renewal. It does three things you'd otherwise
# do by hand each time: fetches a fresh copy of the certificate from the
# machine that runs certbot, pulls the latest code, and refreshes
# deploy/cache/ (via fetch_bundle_assets.sh) to match it. deploy.sh copies
# cache/tls/*.pem onto the Pi on every run, so after this, ./deploy.sh
# <host> is the whole rest of the process.
#
# Where the certificate lives is read from deploy/prep_deploy.conf, a
# local file that is gitignored, so the cert host and its path never end
# up in this (public) repo. Copy prep_deploy.conf.example to start one.
# Two command-line arguments still override it for a one-off run:
#
#   ./prep_deploy.sh                              # uses prep_deploy.conf
#   ./prep_deploy.sh <cert-host> <remote-cert-dir>
#
# <cert-host> is passed straight to ssh/scp: a bare hostname, user@host,
# or a ~/.ssh/config Host alias. <remote-cert-dir> is the directory on it
# holding the current certificate and key - certbot's live/<domain>/
# (bare fullchain.pem/privkey.pem) or archive/<domain>/ (numbered
# fullchainN.pem/privkeyN.pem); the highest-numbered pair is used.
#
# Needs SSH access to <cert-host> with your own key, as an account that
# can read both files. No sudo, no elevation.
#
# The certificate is fetched first, before the slower code and cache
# steps, so a mistyped host, a wrong directory or an unreadable key fails
# within seconds with a message saying which. Like deploy.sh, every run
# ends with one large SUCCESS or FAIL.
set -euo pipefail
cd "$(dirname "$0")"
DEPLOY_DIR="$(pwd)"
CONF="$DEPLOY_DIR/prep_deploy.conf"

# A certificate with less than this many days left is refused. certbot
# renews at 30 days left, so anything under that means the renewal
# failed or <remote-cert-dir> points at an old copy - and the Pi, with no
# internet, would keep serving it until it expires.
MIN_DAYS_LEFT=30

RESULT_SHOWN=0
CERT_END=""
if [ -t 1 ]; then
  GREEN=$'\033[1;32m'; RED=$'\033[1;31m'; RESET=$'\033[0m'
else
  GREEN=""; RED=""; RESET=""
fi

show_success() {
  RESULT_SHOWN=1
  echo
  echo "$GREEN"
  cat <<'EOF'
   #####   #     #   #####    #####   #######   #####    #####
  #     #  #     #  #     #  #     #  #        #     #  #     #
  #        #     #  #        #        #        #        #
   #####   #     #  #        #        #####     #####    #####
        #  #     #  #        #        #              #        #
  #     #  #     #  #     #  #     #  #        #     #  #     #
   #####    #####    #####    #####   #######   #####    #####
EOF
  echo "$RESET"
  echo "  Code, deploy/cache/ and the TLS certificate are ready."
  echo "  Certificate expires: $CERT_END"
  echo "  Next, on the site's network: ./deploy.sh <host>"
  echo
}

# Arguments: one reason each. Printed to stdout, like everything else
# here, so a log saved with a plain > or tee keeps the reasons.
show_fail() {
  RESULT_SHOWN=1
  echo
  echo "$RED"
  cat <<'EOF'
  #######     #     ###  #
  #          # #     #   #
  #         #   #    #   #
  #####    #     #   #   #
  #        #######   #   #
  #        #     #   #   #
  #        #     #  ###  #######
EOF
  echo "$RESET"
  local reason
  for reason in "$@"; do
    echo "  - $reason"
  done
  echo "  Not ready to deploy."
  echo
}

on_exit() {
  local status=$?
  if [ "$RESULT_SHOWN" -eq 0 ]; then
    show_fail "prep_deploy.sh stopped before finishing (exit status $status) - see the messages above."
  fi
}
trap on_exit EXIT

fail() {
  show_fail "$@"
  exit 1
}

# Reads KEY=value from prep_deploy.conf without executing it: blank lines
# and # comments are skipped, surrounding quotes and whitespace trimmed.
conf_value() {
  local key="$1" line rest value=""
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line#"${line%%[![:space:]]*}"}"
    case "$line" in
      "$key"*)
        rest="${line#"$key"}"
        rest="${rest#"${rest%%[![:space:]]*}"}"
        case "$rest" in =*) value="${rest#=}" ;; esac
        ;;
    esac
  done < "$CONF"
  value="${value#"${value%%[![:space:]]*}"}"
  value="${value%"${value##*[![:space:]]}"}"
  value="${value#\"}"; value="${value%\"}"
  value="${value#\'}"; value="${value%\'}"
  printf '%s' "$value"
}

if [ $# -eq 2 ]; then
  CERT_HOST="$1"
  CERT_DIR="$2"
  echo "Using the cert host and directory given on the command line."
elif [ $# -eq 0 ]; then
  if [ ! -f "$CONF" ]; then
    fail "No deploy/prep_deploy.conf. Create it once:" \
         "  cp prep_deploy.conf.example prep_deploy.conf   (then fill in CERT_HOST and CERT_DIR)" \
         "or pass both on the command line: $0 <cert-host> <remote-cert-dir>"
  fi
  CERT_HOST="$(conf_value CERT_HOST)"
  CERT_DIR="$(conf_value CERT_DIR)"
  [ -n "$CERT_HOST" ] || fail "CERT_HOST is missing or empty in $CONF."
  [ -n "$CERT_DIR" ] || fail "CERT_DIR is missing or empty in $CONF."
  echo "Using $CONF."
else
  fail "Usage: $0   (reads prep_deploy.conf)" \
       "   or: $0 <cert-host> <remote-cert-dir>"
fi
echo "  Cert host:      $CERT_HOST"
echo "  Cert directory: $CERT_DIR"

# --- 1. The certificate -------------------------------------------------

# Can we log in at all? Separate from the file checks below so a typo in
# the host name says so, instead of surfacing as a generic scp error.
echo
echo "Checking the connection to $CERT_HOST ..."
if ! SSH_ERR="$(ssh -o ConnectTimeout=10 "$CERT_HOST" true 2>&1 >/dev/null)"; then
  fail "Couldn't log in to '$CERT_HOST': ${SSH_ERR:-no error text}" \
       "Check the host name for typos (prep_deploy.conf's CERT_HOST, or the first argument)," \
       "that this Mac is on a network that can reach it, and that your SSH key is set up there."
fi

# Is the directory there, and can this account read the newest pair in
# it? The remote side prints one tagged line per finding (Q3D_...), so
# every problem is listed at once instead of one per run. Only tagged
# lines on stdout count: ssh's own warnings (e.g. OpenSSH 10's notice
# about a server without post-quantum key exchange) go to stderr, and
# anything a login script prints is untagged, so neither can be
# mistaken for a problem. The directory is passed as a positional
# argument to sh -c, single-quoted for the remote shell, so spaces or
# other characters in it need no escaping here.
echo "Checking $CERT_DIR on $CERT_HOST ..."
quoted_dir="'$(printf '%s' "$CERT_DIR" | sed "s/'/'\\\\''/g")'"
CHECK_ERR_FILE="$(mktemp)"
if ! REMOTE_CHECK="$(ssh -o ConnectTimeout=10 "$CERT_HOST" "sh -c '
  dir=\$1
  if [ ! -e \"\$dir\" ]; then echo Q3D_NODIR; exit 0; fi
  if [ ! -r \"\$dir\" ] || [ ! -x \"\$dir\" ]; then echo Q3D_DIRPERM \$(ls -ld \"\$dir\"); exit 0; fi
  cd \"\$dir\" || exit 0
  if echo 1 | sort -V >/dev/null 2>&1; then vsort=\"sort -V\"; else vsort=sort; fi
  fc=\$(ls fullchain*.pem 2>/dev/null | \$vsort | tail -n1)
  pk=\$(ls privkey*.pem 2>/dev/null | \$vsort | tail -n1)
  [ -n \"\$fc\" ] || echo Q3D_NOFILE fullchain*.pem
  [ -n \"\$pk\" ] || echo Q3D_NOFILE privkey*.pem
  for f in \$fc \$pk; do
    if [ -L \"\$f\" ] && [ ! -e \"\$f\" ]; then
      echo Q3D_BROKENLINK \"\$f\" \"\$(readlink \"\$f\")\"
    elif [ ! -r \"\$f\" ]; then
      echo Q3D_UNREADABLE \"\$f\"
      echo Q3D_INFO \$(ls -lL \"\$f\" 2>&1)
      [ -L \"\$f\" ] && echo Q3D_INFO \"(\$f is a link to \$(readlink \"\$f\"))\"
    fi
  done
  echo Q3D_PAIR \"\$fc\" \"\$pk\"
' sh $quoted_dir" 2>"$CHECK_ERR_FILE")"; then
  CHECK_ERR="$(cat "$CHECK_ERR_FILE")"; rm -f "$CHECK_ERR_FILE"
  fail "Couldn't run the file check on $CERT_HOST: ${CHECK_ERR:-no error text}"
fi
rm -f "$CHECK_ERR_FILE"

if echo "$REMOTE_CHECK" | grep -q '^Q3D_NODIR'; then
  fail "$CERT_DIR doesn't exist on $CERT_HOST." \
       "Check CERT_DIR for typos. On the cert host, 'sudo certbot certificates' lists each" \
       "certificate's path and expiry (inside a container, run it there)."
fi
if echo "$REMOTE_CHECK" | grep -q '^Q3D_DIRPERM'; then
  fail "The account you log in to $CERT_HOST as can't open $CERT_DIR:" \
       "  $(echo "$REMOTE_CHECK" | sed -n 's/^Q3D_DIRPERM //p')" \
       "Every directory on the way to it needs read and execute permission for that account."
fi
PROBLEMS=()
BROKEN_LINK=0
while IFS= read -r line; do
  case "$line" in
    Q3D_NOFILE*) PROBLEMS+=("No ${line#Q3D_NOFILE } in $CERT_DIR.") ;;
    Q3D_UNREADABLE*) PROBLEMS+=("Can't read ${line#Q3D_UNREADABLE } in $CERT_DIR - permission denied for the account you log in as.") ;;
    Q3D_INFO*) PROBLEMS+=("  ${line#Q3D_INFO }") ;;
    Q3D_BROKENLINK*)
      link="${line#Q3D_BROKENLINK }"
      PROBLEMS+=("${link%% *} in $CERT_DIR is a link to ${link#* }, which doesn't exist on $CERT_HOST.")
      BROKEN_LINK=1
      ;;
  esac
done <<< "$REMOTE_CHECK"
# certbot in a container: live/<domain>/ holds links that only resolve
# inside the container when they're absolute (/etc/letsencrypt/archive/...
# rather than ../../archive/...). archive/<domain>/ has the real files.
if [ "$BROKEN_LINK" -eq 1 ]; then
  fail "${PROBLEMS[@]}" \
       "If certbot runs in a container, that link is a path inside the container, not on the host." \
       "Point CERT_DIR at the archive directory next to live/ instead - the real, numbered files:" \
       "  CERT_DIR=$(echo "$CERT_DIR" | sed 's|/live/|/archive/|')"
fi
if [ "${#PROBLEMS[@]}" -gt 0 ]; then
  fail "${PROBLEMS[@]}" \
       "certbot recreates these files on every renewal, so a fix made by hand to the old" \
       "files doesn't carry over - see deploy/README.md's 'TLS certificate' section."
fi
PAIR_LINE="$(echo "$REMOTE_CHECK" | grep '^Q3D_PAIR ' | tail -n1 || true)"
if [ -z "$PAIR_LINE" ]; then
  fail "The file check on $CERT_HOST didn't report back as expected. It printed:" \
       "  $(echo "$REMOTE_CHECK" | head -n 5)"
fi
REMOTE_FULLCHAIN="$(echo "$PAIR_LINE" | awk '{print $2}')"
REMOTE_PRIVKEY="$(echo "$PAIR_LINE" | awk '{print $3}')"

echo "Fetching $REMOTE_FULLCHAIN and $REMOTE_PRIVKEY ..."
FETCH_TMP="$(mktemp -d)"
trap 'status=$?; rm -rf "$FETCH_TMP"; (exit $status); on_exit' EXIT
if ! SCP_ERR="$(scp -q "$CERT_HOST:$CERT_DIR/$REMOTE_FULLCHAIN" "$FETCH_TMP/fullchain.pem" 2>&1)" ||
   ! SCP_ERR="$(scp -q "$CERT_HOST:$CERT_DIR/$REMOTE_PRIVKEY" "$FETCH_TMP/privkey.pem" 2>&1)"; then
  fail "Copying the certificate from $CERT_HOST failed: ${SCP_ERR:-no error text}"
fi

# Do the two files belong together? Compares the public key inside each,
# which works for RSA and ECDSA keys alike, on OpenSSL and on the
# LibreSSL macOS ships.
cert_pub="$(openssl x509 -in "$FETCH_TMP/fullchain.pem" -noout -pubkey 2>/dev/null | openssl md5)" ||
  fail "$REMOTE_FULLCHAIN from $CERT_HOST isn't a readable certificate."
key_pub="$(openssl pkey -in "$FETCH_TMP/privkey.pem" -pubout 2>/dev/null | openssl md5)" ||
  fail "$REMOTE_PRIVKEY from $CERT_HOST isn't a readable private key."
if [ "$cert_pub" != "$key_pub" ]; then
  fail "$REMOTE_FULLCHAIN and $REMOTE_PRIVKEY on $CERT_HOST don't belong together." \
       "This can happen mid-renewal; wait a minute and run this again."
fi

CERT_END="$(openssl x509 -in "$FETCH_TMP/fullchain.pem" -noout -enddate | sed 's/^notAfter=//')"
CERT_SUBJECT="$(openssl x509 -in "$FETCH_TMP/fullchain.pem" -noout -subject | sed 's/^subject=[[:space:]]*//')"
if ! openssl x509 -in "$FETCH_TMP/fullchain.pem" -noout -checkend $((MIN_DAYS_LEFT * 86400)) >/dev/null; then
  fail "The certificate on $CERT_HOST ($CERT_SUBJECT) expires $CERT_END - less than $MIN_DAYS_LEFT days away." \
       "certbot renews at 30 days left, so either renewal is failing on the cert host or" \
       "CERT_DIR points at an old copy. 'certbot certificates' there shows which."
fi

mkdir -p cache/tls
OLD_END=""
if [ -f cache/tls/fullchain.pem ]; then
  OLD_END="$(openssl x509 -in cache/tls/fullchain.pem -noout -enddate 2>/dev/null | sed 's/^notAfter=//' || true)"
fi
cp "$FETCH_TMP/fullchain.pem" cache/tls/fullchain.pem
cp "$FETCH_TMP/privkey.pem" cache/tls/privkey.pem
chmod 600 cache/tls/privkey.pem
echo "Certificate and key match: $CERT_SUBJECT, expires $CERT_END"
if [ -n "$OLD_END" ] && [ "$OLD_END" != "$CERT_END" ]; then
  echo "  (replaces the cached one that expired $OLD_END)"
fi

# --- 2. The code --------------------------------------------------------

cd ..
if ! git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  fail "$(pwd) isn't a git repository - can't git pull. Is this a real clone of queue3d?"
fi
# A deploy machine shouldn't hold uncommitted work; pulling over it would
# hide that something unexpected is going on.
if [ -n "$(git status --porcelain)" ]; then
  fail "This checkout has uncommitted changes - refusing to git pull over them." \
       "Commit, stash, or discard them first, then run this again."
fi
echo
echo "Pulling the latest code ($(git branch --show-current))..."
# --ff-only: this machine only deploys what's been pushed elsewhere, so a
# divergence means something unexpected happened; stop rather than make
# a surprise merge commit.
git pull --ff-only || fail "git pull --ff-only failed - see the messages above."
cd deploy

# --- 3. The offline bundle ----------------------------------------------

# The pull can bring in a new requirements.txt, and the Pi installs Python
# packages only from cache/wheels, so the cache is refreshed every time.
# A field upgrade to 9.2.0 once failed on a wheel cache last fetched for
# 8.x. Cheap to re-run: anything already cached is skipped.
echo
echo "Refreshing the offline bundle (wheels, OrcaSlicer, .debs) for this code..."
./fetch_bundle_assets.sh || fail "fetch_bundle_assets.sh failed - see the messages above."

show_success
