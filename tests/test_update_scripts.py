"""
SPARXSTAR EVENT HORIZON v2.1
Copyright (c) 2026 Starisian Technologies. All Rights Reserved.
Proprietary / Closed Source.

SPARXSTAR Event Horizon - Update Script Tests
Runs update_bots.py and update_cloudflare.py against a real nginx with a
throwaway config tree. Only the downloads are faked. Must run as root, like the
scripts themselves: sudo python3 -m pytest tests/test_update_scripts.py
"""
import multiprocessing
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))

import spx_nginx_apply
import update_bots
import update_cloudflare

BOTS = [f"spxtestbot{i:03d}" for i in range(150)]
V4 = ["203.0.112.0/20", "198.51.100.0/22"]
V6 = ["2001:db8::/32"]
CHROME = update_bots.BROWSER_USER_AGENTS[0]

# What the previous update_bots.py appended on every run.
LEGACY_BLOCK = """
# Bad User Agents (auto-generated — do not edit manually)
# Run: python scripts/update_bots.py  to refresh.

# Empty UA filtering (delegated to spx_empty_ua_is_bad map)
map $http_user_agent $spx_bad_bot_part1 {
    default 0;
    "~*(oldbot)" 1;
}

# Aggregated Bad Bot Map
map "$spx_bad_bot_part1$spx_empty_ua_is_bad" $spx_bad_bot {
    default 0;
    "~1" 1;
}
"""


class Site:
    """A throwaway nginx config tree built from the files this repo ships."""

    def __init__(self, root: Path):
        self.root = root
        self.conf_d = root / "conf.d"
        self.main = root / "nginx.conf"
        self.logic = self.conf_d / "000-spx-horizon-logic.conf"
        self.trust = self.conf_d / "spx-cloudflare-trust.conf"
        self.conf_d.mkdir()
        shutil.copy(REPO / "nginx/maps/spx-high-risk-geo.map", root / "geo.map")
        (root / "secret.conf").write_text('"test-worker-secret" 1;\n')
        logic = (REPO / "nginx/conf.d/000-spx-horizon-logic.conf").read_text()
        logic = logic.replace("/etc/nginx/maps/high-risk-geo.map", f"{root}/geo.map")
        logic = logic.replace("/etc/nginx/secrets/worker-secret.conf", f"{root}/secret.conf")
        self.logic.write_text(logic)
        shutil.copy(REPO / "nginx/conf.d/spx-cloudflare-trust.conf", self.trust)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        # The second set_real_ip_from lets tests pose as a remote visitor.
        self.main.write_text(
            f"pid {root}/nginx.pid;\nerror_log {root}/error.log;\nevents {{}}\n"
            f"http {{\n access_log off;\n set_real_ip_from 127.0.0.1;\n"
            f" include {self.conf_d}/*.conf;\n"
            f" server {{ listen 127.0.0.1:{self.port};\n"
            f'  location / {{ add_header X-Blocked "$spx_final_decision" always; return 200; }}\n'
            f" }}\n}}\n"
        )

    def nginx(self, *args: str) -> None:
        subprocess.run([*spx_nginx_apply.NGINX, *args], check=True, env=spx_nginx_apply._ENV)

    def blocked(self, user_agents: list[str]) -> list[bool]:
        """Return the live firewall decision for a visitor with each User-Agent."""
        self.nginx()
        try:
            results = []
            for agent in user_agents:
                request = urllib.request.Request(
                    f"http://127.0.0.1:{self.port}/",
                    headers={"User-Agent": agent, "CF-Connecting-IP": "8.8.8.8"},
                )
                with urllib.request.urlopen(request, timeout=5) as response:
                    results.append(response.headers["X-Blocked"] == "1")
            return results
        finally:
            self.nginx("-s", "quit")
            deadline = time.monotonic() + 5
            while (self.root / "nginx.pid").exists() and time.monotonic() < deadline:
                time.sleep(0.05)

    def snapshot(self) -> dict[str, bytes]:
        """Every file except the two that nginx -t itself creates."""
        return {
            str(p): p.read_bytes()
            for p in self.root.rglob("*")
            if p.is_file() and p.name not in ("error.log", "nginx.pid")
        }


