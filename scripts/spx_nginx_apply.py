#!/usr/bin/env python3
"""
SPARXSTAR EVENT HORIZON v2.1
Copyright (c) 2026 Starisian Technologies. All Rights Reserved.
Proprietary / Closed Source.

SPARXSTAR Event Horizon - Safe download and apply helpers
Shared by update_bots.py and update_cloudflare.py. Not run directly, but it
must be installed in the same directory as both scripts.

A live config file is only ever replaced after:
  1. nginx itself reports (nginx -T) that it loads that file, and
  2. nginx -t passes with the new content in place of the live file.
Step 2 runs in a private mount namespace: the staged file is bind-mounted over
the live path for that one nginx -t process, so the live file is untouched
until the test has passed. This needs root and util-linux (unshare, mount).
"""

import fcntl
import http.client
import os
import re
import shutil
import subprocess
import tempfile
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

# cron's default PATH omits the sbin directories where nginx is installed.
_ENV = {
    **os.environ,
    "PATH": os.environ.get("PATH", "/usr/bin:/bin") + ":/usr/local/sbin:/usr/sbin:/sbin",
}
NGINX = ["nginx"]
LOCK_FILE = "/run/spx-nginx-update.lock"

_USER_AGENT = (
    "Mozilla/5.0 (compatible; SPARXSTAR/2.0; "
    "+https://github.com/Starisian-Technologies/sparxstar-event-horizon)"
)

# Arguments: staged live [staged live ...] -- command...
_SANDBOX = (
    'while [ "$1" != -- ]; do mount --bind "$1" "$2" || exit 125; shift 2; done; '
    'shift; exec "$@"'
)


class UpdateError(Exception):
    """The update was abandoned; the live config is unchanged."""


@contextmanager
def update_lock() -> Iterator[None]:
    """Let only one update script run at a time.

    Both scripts rewrite the logic file, so the lock must be held from before
    the first read until after the swap. Otherwise one undoes the other.
    """
    with open(LOCK_FILE, "a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def fetch_lines(url: str) -> list[str]:
    """Download *url* and return its non-empty, non-comment lines."""
    if not url.startswith("https://"):
        raise UpdateError(f"Only HTTPS URLs are accepted: {url}")
    request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            if not response.url.startswith("https://"):
                raise UpdateError(f"{url} redirected to a non-HTTPS URL: {response.url}")
            text = response.read().decode("utf-8", errors="replace")
    except (OSError, http.client.HTTPException) as exc:
        raise UpdateError(f"Could not fetch {url}: {exc}") from exc
    lines = (line.strip() for line in text.splitlines())
    return [line for line in lines if line and not line.startswith("#")]


def _run(command: list[str]) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            command, env=_ENV, capture_output=True, text=True, errors="replace",
            timeout=120, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise UpdateError(f"Could not run {command[0]}: {exc}") from exc


def loaded_files() -> set[Path]:
    """Return every config file the live nginx configuration loads."""
    result = _run([*NGINX, "-T"])
    if result.returncode != 0:
        raise UpdateError(
            "The live nginx config already fails its own test; fix that first.\n"
            + result.stderr.strip()
        )
    names = re.findall(r"^# configuration file (.+):$", result.stdout, re.MULTILINE)
    return {Path(name).resolve() for name in names}


def require_loaded(path: str, loaded: set[Path]) -> Path:
    """Resolve *path*, refusing anything nginx does not read."""
    target = Path(path).resolve()
    if not target.is_file():
        raise UpdateError(f"Output file not found: {target}")
    if target not in loaded:
        raise UpdateError(f"nginx does not load {target}; refusing to write to it.")
    return target


def _stage(target: Path, content: str) -> Path:
    """Write *content* beside *target* with the same owner and mode."""
    # Hidden and not *.conf, so no nginx include glob can pick it up.
    fd, name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".new", dir=target.parent)
    staged = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        info = target.stat()
        os.chown(staged, info.st_uid, info.st_gid)
        shutil.copymode(target, staged)
    except BaseException:
        staged.unlink(missing_ok=True)
        raise
    return staged


def backup_path(target: Path) -> Path:
    """Where the previous version of *target* is kept."""
    return target.with_name(f".{target.name}.bak")


def _test(staged: dict[Path, Path]) -> None:
    """Run nginx -t as if each staged file were already live."""
    pairs = [str(p) for target, new in staged.items() for p in (new, target)]
    result = _run(
        ["unshare", "--mount", "--propagation", "private",
         "sh", "-c", _SANDBOX, "sh", *pairs, "--", *NGINX, "-t"]
    )
    if result.returncode != 0:
        raise UpdateError(
            "The new config did not pass nginx -t; the previous files stay live.\n"
            + result.stderr.strip()
        )


def _restore(target: Path) -> bool:
    """Put the backup of *target* back, keeping the backup. True on success."""
    staged = None
    try:
        # Copy, then rename, so the backup itself survives.
        staged = _stage(target, backup_path(target).read_text(encoding="utf-8"))
        os.replace(staged, target)
    except OSError:
        if staged:
            staged.unlink(missing_ok=True)
        return False
    return True


def _swap(staged: dict[Path, Path]) -> None:
    """Back up and replace every target, or put them all back."""
    replaced = []
    try:
        for target in staged:
            shutil.copy2(target, backup_path(target))
        for target, new in staged.items():
            os.replace(new, target)
            replaced.append(target)
    except OSError as exc:
        failed = [str(target) for target in replaced if not _restore(target)]
        if failed:
            raise UpdateError(
                f"Could not write the new config: {exc}\n"
                f"Restore these by hand from their .bak files: {', '.join(failed)}"
            ) from exc
        raise


def apply(updates: dict[Path, str]) -> None:
    """Test all *updates* together, then swap them in. All or nothing."""
    staged: dict[Path, Path] = {}
    try:
        for target, content in updates.items():
            if content != target.read_text(encoding="utf-8"):
                staged[target] = _stage(target, content)
        if not staged:
            print("  → Already up to date.", flush=True)
            return
        _test(staged)
        _swap(staged)
        for target in staged:
            print(f"  → Updated: {target} (previous: {backup_path(target)})", flush=True)
    except OSError as exc:
        raise UpdateError(f"Could not write the new config: {exc}") from exc
    finally:
        for new in staged.values():
            new.unlink(missing_ok=True)
