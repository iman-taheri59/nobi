#!/usr/bin/env bash
# Update an existing Nobi install on an ArvanCloud cloud VM (Ubuntu 24.04).
#
# The installer (scripts/deploy_arvan.sh) leaves the update as three commands in
# the guide. This is those three commands, plus the four things a human does
# around them: see what is about to land, refuse to destroy local edits, prove
# the service actually came back, and say how to get out if it did not.
#
#   sudo bash scripts/update_arvan.sh              # show what is incoming, then ask
#   sudo bash scripts/update_arvan.sh --check      # fetch refs, then check without changing checkout or stash
#   sudo bash scripts/update_arvan.sh --yes        # unattended, no prompt
#   sudo bash scripts/update_arvan.sh --reset      # disabled; requires separate manual recovery
#   sudo bash scripts/update_arvan.sh --force      # disabled; cannot bypass preflight
#   sudo bash scripts/update_arvan.sh --backup     # state_backup.py snapshot of the 3 databases first
#   sudo bash scripts/update_arvan.sh --verify     # then run check_deploy.py
#   sudo bash scripts/update_arvan.sh --verify --public https://capoy.ir
#       # the public check only means something if it is pointed at the public
#       # URL; without it `readonly`/`reads`/`tls` are skipped, not passed
#   sudo bash scripts/update_arvan.sh --public https://nobi.example.ir   # same, with a URL
#   sudo bash scripts/update_arvan.sh --keep-local-edits   # save+stash an edit the update rewrites
#
# It never touches /etc/nobi/nobi.env, the data directory, or the firewall. The
# service is restarted, so plan a minute of downtime.
#
# Safe to re-run: every step checks first, and an already-current install is a
# no-op that says so rather than restarting for nothing.
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/nobi}"
DATA_DIR="${DATA_DIR:-/srv/nobi-data}"
ENV_FILE="${ENV_FILE:-/etc/nobi/nobi.env}"
SERVICE_USER="${SERVICE_USER:-nobi}"
SERVICE="${SERVICE:-nobi}"
BRANCH="${BRANCH:-main}"
#: Git remote name to fetch from. Defaults to "origin"; overridable so a
#: mirror-based install can point elsewhere without editing the script.
REMOTE="${REMOTE:-origin}"
#: The exact ref to install. Empty means "whatever origin/$BRANCH is now".
#: The deploy workflow validates a tag and then this script used to check out
#: origin/main regardless — so a release could ship code that was never the
#: tagged commit, and the workflow's version assertion would only notice after
#: the fact, if at all.
REF=""
# Where the installer puts the root-owned pieces. Overridable so a non-standard
# install — and the test suite, which has no /etc to write to — can point elsewhere.
UNIT_DIR="${UNIT_DIR:-/etc/systemd/system}"
SHARE_DIR="${SHARE_DIR:-/usr/local/share/nobi-installer}"
LIBEXEC_DIR="${LIBEXEC_DIR:-/usr/local/libexec}"
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:8000/api/health}"
HEALTH_WAIT="${HEALTH_WAIT:-30}"
PUBLIC_URL="${PUBLIC_URL:-}"

#: Allow a unit/template in the checkout to be installed as root without the
#: extra step. Off by default: the checkout is owned by the service user, so a
#: file there is not evidence of what root should run.
ACCEPT_UNIT_CHANGE=0
#: Save a local edit to a patch and stash it, instead of refusing the update.
#: The deploy workflow passes this: an unattended run cannot answer a prompt, and
#: the box is the only place that edit exists.
STASH_EDITS=0
DO_CHECK=0
DO_RESET=0
DO_BACKUP=0
DO_VERIFY=0
ASSUME_YES=0
ALLOW_DIRTY=0

c_ok=$'\033[32m'; c_bad=$'\033[31m'; c_warn=$'\033[33m'; c_off=$'\033[0m'
step() { printf '\n%s==> %s%s\n' "$c_ok" "$*" "$c_off"; }
warn() { printf '%s  !  %s%s\n' "$c_warn" "$*" "$c_off"; }
die()  { printf '%s  x  %s%s\n' "$c_bad" "$*" "$c_off" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }
runas() { sudo -u "$SERVICE_USER" -- "$@"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --check)   DO_CHECK=1; shift ;;
    --reset)   DO_RESET=1; shift ;;
    --backup)  DO_BACKUP=1; shift ;;
    --verify)  DO_VERIFY=1; shift ;;
    --yes|-y)  ASSUME_YES=1; shift ;;
    --force)   ALLOW_DIRTY=1; shift ;;
    --accept-unit-change) ACCEPT_UNIT_CHANGE=1; shift ;;
    --keep-local-edits) STASH_EDITS=1; shift ;;
    --public)  PUBLIC_URL="${2:-}"; DO_VERIFY=1; shift 2 ;;
    --ref)     REF="${2:-}"; shift 2 ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    *) die "unknown argument: $1 (--help lists them)" ;;
  esac
done

# Destructive reset/clean could erase untracked or ignored data. Fail closed.
[ "$DO_RESET" -eq 0 ] || die "--reset is disabled: destructive reset/clean requires manual recovery"
[ "$ALLOW_DIRTY" -eq 0 ] || die "--force is disabled: preflight protections cannot be bypassed"