@pytest.fixture
def site(tmp_path, tmp_path_factory, monkeypatch):
    built = Site(tmp_path)
    monkeypatch.setattr(spx_nginx_apply, "NGINX", ["nginx", "-c", str(built.main)])
    lock = tmp_path_factory.mktemp("lock") / "update.lock"
    monkeypatch.setattr(spx_nginx_apply, "LOCK_FILE", str(lock))
    return built


@pytest.fixture
def downloads(monkeypatch):
    """Fake download bodies; tests may replace a value with an exception."""
    bodies = {
        update_bots.BOT_LIST_URL: "\n".join(BOTS),
        update_cloudflare.CF_V4_URL: "\n".join(V4),
        update_cloudflare.CF_V6_URL: "\n".join(V6),
    }

    class Response:
        def __init__(self, url, body):
            self.url, self.body = url, body

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self):
            return self.body.encode()

    real = urllib.request.urlopen

    def urlopen(request, timeout):
        body = bodies.get(request.full_url)
        if body is None:
            return real(request, timeout=timeout)
        if isinstance(body, Exception):
            raise body
        return Response(request.full_url, body)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    return bodies


def run(monkeypatch, module, *args) -> int:
    monkeypatch.setattr(sys, "argv", [module.__name__, *map(str, args)])
    return module.main()


def trust_ranges(text: str) -> list[str]:
    return re.findall(r"^set_real_ip_from (\S+);", text, re.MULTILINE)


def geo_ranges(text: str) -> list[str]:
    match = update_cloudflare._GEO_RE.search(text)
    assert match, "no $spx_from_cloudflare geo block found"
    return re.findall(r"^\s+(\S+)\s+1;", match.group(), re.MULTILINE)


SCRIPTS = [(update_bots, "logic"), (update_cloudflare, "trust")]
both = pytest.mark.parametrize("module, target", SCRIPTS, ids=["bots", "cloudflare"])


# --- Good run ---------------------------------------------------------------


def test_cloudflare_good_run_updates_both_lists(site, downloads, monkeypatch):
    before = {p: p.read_text() for p in (site.trust, site.logic)}
    site.trust.chmod(0o640)
    assert run(monkeypatch, update_cloudflare, "--output", site.trust) == 0
    assert trust_ranges(site.trust.read_text()) == V4 + V6
    assert geo_ranges(site.logic.read_text()) == ["127.0.0.1", "::1", *V4, *V6]
    for path, text in before.items():
        assert spx_nginx_apply.backup_path(path).read_text() == text
    assert site.trust.stat().st_mode & 0o777 == 0o640
    assert not list(site.conf_d.glob(".*.new"))
    site.nginx("-t")


def test_bots_good_run_adds_list_and_keeps_existing_rules(site, downloads, monkeypatch):
    before = site.logic.read_text()
    assert run(monkeypatch, update_bots, "--output", site.logic) == 0
    assert spx_nginx_apply.backup_path(site.logic).read_text() == before
    # Listed bot, hand-written rules and empty UA are blocked; browsers are not.
    agents = [BOTS[-1], "masscan", "x base64_decode x", "", *update_bots.BROWSER_USER_AGENTS]
    assert site.blocked(agents) == [True] * 4 + [False] * len(update_bots.BROWSER_USER_AGENTS)


def test_listed_bots_match_whole_words_only(site, downloads, monkeypatch):
    downloads[update_bots.BOT_LIST_URL] = "\n".join([*BOTS, "oBot"])
    assert run(monkeypatch, update_bots, "--output", site.logic) == 0
    monitor = "Mozilla/5.0+(compatible; UptimeRobot/2.0; http://www.uptimerobot.com/)"
    assert site.blocked(["oBot/1.0", monitor]) == [True, False]


def test_bots_second_run_does_not_grow_the_file(site, downloads, monkeypatch):
    assert run(monkeypatch, update_bots, "--output", site.logic) == 0
    first = site.logic.read_text()
    assert run(monkeypatch, update_bots, "--output", site.logic) == 0
    assert site.logic.read_text() == first


def test_bots_repairs_file_damaged_by_previous_version(site, downloads, monkeypatch):
    clean = site.logic.read_text()
    site.logic.write_text(clean + LEGACY_BLOCK * 3)
    assert site.blocked([CHROME]) == [True]  # the old defect: everyone is a bot
    assert run(monkeypatch, update_bots, "--output", site.logic) == 0
    repaired = site.logic.read_text()
    assert repaired == update_bots.merge(clean, update_bots.build_map_block(BOTS))
    assert site.blocked([CHROME, BOTS[0]]) == [False, True]


