# mypy: check_untyped_defs = False
"""Real-Git regressions for updater preflight: no checkout or stash on --check."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "update_arvan.sh"
pytestmark = pytest.mark.skipif(os.name != "posix" or not shutil.which("bash"), reason="requires bash and git")


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True, encoding="utf-8").stdout.strip()


def commit(repo, message):
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
        "commit", "-qm", message)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    git(r, "config", "user.name", "Test")
    git(r, "config", "user.email", "test@example.invalid")
    (r / "change.txt").write_text("old\n", encoding="utf-8")
    (r / "keep.txt").write_text("keep\n", encoding="utf-8")
    (r / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
    old = commit(r, "old")
    (r / "change.txt").write_text("new\n", encoding="utf-8")
    (r / "incoming.txt").write_text("upstream\n", encoding="utf-8")
    git(r, "add", "-f", "change.txt", "incoming.txt")
    (r / "ignored.txt").write_text("upstream ignored name\n", encoding="utf-8")
    git(r, "add", "-f", "ignored.txt")
    git(r, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "new")
    target = git(r, "rev-parse", "HEAD")
    git(r, "update-ref", "refs/remotes/origin/main", target)
    git(r, "checkout", "--quiet", "--detach", old)
    return r, old, target


def guard(repo, target, *, check=1, keep=0):
    text = SCRIPT.read_text(encoding="utf-8")
    start = text.index('STATUS="$(runas git -C "$APP_DIR" --no-optional-locks status --porcelain')
    end = text.index("# Committed local work", start)
    block = text[start:end]
    harness = (
        'set -eu\nrunas() { "$@"; }\n'
        'warn() { printf "WARN %s\\n" "$*"; }\n'
        'die() { printf "DIE %s\\n" "$*" >&2; exit 1; }\n'
        f'APP_DIR={str(repo)!r}\nDATA_DIR={str(repo.parent)!r}\n'
        f'REMOTE_SHA={target!r}\nREMOTE=origin\nBRANCH=main\nSERVICE_USER=user\nREF=vtest\n'
        f'DO_RESET=0\nALLOW_DIRTY=0\nASSUME_YES=1\nDO_CHECK={check}\nSTASH_EDITS={keep}\n'
        + block
    )
    return subprocess.run(["bash", "-c", harness], capture_output=True, text=True, timeout=30, encoding="utf-8")


def snapshot(repo):
    return (git(repo, "rev-parse", "HEAD"), git(repo, "status", "--porcelain"),
            git(repo, "ls-files", "--stage"), git(repo, "stash", "list"),
            (repo / ".git" / "index").read_bytes())


def test_check_clean_fast_forward_never_moves_head_or_worktree(repo):
    r, _old, target = repo
    before = snapshot(r)
    result = guard(r, target)
    assert result.returncode == 0, result.stderr
    assert snapshot(r) == before
    assert (r / "change.txt").read_text(encoding="utf-8") == "old\n"


def test_check_keep_edits_never_stashes_or_writes_patch(repo):
    r, _, target = repo
    (r / "change.txt").write_text("local edit\n", encoding="utf-8")
    before = snapshot(r)
    result = guard(r, target, keep=1)
    assert result.returncode != 0
    assert snapshot(r) == before
    assert (r / "change.txt").read_text(encoding="utf-8") == "local edit\n"
    assert not list(r.parent.glob("local-edits-*.patch"))


def test_check_untracked_collision_fails_without_mutation(repo):
    r, _, target = repo
    (r / "incoming.txt").write_text("local untracked\n", encoding="utf-8")
    before = snapshot(r)
    result = guard(r, target)
    assert result.returncode != 0
    assert snapshot(r) == before
    assert (r / "incoming.txt").read_text(encoding="utf-8") == "local untracked\n"


def test_check_ignored_collision_fails_without_mutation(repo):
    r, _, target = repo
    (r / "ignored.txt").write_text("local ignored\n", encoding="utf-8")
    before = snapshot(r)
    result = guard(r, target)
    assert result.returncode != 0
    assert snapshot(r) == before
    assert (r / "ignored.txt").read_text(encoding="utf-8") == "local ignored\n"


def test_preflight_compares_actual_ref_not_origin_main(repo):
    r, old, _ = repo
    (r / "change.txt").write_text("local edit\n", encoding="utf-8")
    before = snapshot(r)
    result = guard(r, old)
    assert result.returncode == 0, result.stderr
    assert snapshot(r) == before


def test_unrelated_tracked_and_untracked_files_are_preserved(repo):
    r, _, target = repo
    (r / "keep.txt").write_text("unrelated edit\n", encoding="utf-8")
    (r / "local-data.txt").write_text("untracked\n", encoding="utf-8")
    before = snapshot(r)
    result = guard(r, target)
    assert result.returncode == 0, result.stderr
    assert snapshot(r) == before
    assert (r / "keep.txt").read_text(encoding="utf-8") == "unrelated edit\n"
    assert (r / "local-data.txt").read_text(encoding="utf-8") == "untracked\n"


def test_check_staged_conflict_does_not_modify_index(repo):
    r, _, target = repo
    (r / "change.txt").write_text("staged edit\n", encoding="utf-8")
    git(r, "add", "change.txt")
    before = snapshot(r)
    result = guard(r, target, keep=1)
    assert result.returncode != 0
    assert snapshot(r) == before
    assert git(r, "show", ":change.txt") == "staged edit"


def test_ignored_unrelated_file_is_allowed_and_preserved(repo):
    r, _, target = repo
    (r / ".git" / "info" / "exclude").write_text("other-ignored.txt\n", encoding="utf-8")
    (r / "other-ignored.txt").write_text("important cache\n", encoding="utf-8")
    before = snapshot(r)
    result = guard(r, target)
    assert result.returncode == 0, result.stderr
    assert snapshot(r) == before
    assert (r / "other-ignored.txt").read_text(encoding="utf-8") == "important cache\n"


def test_ignored_directory_collision_is_detected(repo):
    r, _, target = repo
    # ignored directory at a path the target needs as a regular file
    (r / ".git" / "info" / "exclude").write_text("incoming.txt/\n", encoding="utf-8")
    (r / "incoming.txt").mkdir()
    (r / "incoming.txt" / "valuable").write_text("keep\n", encoding="utf-8")
    before = snapshot(r)
    result = guard(r, target)
    assert result.returncode != 0
    assert snapshot(r) == before
    assert (r / "incoming.txt" / "valuable").read_text(encoding="utf-8") == "keep\n"


def test_real_keep_defers_stash_until_after_backup_and_preserves_index(repo):
    r, _, target = repo
    (r / "change.txt").write_text("staged state\n", encoding="utf-8")
    git(r, "add", "change.txt")
    (r / "change.txt").write_text("staged and working state\n", encoding="utf-8")
    text = SCRIPT.read_text(encoding="utf-8")
    start = text.index('STATUS="$(runas git -C "$APP_DIR" --no-optional-locks status --porcelain')
    end = text.index("# Committed local work", start)
    block = text[start:end]
    stash_start = text.index('# If requested, preserve conflicting tracked edits only AFTER')
    stash_end = text.index('# 6. The update itself', stash_start)
    stash = text[stash_start:stash_end]
    harness = (
        'set -eu\nrunas() { "$@"; }\n'
        'warn() { printf "WARN %s\\n" "$*"; }\n'
        'die() { printf "DIE %s\\n" "$*" >&2; exit 1; }\n'
        f'APP_DIR={str(r)!r}\nDATA_DIR={str(r.parent)!r}\nREMOTE_SHA={target!r}\n'
        f'SERVICE_USER={__import__("getpass").getuser()!r}\nREF=vtest\n'
        'DO_RESET=0\nALLOW_DIRTY=0\nASSUME_YES=1\nDO_CHECK=0\nSTASH_EDITS=1\n'
        + block
        + '\n[ -z "$(git -C "$APP_DIR" stash list)" ] || exit 23\n'
        + 'test -z "$(find "$DATA_DIR" -maxdepth 1 -name \"local-edits-*.patch\" -print)" || exit 24\n'
        + 'printf "backup complete\\n"\n' + stash
    )
    result = subprocess.run(["bash", "-c", harness], capture_output=True, text=True, timeout=30, encoding="utf-8")
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'backup complete' in result.stdout
    assert git(r, "show", "stash^2:change.txt") == "staged state"
    assert git(r, "show", "stash:change.txt") == "staged and working state"
    patch = next(r.parent.glob("local-edits-*.patch"))
    assert "staged and working state" in patch.read_text(encoding="utf-8")
    assert patch.stat().st_mode & 0o077 == 0
    assert git(r, "rev-parse", "HEAD") != target


def test_live_preflight_does_not_stash_before_a_failed_backup(repo):
    r, _, target = repo
    (r / "change.txt").write_text("local edit\n", encoding="utf-8")
    before = snapshot(r)
    result = guard(r, target, check=0, keep=1)
    # Guard has only planned a stash; an actual failed backup exits before stash.
    assert result.returncode == 0, result.stderr
    assert snapshot(r) == before
    assert not list(r.parent.glob("local-edits-*.patch"))


def test_non_fast_forward_branch_is_refused_without_mutation(repo):
    r, _, target = repo
    (r / "keep.txt").write_text("local commit\n", encoding="utf-8")
    commit(r, "local")
    text = SCRIPT.read_text(encoding="utf-8")
    start = text.index('STATUS="$(runas git -C "$APP_DIR" --no-optional-locks status --porcelain')
    end = text.index("# Committed local work", start)
    block = text[start:end]
    harness = (
        'set -eu\nrunas() { "$@"; }\nwarn() { :; }\n'
        'die() { echo "DIE $*" >&2; exit 1; }\n'
        f'APP_DIR={str(r)!r}\nREMOTE_SHA={target!r}\nREF=\n'
        'DO_RESET=0\nALLOW_DIRTY=0\nDO_CHECK=1\nSTASH_EDITS=0\n' + block
    )
    before = snapshot(r)
    result = subprocess.run(["bash", "-c", harness], capture_output=True, text=True, timeout=30, encoding="utf-8")
    assert result.returncode != 0
    assert 'history diverged' in result.stderr
    assert snapshot(r) == before


@pytest.fixture
def full_install(tmp_path):
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    git(upstream, "init", "-q", "-b", "main")
    (upstream / "VERSION").write_text("1.0\n", encoding="utf-8")
    (upstream / "product.txt").write_text("old\n", encoding="utf-8")
    (upstream / ".gitignore").write_text(".venv/\nlate.txt\n", encoding="utf-8")
    (upstream / "deploy").mkdir()
    (upstream / "deploy" / "nobi.service").write_text("unit\n", encoding="utf-8")
    # An auxiliary unit, the shape that drifted on 29 Dec 2026: the release's
    # copy changed, the installed one did not.
    (upstream / "deploy" / "nobi-state-backup.service").write_text(
        "backup unit, no --paper\n", encoding="utf-8")
    old = commit(upstream, "old")
    install = tmp_path / "install"
    subprocess.run(["git", "clone", "-q", str(upstream), str(install)], check=True)
    (upstream / "VERSION").write_text("2.0\n", encoding="utf-8")
    (upstream / "product.txt").write_text("new\n", encoding="utf-8")
    (upstream / "late.txt").write_text("upstream ignored-name\n", encoding="utf-8")
    git(upstream, "add", "-f", "late.txt")
    target = commit(upstream, "new")
    git(upstream, "tag", "v2")
    bins = tmp_path / "bin"
    bins.mkdir()
    def exe(name, content):
        p = bins / name
        p.write_text("#!/bin/bash\nset -e\n" + content + "\n", encoding="utf-8")
        p.chmod(0o755)
    exe("id", 'if [ "$1" = "-u" ]; then echo 0; else /usr/bin/id "$@"; fi')
    exe("sudo", 'shift 3; exec "$@"')
    exe("systemctl", 'echo "systemctl $*" >> "$EVENTS"; exit 0')
    exe("curl", 'echo \'{"version":"1.0"}\'')
    exe("chown", 'echo "chown $*" >> "$EVENTS"')
    shim = install / ".venv" / "bin" / "python"
    shim.parent.mkdir(parents=True)
    shim.write_text('''#!/bin/bash
set -e
if [ "$1" = "-m" ] && [ "$2" = "pip" ]; then echo pip >> "$EVENTS"; exit 0; fi
if [[ "$1" = */scripts/state_backup.py ]]; then
  echo "backup $(git -C "$APP_DIR" rev-parse HEAD)" >> "$EVENTS"
  if [ "${BACKUP_FAIL:-0}" = 1 ]; then exit 1; fi
  if [ "${LATE_COLLISION:-0}" = 1 ]; then echo "precious late data" > "$APP_DIR/late.txt"; fi
  echo "synthetic backup created"
  exit 0
fi
if [ "$1" = "-c" ] && [[ "$2" = 'import fastapi'* ]]; then echo imports-ok; exit 0; fi
exec /usr/bin/python3 "$@"
''', encoding="utf-8")
    shim.chmod(0o755)
    data, unit = tmp_path / "data", tmp_path / "units"
    data.mkdir()
    unit.mkdir()
    (unit / "nobi.service").write_text("unit\n", encoding="utf-8")
    events = tmp_path / "events"
    env = dict(os.environ, PATH=f"{bins}:{os.environ['PATH']}", APP_DIR=str(install),
               DATA_DIR=str(data), UNIT_DIR=str(unit), SERVICE_USER=__import__('getpass').getuser(),
               ENV_FILE=str(tmp_path / "no-env"), EVENTS=str(events),
               SHARE_DIR=str(tmp_path / "no-share"), LIBEXEC_DIR=str(tmp_path / "no-libexec"))
    def run(*args, **extra):
        return subprocess.run(["bash", str(SCRIPT), *args], env={**env, **extra},
                              capture_output=True, text=True, timeout=30, encoding="utf-8")
    return install, data, events, old, target, run


def test_full_check_fetches_but_never_updates_or_stashes(full_install):
    install, data, events, _old, target, run = full_install
    (install / "product.txt").write_text("local edit\n", encoding="utf-8")
    before = snapshot(install)
    result = run("--check", "--keep-local-edits", "--ref", "v2")
    assert result.returncode != 0, result.stdout + result.stderr
    assert snapshot(install) == before
    assert git(install, "rev-parse", "origin/main") == target
    assert not list(data.glob("local-edits-*.patch"))
    assert (install / "product.txt").read_text(encoding="utf-8") == "local edit\n"
    assert not events.exists() or "backup " not in events.read_text(encoding="utf-8")


def test_full_deploy_backs_up_before_git_and_stash(full_install):
    install, data, events, old, target, run = full_install
    (install / "product.txt").write_text("local edit\n", encoding="utf-8")
    result = run("--yes", "--backup", "--keep-local-edits", "--ref", "v2")
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"backup {old}" in events.read_text(encoding="utf-8")
    assert git(install, "rev-parse", "HEAD") == target
    assert git(install, "show", "stash:product.txt") == "local edit"
    assert "local edit" in next(data.glob("local-edits-*.patch")).read_text(encoding="utf-8")
    assert "systemctl restart nobi" in events.read_text(encoding="utf-8")


def test_full_failed_backup_does_not_stash_or_advance(full_install):
    install, data, events, _old, _target, run = full_install
    (install / "product.txt").write_text("local edit\n", encoding="utf-8")
    before = snapshot(install)
    result = run("--yes", "--backup", "--keep-local-edits", "--ref", "v2", BACKUP_FAIL="1")
    assert result.returncode != 0
    assert snapshot(install) == before
    assert not list(data.glob("local-edits-*.patch"))
    assert "systemctl restart" not in events.read_text(encoding="utf-8")


def test_full_late_ignored_collision_survives_and_stops_checkout(full_install):
    install, _data, events, old, _target, run = full_install
    result = run("--yes", "--backup", "--ref", "v2", LATE_COLLISION="1")
    assert result.returncode != 0, result.stdout + result.stderr
    assert git(install, "rev-parse", "HEAD") == old
    assert (install / "late.txt").read_text(encoding="utf-8") == "precious late data\n"
    assert f"backup {old}" in events.read_text(encoding="utf-8")
    assert "systemctl restart" not in events.read_text(encoding="utf-8")


def test_full_destructive_options_refused_before_fetch(full_install):
    install, _data, _events, old, _target, run = full_install
    for option in ("--reset", "--force"):
        result = run("--check", option)
        assert result.returncode != 0
        assert "disabled" in result.stderr
        assert git(install, "rev-parse", "origin/main") == old


def test_full_check_clean_does_not_move_head(full_install):
    install, _data, _events, _old, target, run = full_install
    before = snapshot(install)
    result = run("--check", "--ref", "v2")
    assert result.returncode == 0, result.stdout + result.stderr
    assert snapshot(install) == before
    assert git(install, "rev-parse", "origin/main") == target
    assert "git fetch may update refs" in result.stdout
    assert (install / "product.txt").read_text(encoding="utf-8") == "old\n"


def test_full_check_validates_requested_tag_not_newer_main(full_install):
    install, _, _, _old, _target, run = full_install
    upstream = install.parent / "upstream"
    (upstream / "only-on-main.txt").write_text("newer\n", encoding="utf-8")
    third = commit(upstream, "newer main")
    (install / "only-on-main.txt").write_text("valuable local\n", encoding="utf-8")
    before = snapshot(install)
    result = run("--check", "--ref", "v2")
    assert result.returncode == 0, result.stdout + result.stderr
    assert git(install, "rev-parse", "origin/main") == third
    assert snapshot(install) == before
    assert (install / "only-on-main.txt").read_text(encoding="utf-8") == "valuable local\n"


def test_full_branch_late_ignored_collision_is_not_overwritten(full_install):
    install, _, events, old, _, run = full_install
    result = run("--yes", "--backup", LATE_COLLISION="1")
    assert result.returncode != 0, result.stdout + result.stderr
    assert git(install, "rev-parse", "HEAD") == old
    assert (install / "late.txt").read_text(encoding="utf-8") == "precious late data\n"
    assert "systemctl restart" not in events.read_text(encoding="utf-8")


def test_full_ignored_collision_with_other_edit_never_stashes(full_install):
    install, data, events, _old, _, run = full_install
    # Collision is unrelated to a separate tracked edit; saving the latter
    # cannot fix it and should not be attempted before returning an error.
    (install / "deploy" / "nobi.service").write_text("local unit edit\n", encoding="utf-8")
    (install / "late.txt").write_text("ignored local data\n", encoding="utf-8")
    before = snapshot(install)
    result = run("--yes", "--backup", "--keep-local-edits", "--ref", "v2")
    assert result.returncode != 0
    assert snapshot(install) == before
    assert not list(data.glob("local-edits-*.patch"))
    assert (install / "late.txt").read_text(encoding="utf-8") == "ignored local data\n"
    assert not events.exists() or "backup " not in events.read_text(encoding="utf-8")


def test_full_untracked_collision_with_other_edit_never_stashes(full_install):
    install, data, events, _old, _, run = full_install
    upstream = install.parent / "upstream"
    (upstream / "new-untracked.txt").write_text("upstream\n", encoding="utf-8")
    commit(upstream, "add path")
    (install / "new-untracked.txt").write_text("precious local\n", encoding="utf-8")
    (install / "deploy" / "nobi.service").write_text("local unit edit\n", encoding="utf-8")
    before = snapshot(install)
    result = run("--yes", "--backup", "--keep-local-edits")
    assert result.returncode != 0
    assert snapshot(install) == before
    assert (install / "new-untracked.txt").read_text(encoding="utf-8") == "precious local\n"
    assert not list(data.glob("local-edits-*.patch"))
    assert not events.exists() or "backup " not in events.read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# An auxiliary unit is as invisible to `git pull` as the service unit
# --------------------------------------------------------------------------- #
# Release 3.3.3 added `--paper` to deploy/nobi-state-backup.service. The box
# kept the old ExecStart and the deploy log said `unit unchanged`, because the
# step compared only $SERVICE.service. These three tests are the behaviour that
# was missing: report, gate, and never create what was never installed.

def _aux(install, unit, text="aux unit\n"):
    """Ship `unit` in the checkout and install `text` as the installed copy."""
    (install / "deploy" / unit).write_text(text, encoding="utf-8")


def test_a_differing_auxiliary_unit_is_reported_and_not_installed_without_the_flag(full_install):
    install, _data, _events, _old, _target, run = full_install
    unit_dir = install.parent / "units"
    _aux(install, "nobi-state-backup.service", "backup unit, with --paper\n")
    (unit_dir / "nobi-state-backup.service").write_text("backup unit, no --paper\n",
                                                       encoding="utf-8")

    result = run("--yes", "--backup", "--ref", "v2", AUX_UNITS="nobi-state-backup.service")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "differs from deploy/nobi-state-backup.service" in result.stdout
    # The change is shown before the decision, and the decision is "refuse".
    assert "+backup unit, with --paper" in result.stdout
    assert "NOT installing nobi-state-backup.service" in result.stdout
    assert (unit_dir / "nobi-state-backup.service").read_text(
        encoding="utf-8") == "backup unit, no --paper\n"


def test_an_accepted_auxiliary_unit_change_is_installed_and_reloaded(full_install):
    install, _data, events, _old, _target, run = full_install
    unit_dir = install.parent / "units"
    _aux(install, "nobi-state-backup.service", "backup unit, with --paper\n")
    (unit_dir / "nobi-state-backup.service").write_text("backup unit, no --paper\n",
                                                       encoding="utf-8")

    result = run("--yes", "--backup", "--accept-unit-change", "--ref", "v2",
                 AUX_UNITS="nobi-state-backup.service")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "installed the new nobi-state-backup.service" in result.stdout
    assert (unit_dir / "nobi-state-backup.service").read_text(
        encoding="utf-8") == "backup unit, with --paper\n"
    # systemd only notices because step 8 reloads; the install alone is a file.
    assert "systemctl daemon-reload" in events.read_text(encoding="utf-8")


def test_an_auxiliary_unit_that_is_not_installed_is_never_created(full_install):
    """Enabling a timer is a decision. An update is not that decision."""
    install, _data, _events, _old, _target, run = full_install
    unit_dir = install.parent / "units"
    _aux(install, "nobi-archive-watchdog.timer", "timer\n")
    _aux(install, "nobi-state-backup.service", "backup unit\n")
    assert not (unit_dir / "nobi-state-backup.service").exists()

    result = run("--yes", "--backup", "--accept-unit-change", "--ref", "v2")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "nobi-state-backup.service is not installed on this host; not creating it" in result.stdout
    assert not (unit_dir / "nobi-state-backup.service").exists()


def test_an_unchanged_auxiliary_unit_says_so(full_install):
    install, _data, _events, _old, _target, run = full_install
    unit_dir = install.parent / "units"
    _aux(install, "nobi-state-backup.service", "same\n")
    (unit_dir / "nobi-state-backup.service").write_text("same\n", encoding="utf-8")

    result = run("--yes", "--backup", "--ref", "v2", AUX_UNITS="nobi-state-backup.service")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "nobi-state-backup.service unchanged" in result.stdout
    assert "NOT installing" not in result.stdout