# --------------------------------------------------------------------------- #
# 0. Preconditions — fail here, before anything is touched
# --------------------------------------------------------------------------- #
step "checking the machine"
[ "$(id -u)" -eq 0 ] || die "run me with sudo: sudo bash $0"
[ -d "$APP_DIR/.git" ] || die "no git checkout at $APP_DIR — run scripts/deploy_arvan.sh first"
[ -x "$APP_DIR/.venv/bin/python" ] || die "no venv at $APP_DIR/.venv — run scripts/deploy_arvan.sh first"
id "$SERVICE_USER" >/dev/null 2>&1 || die "service user $SERVICE_USER does not exist"
# The service must exist, and this is how it is asked. `systemctl show` takes no
# pipeline, so it cannot be broken by `set -o pipefail` turning an early
# `grep -q` exit into SIGPIPE (141) — which made a *present* unit look absent.
# It also returns non-zero when systemd does not know the unit, which is the
# existence test, and it is the same call the v2.0.3 upgrade tool uses.
if ! systemctl show "${SERVICE}.service" -p Id --value >/dev/null 2>&1 \
   && [ ! -f "$UNIT_DIR/${SERVICE}.service" ]; then
  # Capture first, then filter. A plain `grep` reads all of its input, so there
  # is no early exit and no SIGPIPE; `grep -q` is what caused the bug.
  UNIT_LIST="$(systemctl list-unit-files --no-legend 2>/dev/null || true)"
  near="$(printf '%s\n' "$UNIT_LIST" | awk '{print $1}' | grep -iE 'nobi' | sort -u || true)"
  printf '\n%s  x  systemd does not know %s.service.%s\n' "$c_bad" "$SERVICE" "$c_off" >&2
  if [ -n "$near" ]; then
    printf '     units that do look like nobi:\n' >&2
    printf '%s\n' "$near" | sed 's/^/       /' >&2
    printf '     re-run with: SERVICE=<name> %s\n' "$0" >&2
  else
    printf '     nothing matches "nobi" at all. Check that the install is on this\n' >&2
    printf '     host (APP_DIR=%s) and that the unit is installed:\n' "$APP_DIR" >&2
    printf '       ls -l %s/ | grep -i nobi\n' "$UNIT_DIR" >&2
    printf '       systemctl list-unit-files | grep -i nobi\n' >&2
  fi
  exit 1
fi
have git || die "git is not installed"
have python3 || die "python3 is required for non-mutating preflight"
have curl || die "curl is not installed (the health check needs it)"

# Ownership repair is deferred until after a requested backup. --check only reports it.
VENV_NEEDS_CHOWN=0
if [ -n "$(find "$APP_DIR/.venv" ! -user "$SERVICE_USER" -print -quit 2>/dev/null)" ]; then
  VENV_NEEDS_CHOWN=1
  warn "$APP_DIR/.venv has files not owned by $SERVICE_USER; repair deferred until after backup step (if requested)"
fi

# --------------------------------------------------------------------------- #
# 1. Where we are, before anything moves
# --------------------------------------------------------------------------- #
step "recording the current state"
OLD_SHA="$(runas git -C "$APP_DIR" rev-parse HEAD)"
OLD_VER="$(runas git -C "$APP_DIR" describe --tags --always 2>/dev/null || echo "$OLD_SHA")"
RUNNING_VER="$(curl -fsS --max-time 3 "$HEALTH_URL" 2>/dev/null \
  | runas "$APP_DIR/.venv/bin/python" -c 'import json,sys; print(json.load(sys.stdin).get("version","?"))' 2>/dev/null \
  || echo "(service not answering)")"
printf '    commit  %s\n' "$OLD_SHA"
printf '    tag     %s\n' "$OLD_VER"
printf '    /api/health reports version %s\n' "$RUNNING_VER"
if [ "$RUNNING_VER" != "(service not answering)" ] && [ "$RUNNING_VER" != "?" ]; then
  # `git describe` says `v2.3.2`; /api/health says `2.3.2`. Compare without the
  # prefix on either side, or every healthy install is warned about.
  #
  # `--always` is a trap for this comparison: where no tag is reachable,
  # `describe` answers `v2.5.8-8-ga5d559b` — a *commit id*, not a version — and
  # string-comparing that with `2.5.8` accuses a perfectly healthy install of
  # having half-applied. Measured on capoy.ir, 17 Nov: the checkout was exactly
  # the running release, and the log said so wrongly. Non-tag describes end in
  # `-N-g<sha>`; those are commits, and a commit is not a version.
  DESCRIBED="${OLD_VER#v}"
  case "$DESCRIBED" in
    *-g[0-9a-f]*) DESCRIBED="" ;;
  esac
  if [ -z "$DESCRIBED" ]; then
    printf '    (the checkout is not a tagged commit; the version above is what the service reports)\n'
  else
    case "${RUNNING_VER#v}" in
      "$DESCRIBED") printf '    (the running service matches the checkout)\n' ;;
      *) warn "the service runs $RUNNING_VER but the checkout is at $OLD_VER — a previous update may have half-applied" ;;
    esac
  fi