def test_symlinked_output_updates_the_real_file(site, downloads, monkeypatch):
    real = site.root / "logic-real.conf"
    site.logic.rename(real)
    site.logic.symlink_to(real)
    assert run(monkeypatch, update_bots, "--output", site.logic) == 0
    assert site.logic.is_symlink()
    assert BOTS[0] in real.read_text()


def test_geo_update_leaves_the_next_block_alone(site, downloads, monkeypatch):
    unrelated = 'map $host $unrelated {\n    default 0;\n    "example.com" 1;\n}\n'
    text = site.logic.read_text()
    block = update_cloudflare._GEO_RE.search(text).group()
    site.logic.write_text(text.replace(block, block[:-1] + "  }\n" + unrelated))
    assert run(monkeypatch, update_cloudflare, "--output", site.trust) == 0
    assert unrelated in site.logic.read_text()
    assert geo_ranges(site.logic.read_text()) == ["127.0.0.1", "::1", *V4, *V6]


@pytest.mark.parametrize("first", ["bots", "cloudflare"])
def test_concurrent_updates_both_survive(site, downloads, monkeypatch, first):
    """Pause one script after it has read the logic file, then start the other."""
    context = multiprocessing.get_context("fork")
    has_read, release, second_started = (context.Event() for _ in range(3))
    jobs = {
        "bots": (update_bots, site.logic, "merge"),
        "cloudflare": (update_cloudflare, site.trust, "build_geo_block"),
    }

    def paused():
        module, output, step = jobs.pop(first)
        real = getattr(module, step)

        def wait(*args):
            has_read.set()
            assert release.wait(20)
            return real(*args)

        setattr(module, step, wait)
        sys.exit(run(monkeypatch, module, "--output", output))

    def unpaused():
        jobs.pop(first)
        ((module, output, _),) = jobs.values()
        second_started.set()
        sys.exit(run(monkeypatch, module, "--output", output))

    one, two = context.Process(target=paused), context.Process(target=unpaused)
    try:
        one.start()
        assert has_read.wait(10)
        two.start()
        assert second_started.wait(10)
        two.join(1)
        assert two.is_alive(), "the second script did not wait for the first"
        release.set()
        one.join(20)
        two.join(20)
        assert (one.exitcode, two.exitcode) == (0, 0)
    finally:
        for process in (one, two):
            if process.is_alive():
                process.kill()
    logic = site.logic.read_text()
    assert BOTS[0] in logic
    assert trust_ranges(site.trust.read_text()) == V4 + V6
    assert geo_ranges(logic) == ["127.0.0.1", "::1", *V4, *V6]


# --- Failed or bad download -------------------------------------------------


@both
@pytest.mark.parametrize(
    "body",
    [urllib.error.URLError("no route"), ConnectionResetError("reset"), "<html>", ""],
    ids=["url-error", "reset", "html-page", "empty"],
)
def test_failed_download_changes_nothing(site, downloads, monkeypatch, module, target, body):
    downloads[update_bots.BOT_LIST_URL] = body
    downloads[update_cloudflare.CF_V6_URL] = body
    before = site.snapshot()
    assert run(monkeypatch, module, "--output", getattr(site, target)) == 1
    assert site.snapshot() == before


@pytest.mark.parametrize("cidr", ["0.0.0.0/0", "2001:db8::/32", "10.0.0.0/8; }", "10.0.0.1/8"])
def test_unsafe_cloudflare_range_is_rejected(site, downloads, monkeypatch, cidr):
    downloads[update_cloudflare.CF_V4_URL] = cidr
    before = site.snapshot()
    assert run(monkeypatch, update_cloudflare, "--output", site.trust) == 1
    assert site.snapshot() == before


def test_bot_entry_matching_browsers_is_rejected(site, downloads, monkeypatch):
    downloads[update_bots.BOT_LIST_URL] = "\n".join([*BOTS, "mozilla"])
    before = site.snapshot()
    assert run(monkeypatch, update_bots, "--output", site.logic) == 1
    assert site.snapshot() == before


# --- nginx -t fails ---------------------------------------------------------