fi

# --------------------------------------------------------------------------- #
# 2. Fetch, and show exactly what is about to land
# --------------------------------------------------------------------------- #
step "fetching from origin"
# Fetching only writes refs under .git; the checkout is untouched. It is the one
# thing --check also does, because you cannot see what is incoming without it.
# A failed fetch has a handful of causes and they need different answers. The
# old message guessed at one of them ("if the repository is private, add
# credentials"); measured on capoy.ir, 17 Nov, the cause was a tag that had been
# re-pointed on the remote, and the guess sent the operator to the wrong place.
#
# So: run it again out loud, and let the classification start with what git said.
# Each pattern below is a message git actually prints (checked against the
# binaries on a 24.04 box); the catch-all is not "something went wrong" but the
# most common real cause — github.com not being reachable from the box, which is
# the normal state of an Iranian host and has nothing to do with a dirty tag or a
# private repository.
fetch_or_die() {
  FETCH_OUT="$(runas git -C "$APP_DIR" "$@" 2>&1)" && return 0
  printf '    from %s, git said:\n' "$(runas git -C "$APP_DIR" remote get-url "$REMOTE" 2>/dev/null || echo "$REMOTE")"
  printf '%s\n' "$FETCH_OUT" | sed 's/^/      | /'
  case "$FETCH_OUT" in
    *"would clobber existing tag"*|*"rejected"*"tag"*|*"already exists"*)
      die "a tag on the remote no longer matches the tag in $APP_DIR, so git
    refuses to overwrite it. Nothing was changed. Either bring that tag in line
    by hand:
        sudo -u $SERVICE_USER git -C $APP_DIR fetch --tags --force origin
    or tell the service user to stop keeping local tags:
        sudo -u $SERVICE_USER git -C $APP_DIR config remote.origin.tagOpt --no-tags" ;;
    *"timed out"*|*"Could not resolve host"*|*"Network is unreachable"*|\
    *"Connection refused"*|*"Connection reset"*|*"Temporary failure in name resolution"*|\
    *"Connection closed"*|*"early EOF"*|*"RPC failed"*|*"unable to access"*|*"gnutls"*|\
    *"OpenSSL"*|*"SSL"*|*"The requested URL returned error: 5"*)
      die "cannot reach $REMOTE from this host, and that is a network problem, not
    a git one. Nothing was changed. github.com is routinely unreachable from an
    Iranian server; the ordinary fix is to fetch through a route that works and
    let this script install what is already fetched:
        sudo -u $SERVICE_USER git -C $APP_DIR remote -v          # what it fetches from
        sudo -u $SERVICE_USER git -C $APP_DIR fetch --dry-run origin # is it reachable
        # if it is not, fetch on a host that can reach github, then either
        #   * point the remote at a mirror/over SSH tunnel for one run:
        #       sudo -u $SERVICE_USER git -C $APP_DIR remote set-url origin <mirror>
        #   * or bring the objects across from the runner:
        #       rsync -a --exclude objects/ /opt/nobi/.git/ deploy@host:/opt/nobi/.git/
        #       rsync -a /opt/nobi/.git/objects/ deploy@host:/opt/nobi/.git/objects/
        # The update needs no fetch at all once origin/$BRANCH is current: --ref
        # resolves against what is already in .git." ;;
    *"Authentication failed"*|*"Permission denied"*|*"could not read Username"*|\
    *"terminal prompts disabled"*|*"Repository not found"*)
      die "the remote refused this host's credentials — a different problem from
    the network, and the only case that has an authentication answer. Nothing was
    changed:
        sudo -u $SERVICE_USER git -C $APP_DIR fetch origin $BRANCH" ;;
    *)
      die "git fetch failed, for the reason printed above — and it is not one this
    script can name. Nothing was changed. The repo may be unreachable from this
    host; check with: sudo -u $SERVICE_USER git -C $APP_DIR fetch --dry-run origin" ;;
  esac
}
fetch_or_die fetch --quiet --tags origin "$BRANCH"

# `--ref v2.5.7` pins the checkout to the release that was validated. Without
# it the fetch below resolves `origin/$BRANCH`, which can be minutes — or a
# merge — ahead of the tag the workflow just proved. A tag is not a branch:
# prefer the tag object, fall back to the peeled commit.
if [ -n "$REF" ]; then
  TARGET="${REF}^{commit}"
  if ! runas git -C "$APP_DIR" rev-parse --verify --quiet "$TARGET" >/dev/null; then
    fetch_or_die fetch --quiet origin "+refs/tags/$REF:refs/tags/$REF"
  fi
  runas git -C "$APP_DIR" rev-parse --verify --quiet "$TARGET" >/dev/null \
    || die "ref $REF does not exist in $APP_DIR after fetching it"
  REMOTE_SHA="$(runas git -C "$APP_DIR" rev-parse "$TARGET")"
  REF_LABEL="$REF"
else
  REMOTE_SHA="$(runas git -C "$APP_DIR" rev-parse "origin/$BRANCH")"
  REF_LABEL="origin/$BRANCH"
fi
# A checkout at origin/main is not the same as a *service* at that version. On a
# host that had been reset to a new commit without ever restarting, the process
# was still serving 2.0.3 while the code on disk said 2.0.10 — and the script
# answered "already up to date" and exited 0, which is the one answer that is
# both true and useless. So the early exit is conditional on the service
# agreeing with the checkout, not just on the ref.
STALE_SERVICE=0
if [ "$REMOTE_SHA" = "$OLD_SHA" ]; then
  CHECKOUT_VER="$(runas git -C "$APP_DIR" show "HEAD:VERSION" 2>/dev/null | tr -d '[:space:]' || true)"
  if [ -n "$CHECKOUT_VER" ] && [ "$RUNNING_VER" != "$CHECKOUT_VER" ] \
     && [ "$RUNNING_VER" != "(service not answering)" ] && [ "$RUNNING_VER" != "?" ]; then
    step "the checkout is current, but the service is not"
    printf '    %s is at origin/%s (%s)\n' "$APP_DIR" "$BRANCH" "${OLD_SHA:0:7}"
    warn "the running service is on $RUNNING_VER; the code on disk is $CHECKOUT_VER"
    warn "nothing to pull — what it needs is the restart at the end of this run"
    STALE_SERVICE=1
  else
    step "already up to date"
    printf '    %s is at origin/%s (%s)\n' "$APP_DIR" "$BRANCH" "${OLD_SHA:0:7}"
    if [ "$DO_VERIFY" -eq 1 ]; then
      printf '    --verify was asked for, so the checks still run\n'
    else
      exit 0
    fi
  fi
else
  printf '    incoming: %s -> %s\n' "${OLD_SHA:0:7}" "${REMOTE_SHA:0:7}"
  echo
  echo "    what lands:"
  runas git -C "$APP_DIR" --no-pager log --oneline --no-decorate \
    "$OLD_SHA..$REMOTE_SHA" | sed 's/^/      /'
  echo
  # The version the operator will end up on, read from the incoming tree rather
  # than guessed from the tag list.
  NEW_VER="$(runas git -C "$APP_DIR" show "$REMOTE_SHA:VERSION" 2>/dev/null | tr -d '[:space:]' || true)"
  [ -n "$NEW_VER" ] && printf '    VERSION after the update: %s\n' "$NEW_VER"
fi

# --------------------------------------------------------------------------- #
# 3. Non-mutating preflight for the exact target
# --------------------------------------------------------------------------- #
# `git merge --ff-only --no-commit` IS NOT a dry run: an FF moves HEAD even
# with --no-commit, and merge --abort cannot undo it. read-tree --dry-run asks
# Git to validate index/worktree updates without changing either. A tag deploy
# must check REMOTE_SHA, not origin/main, which may contain unrelated changes.
STATUS="$(runas git -C "$APP_DIR" --no-optional-locks status --porcelain --untracked-files=normal)" || die "cannot read checkout status"
BLOCKING="$(printf '%s\n' "$STATUS" | grep -v '^?? ' || true)"
PENDING_STASH=0
GUARD_DIRTY=0
GUARD="$(runas git -C "$APP_DIR" read-tree --dry-run -m -u HEAD "$REMOTE_SHA" 2>&1)" \
  || GUARD_DIRTY=1

# read-tree accepts overwriting ignored files. The actual update uses
# --no-overwrite-ignore; reject possible ignored collisions here as well.
# --directory collapses big ignored caches instead of listing every file.
IGNORED_GUARD="$(runas python3 - "$APP_DIR" "$REMOTE_SHA" <<'PY'
import os
import subprocess
import sys

repo, target = sys.argv[1:]
def paths(*args):
    return set(filter(None, subprocess.check_output(
        ["git", "-C", repo, *args]).split(b"\0")))

targets = paths("ls-tree", "-r", "-z", "--name-only", target)
ignored = {x.rstrip(b"/") for x in paths(
    "ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z")}
untracked = {x.rstrip(b"/") for x in paths(
    "ls-files", "--others", "--exclude-standard", "--directory", "-z")}

def prefixes(path):
    parts = path.split(b"/")
    return (b"/".join(parts[:i]) for i in range(1, len(parts) + 1))

for label, candidates in (("ignored", ignored), ("untracked", untracked)):
    collision = next((p for p in targets if any(q in candidates for q in prefixes(p))), None)
    if collision is None:
        collision = next((p for p in candidates if any(q in targets for q in prefixes(p))), None)
    if collision is not None:
        print(label + " path may be overwritten:", repr(os.fsdecode(collision)))
        sys.exit(1)
PY
)" || { printf '%s\n' "$IGNORED_GUARD"; die "untracked/ignored path collision or failed preflight; checkout and stash unchanged"; }

if [ -z "$REF" ] && ! runas git -C "$APP_DIR" merge-base --is-ancestor HEAD "$REMOTE_SHA"; then
  die "history diverged; refusing a non-fast-forward update"
fi