@both
def test_config_failing_nginx_test_changes_nothing(
    site, downloads, monkeypatch, capsys, module, target
):
    monkeypatch.setattr(
        update_cloudflare, "build_trust_config", lambda _: "real_ip_header broken\n"
    )
    monkeypatch.setattr(update_bots, "build_map_block", lambda _: "map broken {\n")
    before = site.snapshot()
    assert run(monkeypatch, module, "--output", getattr(site, target)) == 1
    assert "did not pass nginx -t" in capsys.readouterr().err
    assert site.snapshot() == before


def test_failed_second_swap_restores_the_first_file(site, downloads, monkeypatch):
    before = {p: p.read_text() for p in (site.trust, site.logic)}
    real = spx_nginx_apply.os.replace

    def replace(src, dst):
        if dst == site.logic:
            raise OSError("disk error")
        real(src, dst)

    monkeypatch.setattr(spx_nginx_apply.os, "replace", replace)
    assert run(monkeypatch, update_cloudflare, "--output", site.trust) == 1
    assert {p: p.read_text() for p in before} == before
    assert not list(site.conf_d.glob(".*.new"))


def test_failed_restore_is_reported_and_leaves_no_temp_file(
    site, downloads, monkeypatch, capsys
):
    real = spx_nginx_apply.os.replace
    calls = []

    def replace(src, dst):
        calls.append(dst)
        if len(calls) > 1:
            raise OSError("disk error")
        real(src, dst)

    before = site.trust.read_text()
    monkeypatch.setattr(spx_nginx_apply.os, "replace", replace)
    assert run(monkeypatch, update_cloudflare, "--output", site.trust) == 1
    error = capsys.readouterr().err
    assert "disk error" in error
    assert f"by hand from their .bak files: {site.trust}" in error
    assert spx_nginx_apply.backup_path(site.trust).read_text() == before
    assert not list(site.conf_d.glob(".*.new"))


# --- Missing or wrong output path -------------------------------------------


@both
def test_output_argument_is_required(site, downloads, monkeypatch, module, target):
    before = site.snapshot()
    with pytest.raises(SystemExit) as stop:
        run(monkeypatch, module)
    assert stop.value.code == 2
    assert site.snapshot() == before


@both
def test_missing_output_file_is_not_created(site, downloads, monkeypatch, capsys, module, target):
    before = site.snapshot()
    missing = site.root / "nginx" / "conf.d" / getattr(site, target).name
    assert run(monkeypatch, module, "--output", missing) == 1
    assert "not found" in capsys.readouterr().err
    assert not missing.parent.exists()
    assert site.snapshot() == before


@both
def test_file_nginx_does_not_load_is_refused(
    site, downloads, monkeypatch, capsys, module, target
):
    stray = site.root / getattr(site, target).name
    shutil.copy(getattr(site, target), stray)
    before = site.snapshot()
    assert run(monkeypatch, module, "--output", stray) == 1
    assert "does not load" in capsys.readouterr().err
    assert site.snapshot() == before


@both
def test_loaded_but_wrong_file_is_refused(site, downloads, monkeypatch, module, target):
    before = site.snapshot()
    assert run(monkeypatch, module, "--output", site.main) == 1
    assert site.snapshot() == before


@pytest.mark.parametrize(
    "content",
    [
        "set_real_ip_from 10.0.0.0/8;\nreal_ip_header X-Forwarded-For;\n",
        "set_real_ip_from 10.0.0.0/8; real_ip_header X-Forwarded-For;\n",
        "set_real_ip_from 10.0.0.0/8;\n",
        "real_ip_header CF-Connecting-IP;\n",
        "set_real_ip_from 10.0.0.0/8;\nreal_ip_header CF-Connecting-IP; server_tokens off;\n",
    ],
    ids=["other-header", "one-line", "no-header", "no-ranges", "extra-directive"],
)
def test_unrelated_realip_file_is_refused(site, downloads, monkeypatch, capsys, content):
    site.trust.write_text(content)
    before = site.snapshot()
    assert run(monkeypatch, update_cloudflare, "--output", site.trust) == 1
    assert "is not a Cloudflare trust file" in capsys.readouterr().err
    assert site.snapshot() == before


# --- Repository copies ------------------------------------------------------


def test_shipped_cloudflare_lists_match():
    trust = (REPO / "nginx/conf.d/spx-cloudflare-trust.conf").read_text()
    logic = (REPO / "nginx/conf.d/000-spx-horizon-logic.conf").read_text()
    assert sorted(geo_ranges(logic)) == sorted(["127.0.0.1", "::1", *trust_ranges(trust)])