if [ "$GUARD_DIRTY" -eq 1 ]; then
  printf '    git preflight said:\n%s\n' "$GUARD"
  if [ "$DO_CHECK" -eq 1 ]; then
    die "refusing to update a checkout with local changes or colliding paths; --check never stashes or modifies them"
  elif [ "$STASH_EDITS" -eq 1 ] && [ -n "$BLOCKING" ]; then
    # Saving and stashing are deferred until after a requested backup. Even then,
    # re-check after the stash: an untracked collision must never be discarded.
    PENDING_STASH=1
    warn "conflicting tracked edits will be saved and stashed after the backup step (if requested)"
  else
    die "refusing to update a checkout with local changes or colliding paths; review or use --keep-local-edits for tracked edits"
  fi
elif [ -n "$BLOCKING" ]; then
  printf '    local changes in files this update does not rewrite (kept):\n%s\n' "$BLOCKING"
fi
LEFTOVER="$(printf '%s\n' "$STATUS" | grep '^?? ' || true)"
if [ -n "$LEFTOVER" ]; then
  printf '    untracked files (kept):\n%s\n' "$LEFTOVER"
fi

# Committed local work is invisible to `status --porcelain`, and `--reset` throws
# it away just the same. Measured here: a diverged checkout with one local commit
# fast-forward-refuses (correct), then --reset drops that commit with no warning
# at all. So count it and say so, before the question is asked.
AHEAD="$(runas git -C "$APP_DIR" rev-list --count "origin/$BRANCH..HEAD" 2>/dev/null || echo 0)"
if [ "${AHEAD:-0}" -gt 0 ]; then
  warn "$AHEAD local commit(s) on $BRANCH that origin does not have:"
  runas git -C "$APP_DIR" --no-pager log --oneline --no-decorate \
    "origin/$BRANCH..HEAD" | sed 's/^/      /'
  warn "inspect these commits before proceeding; a fast-forward cannot discard them"
fi

if [ "$DO_CHECK" -eq 1 ]; then
  step "--check: checkout and stash unchanged (git fetch may update refs)"
  printf '    to apply: sudo bash %s\n' "$(basename "$0")"
  exit 0
fi

# --------------------------------------------------------------------------- #
# 4. Ask, unless told not to
# --------------------------------------------------------------------------- #
if [ "$ASSUME_YES" -eq 0 ]; then
  step "about to update $APP_DIR and restart $SERVICE"
  if [ "$STALE_SERVICE" -eq 1 ]; then
    printf '    no new code to pull; this restarts the service onto the code already here\n'
  fi
  printf '    a minute of downtime; /etc/nobi/nobi.env is not touched\n'
  printf '    continue? [y/N] '
  read -r reply || reply=""
  case "$reply" in
    y|Y|yes|YES) ;;
    *) printf '    stopped. Nothing was changed.\n'; exit 0 ;;
  esac
fi

# --------------------------------------------------------------------------- #
# 5. Backup first, if asked — the guide's own procedure, not a new one
# --------------------------------------------------------------------------- #
if [ "$DO_BACKUP" -eq 1 ]; then
  step "backing up the state databases"
  # The guide's own procedure: scripts/state_backup.py snapshots journal, auth
  # and live execution through SQLite's online backup API. A tar of the data
  # directory was tried first and failed on a live host — the candle cache is
  # rewritten while tar reads it, and a raw copy of a database that is being
  # written is not a consistent snapshot anyway. The cache is rebuildable and
  # is deliberately not part of the backup; .env and keys never were.
  BACKUP_DIR="${BACKUP_DIR:-$DATA_DIR/backup}"
  backup_env=()
  if [ -r "$ENV_FILE" ]; then
    while IFS= read -r line; do
      case "$line" in
        NBX_JOURNAL_DB=*|NBX_AUTH_DB=*|NBX_LIVE_DB=*) backup_env+=("$line") ;;
      esac
    done < "$ENV_FILE"
  fi
  BACKUP_JOURNAL="$DATA_DIR/journal.db"; BACKUP_AUTH="$DATA_DIR/auth.db"
  BACKUP_LIVE="$DATA_DIR/live_execution.db"
  for kv in "${backup_env[@]}"; do
    case "$kv" in
      NBX_JOURNAL_DB=*) BACKUP_JOURNAL="${kv#NBX_JOURNAL_DB=}" ;;
      NBX_AUTH_DB=*)    BACKUP_AUTH="${kv#NBX_AUTH_DB=}" ;;
      NBX_LIVE_DB=*)    BACKUP_LIVE="${kv#NBX_LIVE_DB=}" ;;
    esac
  done
  mkdir -p "$BACKUP_DIR" && chmod 700 "$BACKUP_DIR"
  chown "$SERVICE_USER" "$BACKUP_DIR" 2>/dev/null || true
  backup_out="$(runas "$APP_DIR/.venv/bin/python" "$APP_DIR/scripts/state_backup.py" backup \
      --output "$BACKUP_DIR" --journal "$BACKUP_JOURNAL" --auth "$BACKUP_AUTH" \
      --live "$BACKUP_LIVE" 2>&1)" \
    || die "backup failed — stopping before the update
    $backup_out
    The three databases must exist and be non-empty; check NBX_JOURNAL_DB,
    NBX_AUTH_DB and NBX_LIVE_DB in $ENV_FILE."
  printf '    %s\n' "$backup_out"
  warn "this is a snapshot, not a tested restore. Keep a copy somewhere else too."
fi

# Refuse an intervening HEAD change instead of updating the wrong starting tree.
[ "$(runas git -C "$APP_DIR" rev-parse HEAD)" = "$OLD_SHA" ] \
  || die "HEAD changed after preflight; stop and inspect before retrying"
if [ "$VENV_NEEDS_CHOWN" -eq 1 ]; then
  chown -R "$SERVICE_USER:$SERVICE_USER" "$APP_DIR/.venv"
  printf '    venv ownership fixed after backup step\n'
fi

# If requested, preserve conflicting tracked edits only AFTER the state backup.
# `--check` has already returned above and never reaches this block.
if [ "$PENDING_STASH" -eq 1 ]; then
  STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
  PATCH="$(mktemp "${DATA_DIR%/}/local-edits-${STAMP}-XXXXXXXX.patch")" || die "cannot create patch"
  chmod 600 "$PATCH"
  runas git -C "$APP_DIR" diff --binary HEAD > "$PATCH" || die "cannot save local patch; no stash performed"
  chown "$SERVICE_USER" "$PATCH" || die "cannot give patch to service user; no stash performed"
  STASH_BEFORE="$(runas git -C "$APP_DIR" rev-parse -q --verify refs/stash 2>/dev/null || true)"
  runas git -C "$APP_DIR" stash push --quiet -m "nobi update $STAMP (--keep-local-edits)" \
    || die "could not stash edits; saved patch retained at $PATCH"
  STASH_AFTER="$(runas git -C "$APP_DIR" rev-parse -q --verify refs/stash 2>/dev/null || true)"
  [ -n "$STASH_AFTER" ] && [ "$STASH_AFTER" != "$STASH_BEFORE" ] \
    || die "stash did not create a new entry; saved patch retained at $PATCH"
  printf '    local edits saved in %s and stash %s\n' "$PATCH" "$STASH_AFTER"
  warn "the stash is not automatically reapplied; review it before applying"
  GUARD="$(runas git -C "$APP_DIR" read-tree --dry-run -m -u HEAD "$REMOTE_SHA" 2>&1)" \
    || die "checkout still conflicts after stash: $GUARD; edits remain in $PATCH and stash $STASH_AFTER"
fi

# --------------------------------------------------------------------------- #
# 6. The update itself
# --------------------------------------------------------------------------- #
step "updating the checkout"
# `--ref` pins to a commit that may not be on $BRANCH at all, so the fast-forward
# test does not apply to it: a detached checkout of the exact tag is the whole
# point. Everything else keeps the branch behaviour it had.
if [ -n "$REF" ]; then
  runas git -C "$APP_DIR" checkout --no-overwrite-ignore --quiet --detach "$REMOTE_SHA" \
    || die "cannot check out $REF ($REMOTE_SHA); inspect checkout and any saved stash"
  printf '    checked out %s at %s (detached)\n' "$REF" "${REMOTE_SHA:0:7}"

else
  runas git -C "$APP_DIR" merge --no-overwrite-ignore --ff-only "$REMOTE_SHA" >/dev/null \
    || die "fast-forward refused — history has diverged. Inspect and preserve local work before manual recovery
    with: sudo -u $SERVICE_USER git -C $APP_DIR log --oneline --graph --all | head -30"
  printf '    fast-forwarded to %s\n' "$(runas git -C "$APP_DIR" rev-parse --short HEAD)"
fi
NEW_SHA="$(runas git -C "$APP_DIR" rev-parse HEAD)"
# The pin is only worth anything if it held: say so, or stop.
if [ -n "$REF" ] && [ "$NEW_SHA" != "$REMOTE_SHA" ]; then
  die "checkout is at ${NEW_SHA:0:7} but $REF is ${REMOTE_SHA:0:7} — refusing to continue"
fi

step "installing python dependencies"
# As the service user, not as root: a root-owned file in the venv breaks the
# next update, and step 0 already repaired any that an older run left behind.
runas "$APP_DIR/.venv/bin/python" -m pip install --quiet --upgrade pip
runas "$APP_DIR/.venv/bin/python" -m pip install --quiet \
  -r "$APP_DIR/server/requirements.txt" \
  || die "pip install failed — the checkout is already at $NEW_SHA.
    Restart is still pending: sudo systemctl restart $SERVICE"
runas "$APP_DIR/.venv/bin/python" -c 'import fastapi, uvicorn, pandas; print("    deps import ok")'

# --------------------------------------------------------------------------- #
# 7. Root-owned pieces the installer put outside the app tree
# --------------------------------------------------------------------------- #
# A hardening change to nobi.service or the installer helper is invisible to a
# plain `git pull`: the running unit is the copy in /etc, not the one in the
# checkout. Without this step such a fix never reaches a deployed host.
step "checking the installed systemd unit and helper files"
refresh_unit=0
aux_pending=0
# The checkout is chowned to the service user ($SERVICE_USER), and this script
# runs as root. Installing a unit *from the checkout* therefore lets a
# compromised service account choose what root executes on the next deploy:
# write deploy/nobi.service, wait for the update, and daemon-reload runs it.
# The installer already treats its own templates as untrusted for this reason
# ("Templates MUST NOT be read from the checkout"). A unit change is now a
# deliberate, separate step instead of a side effect of `git pull`.
#
# Which units: the service this script is about, plus every *.service / *.timer
# in deploy/ that is ALREADY INSTALLED on this host. The second half is not
# decoration. On 29 December 2026 release 3.3.3 added `--paper` to
# deploy/nobi-state-backup.service; that deploy printed `unit unchanged`,
# because this step only ever compared $SERVICE.service, and the box kept
# running the previous ExecStart for a timer nobody looks at until the nightly
# job fails to include the file it was written to protect. The same silent
# drift applies to the archive watchdog and every other timer in deploy/.
#
# Two rules keep the fix from becoming a new risk:
#   * a unit that is not installed here is never created — installing is the
#     installer's job, and enabling a timer is a decision, not a side effect;
#   * a unit that IS installed is only replaced with --accept-unit-change, the
#     same gate the service unit has always used.
#: Override to restrict the step, e.g. AUX_UNITS="nobi-state-backup.service".
#: Unset or empty means "discover from the checkout".
aux_list="${AUX_UNITS-}"
if [ -z "${AUX_UNITS-}" ]; then
  for f in "$APP_DIR"/deploy/*.service "$APP_DIR"/deploy/*.timer; do
    [ -f "$f" ] || continue
    name="$(basename "$f")"
    [ "$name" = "$SERVICE.service" ] && continue
    aux_list="$aux_list $name"
  done
fi

for unit_file in "$SERVICE.service" $aux_list; do
  src="$APP_DIR/deploy/$unit_file"
  dst="$UNIT_DIR/$unit_file"
  if [ ! -f "$src" ]; then
    # A unit the release does not ship cannot be compared at all.
    [ "$unit_file" = "$SERVICE.service" ] && warn "deploy/$unit_file is missing from the checkout"
    continue
  fi
  unit_differs=0
  if [ -f "$dst" ]; then
    if ! cmp -s "$src" "$dst"; then
      unit_differs=1
      printf '    the installed %s differs from deploy/%s\n' "$unit_file" "$unit_file"
    else
      printf '    %s unchanged\n' "$unit_file"
    fi
  else
    unit_differs=2
    if [ "$unit_file" = "$SERVICE.service" ]; then
      warn "no $dst — one has to be installed"
    fi
  fi
  if [ "$unit_differs" -eq 1 ]; then
    printf '\n  Proposed change to %s/%s (checkout -> /etc):\n' "$APP_DIR/deploy" "$unit_file"
    diff -u "$dst" "$src" 2>/dev/null | sed 's/^/    /' | head -60 || true
    printf '\n'
    if [ "$ACCEPT_UNIT_CHANGE" -eq 1 ]; then
      # `daemon-reload` follows in step 8, which is what makes this take effect
      # for a unit that systemd already has loaded.
      install -m 644 "$src" "$dst"
      printf '    installed the new %s\n' "$unit_file"
      if [ "$unit_file" = "$SERVICE.service" ]; then
        refresh_unit=1
      fi
    else
      aux_pending=$((aux_pending + 1))
      warn "NOT installing $unit_file. Review the diff above, then re-run with --accept-unit-change."
    fi
  elif [ "$unit_differs" -eq 2 ] && [ "$unit_file" = "$SERVICE.service" ]; then
    # Nothing to protect: there is no installed unit to overwrite, and refusing
    # here would leave a host that cannot be installed at all.
    refresh_unit=1
    printf '    installing the unit (no existing one to preserve)\n'
  elif [ "$unit_differs" -eq 2 ]; then
    # An auxiliary unit this host never installed. Creating it here would enable
    # something (a timer, a watchdog) as a side effect of an update.
    printf '    %s is not installed on this host; not creating it\n' "$unit_file"
  fi
done

if [ "$aux_pending" -gt 0 ]; then
  warn "$aux_pending installed unit(s) kept their current version — the service still runs,"
  warn "but they are not the ones this release ships. Re-run with --accept-unit-change."
fi

# Same trust question for the other root-owned copies. A root helper taken from
# a service-writable directory is the escalation this step exists to avoid, so
# these follow the same gate as the unit rather than refreshing silently.
root_pending=0
if [ -d "$SHARE_DIR" ]; then
  for f in nobi.service nginx.conf; do
    [ -f "$APP_DIR/deploy/$f" ] || continue
    cmp -s "$APP_DIR/deploy/$f" "$SHARE_DIR/$f" && continue
    if [ "$ACCEPT_UNIT_CHANGE" -eq 1 ]; then
      # No `-o root -g root`: this script already refuses to run as anything but
      # root, so install creates them root-owned anyway. Spelling it out only
      # breaks the test run, which has no root to chown to.
      install -m 0444 "$APP_DIR/deploy/$f" "$SHARE_DIR/$f"
      printf '    refreshed installer template %s\n' "$f"
    else
      root_pending=$((root_pending + 1))
      warn "installer template $f differs; not refreshing without --accept-unit-change"
    fi
  done
fi
if [ -f "$LIBEXEC_DIR/nobi-privileged-helper" ] \
   && ! cmp -s "$APP_DIR/deploy/nobi-privileged-helper" "$LIBEXEC_DIR/nobi-privileged-helper"; then
  if [ "$ACCEPT_UNIT_CHANGE" -eq 1 ]; then
    install -m 0755 "$APP_DIR/deploy/nobi-privileged-helper" \
      "$LIBEXEC_DIR/nobi-privileged-helper"
    printf '    refreshed the privileged helper\n'
  else
    root_pending=$((root_pending + 1))
    warn "the privileged helper differs; not refreshing without --accept-unit-change"
  fi
fi
if [ "$root_pending" -gt 0 ]; then
  warn "$root_pending root-owned file(s) left at their current version — the service is unaffected,"
  warn "but a hardening change to them will not take effect until they are refreshed deliberately."
fi

if [ "$refresh_unit" -eq 1 ]; then
  # The two paths that installed nothing inline: a host with no unit at all, and
  # the accepted-diff case above (this copy is then a no-op, and cheap).
  install -m 644 "$APP_DIR/deploy/$SERVICE.service" "$UNIT_DIR/$SERVICE.service"
  mkdir -p "$DATA_DIR"   # ReadWritePaths must exist or the unit fails to start
  printf '    %s is installed\n' "$SERVICE.service"
fi

# --------------------------------------------------------------------------- #
# 8. Restart and prove it
# --------------------------------------------------------------------------- #
step "restarting $SERVICE"
systemctl daemon-reload
systemctl enable "$SERVICE" >/dev/null 2>&1 || true
systemctl restart "$SERVICE"

up=0
for i in $(seq 1 "$HEALTH_WAIT"); do
  if curl -fsS --max-time 2 "$HEALTH_URL" >/dev/null 2>&1; then
    printf '    answered on %s after %ss\n' "$HEALTH_URL" "$i"
    up=1; break
  fi
  sleep 1
done

if [ "$up" -ne 1 ]; then
  step "the service did not come back"
  journalctl -u "$SERVICE" -n 40 --no-pager || true
  cat <<TXT

  The update itself succeeded — the checkout is at $NEW_SHA and the
  dependencies installed. What failed is the start.

  To go back to what was running:
    sudo -u $SERVICE_USER git -C $APP_DIR reset --hard $OLD_SHA
    sudo systemctl restart $SERVICE

  Before you do, read the log above. The most common cause is the
  NBX_TRUSTED_PROXIES / NBX_API_TOKEN guard in $ENV_FILE: the new version
  saw an incomplete environment, not a broken one.
TXT
  exit 1
fi

# --------------------------------------------------------------------------- #
# 9. What only a human can finish
# --------------------------------------------------------------------------- #
step "update complete"
printf '    %s -> %s\n' "${OLD_SHA:0:7}" "${NEW_SHA:0:7}"
[ -n "${NEW_VER:-}" ] && printf '    VERSION %s\n' "$NEW_VER"

if [ "$DO_VERIFY" -eq 1 ]; then
  step "verifying the deployment"
  # The checker reads the configuration from files, and the values that matter
  # live in the unit's EnvironmentFile — which is root-owned. `sudo` resets the
  # environment, so exporting here would not survive the hop; instead read the
  # file as root and hand the NBX_* pairs to `env`, which sets them for the
  # checker. `_cfg` puts an exported variable above the files, exactly as the app
  # does, so this is the same precedence the service resolves.
  verify_env=()
  if [ -r "$ENV_FILE" ]; then
    while IFS= read -r pair || [ -n "$pair" ]; do
      case "$pair" in ''|\#*) continue ;; NBX_*=*) verify_env+=("$pair") ;; esac
    done < "$ENV_FILE"
  fi
  if [ ${#verify_env[@]} -gt 0 ]; then
    printf '    with %d NBX_* setting(s) from %s\n' "${#verify_env[@]}" "$ENV_FILE"
  else
    warn "no NBX_* settings readable in $ENV_FILE — the checker will see the defaults"
  fi
  if [ -n "$PUBLIC_URL" ]; then
    runas env "${verify_env[@]}" "$APP_DIR/.venv/bin/python" \
      "$APP_DIR/scripts/check_deploy.py" --public "$PUBLIC_URL"
  else
    runas env "${verify_env[@]}" "$APP_DIR/.venv/bin/python" \
      "$APP_DIR/scripts/check_deploy.py"
  fi
else
  cat <<TXT

  Now re-run the deployment verification (guide §۸):
    sudo -u $SERVICE_USER $APP_DIR/.venv/bin/python $APP_DIR/scripts/check_deploy.py \\
        --public https://YOUR.DOMAIN

  Exit code 0 with "accounts: 1 account(s), 1 owner(s)" and
  "readonly: anonymous POST -> 401" is the result you want.

  Rollback, if something is wrong later:
    sudo -u $SERVICE_USER git -C $APP_DIR reset --hard $OLD_SHA
    sudo systemctl restart $SERVICE
TXT
fi
