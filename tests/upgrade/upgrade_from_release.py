"""
Upgrade from the latest GitHub release to this build, on the running Splunk.

Not collected by `pytest tests/` (the file name does not start with test_): CI runs it
on its own, last, because it swaps the add-on under Splunk and restarts it twice.
Nothing else in the suite installs old code.

  1. Install the release tarball over the app directory (local/ and
     metadata/local.meta kept, as an upgrade keeps them: local/ also holds the
     file that points the add-on at the mock) and restart.
  2. With the RELEASED code and through its own handlers: create an account (the
     API key goes to the password store), save the Logging tab at DEBUG, create a
     Stats input and a Stream input, and let each run once. That writes the key,
     the settings, the inputs, the checkpoints and the events the way the release does.
  3. Install this build the same way and restart, then let both inputs run again.

The new code must then use what the release left behind: the key from the password
store (the mock records each request's key hash, so a request here carries it), the
Logging value, the inputs (same names, same fields), and the checkpoints (the first
request asks from where the release stopped), and it must index nothing twice and
miss nothing. The oracles are outside the add-on: the mock's request log, splunkd's
raw configs/conf-* and storage/passwords endpoints, the checkpoint files read from the
container, and the index.

Environment: UPGRADE_FROM (a release tarball) or GITHUB_REPOSITORY and GITHUB_TOKEN
(the latest release's tarball is downloaded); NEW_BUILD (an unpacked copy of the app
to install, separate from the directory bind-mounted into the container, which this
test overwrites); NEXTDNS_MOCK_URL (default http://127.0.0.1:8080).
"""
from __future__ import annotations

import json
import math
import os
import subprocess
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

import pytest

import release_skip

from conftest import APP, CONTAINER
from ndtest import (
    ACCOUNT_PATH,
    NS,
    container_grep_count,
    create_account,
    create_input,
    delete_input,
    key_hash,
    wait_for_runs,
)

APP_DIR = f"/opt/splunk/etc/apps/{APP}"
CHECKPOINTS = "/opt/splunk/var/lib/splunk/modinputs"
MOCK = os.environ.get("NEXTDNS_MOCK_URL", "http://127.0.0.1:8080").rstrip("/")
NEW_BUILD = os.path.abspath(os.environ.get("NEW_BUILD", "new-build/" + APP))
ACCOUNT = "acct_upgrade"
UPGRADE_KEY = "upgrade-key-9c41e7a2d5f8"
PROFILE = "mockprofile"
STATS, LOGS = "NextDNS_API_Stats", "NextDNS_API_Stream"
STATS_IN, LOGS_IN = "up_stats", "up_logs"
INPUTS = {STATS_IN: (STATS, {"sections": "status,domains"}), LOGS_IN: (LOGS, {"raw": "1"})}
LOGLEVEL = "DEBUG"  # not the default (INFO), so a lost setting shows
SETTINGS_CONF = f"{NS}/configs/conf-ta_nextdns_api_settings/logging"
ACCOUNT_CONF = f"{NS}/configs/conf-ta_nextdns_api_account"


class NoRelease(Exception):
    pass


def _docker(*args, user="root", timeout=900):
    p = subprocess.run(["docker", "exec", "-u", user, CONTAINER, *args], capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout + p.stderr


def _release_tarball(workdir):
    local = os.environ.get("UPGRADE_FROM")
    if local:
        return local
    repo, token = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
    assert repo, "set UPGRADE_FROM, or GITHUB_REPOSITORY (and GITHUB_TOKEN) to fetch the latest release"
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "ta-upgrade-test"}
    if token:
        headers["Authorization"] = "Bearer " + token
    url = f"https://api.github.com/repos/{repo}/releases/latest"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as r:
            release = json.loads(r.read())
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
        # 404 is "no release" only if the repository itself can be read with
        # this token. Otherwise it is a token without access, which must fail.
        with urllib.request.urlopen(urllib.request.Request(f"https://api.github.com/repos/{repo}", headers=headers), timeout=60):
            pass
        raise NoRelease(repo) from None
    assets = [a for a in release["assets"] if a["name"].startswith(APP + "-") and a["name"].endswith(".tar.gz")]
    assert assets, f"release {release.get('tag_name')} has no {APP} tarball"
    path = os.path.join(workdir, assets[0]["name"])

    # The asset API answers with a redirect to a signed URL, which must be
    # fetched without the token (urllib would forward it).
    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    req = urllib.request.Request(assets[0]["url"], headers={**headers, "Accept": "application/octet-stream"})
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=300) as r:
            data = r.read()
    except urllib.error.HTTPError as e:
        if e.code not in (301, 302, 303, 307, 308):
            raise
        with urllib.request.urlopen(e.headers["Location"], timeout=300) as r:
            data = r.read()
    with open(path, "wb") as f:
        f.write(data)
    return path


def _extract(tarball, workdir):
    dest = os.path.join(workdir, "release")
    os.makedirs(dest)
    with tarfile.open(tarball) as t:
        for m in t.getmembers():
            assert not (m.name.startswith("/") or ".." in m.name.split("/")), f"unsafe member {m.name}"
        t.extractall(dest)
    app = os.path.join(dest, APP)
    assert os.path.isfile(os.path.join(app, "default", "app.conf")), f"{tarball} holds no {APP}/default/app.conf"
    return app


def _version(app_dir):
    """[launcher] version from an app directory's default/app.conf."""
    section = None
    for line in open(os.path.join(app_dir, "default", "app.conf")):
        line = line.strip()
        if line.startswith("["):
            section = line
        elif section == "[launcher]" and line.replace(" ", "").startswith("version="):
            return line.split("=", 1)[1].strip()
    raise AssertionError(f"no [launcher] version in {app_dir}")


def _wait_ready(splunk, timeout=600):
    """Three management API answers in a row."""
    deadline, good = time.time() + timeout, 0
    while time.time() < deadline and good < 3:
        try:
            st, _ = splunk.request("GET", "/services/server/info", params={"output_mode": "json"})
            good = good + 1 if st == 200 else 0
        except Exception:
            good = 0
        time.sleep(5)
    assert good >= 3, "Splunk did not come back after the restart"


def install(splunk, app_dir):
    """Replace the add-on with app_dir as an upgrade does (local/ and
    metadata/local.meta kept), restart Splunk, and return the version splunkd
    then reports for the app."""
    rc, out = _docker("sh", "-c", "rm -r -f /tmp/upgrade-src && mkdir -p /tmp/upgrade-src")
    assert rc == 0, out
    p = subprocess.run(["docker", "cp", app_dir, f"{CONTAINER}:/tmp/upgrade-src/{APP}"], capture_output=True,
                       text=True, timeout=300)
    assert p.returncode == 0, p.stderr
    script = f"""
set -e
cd {APP_DIR}
find . -mindepth 1 -maxdepth 1 ! -name local ! -name metadata -exec rm -r {{}} +
find metadata -mindepth 1 ! -name local.meta -exec rm -r {{}} + 2>/dev/null || true
cp -R /tmp/upgrade-src/{APP}/. .
chown -R splunk:splunk .
chmod -R a+rwX .
"""
    rc, out = _docker("sh", "-c", script)
    assert rc == 0, f"installing {app_dir} failed: {out[-2000:]}"
    rc, out = _docker("/opt/splunk/bin/splunk", "restart", "--accept-license", "--answer-yes", "--no-prompt",
                      user="splunk")
    assert rc == 0, f"splunk restart failed: {out[-2000:]}"
    _wait_ready(splunk)
    st, body = splunk.request("GET", f"/services/apps/local/{APP}", params={"output_mode": "json"})
    assert st == 200, f"{APP} not installed after the swap: {st} {body[:300]}"
    return json.loads(body)["entry"][0]["content"].get("version")


def mock_get(path):
    with urllib.request.urlopen(MOCK + path, timeout=30) as r:
        return json.load(r)


def mock_requests():
    """The mock's requests that carry the upgrade key (matched by its hash), oldest first."""
    want = key_hash(UPGRADE_KEY)
    return [r for r in mock_get("/__mock/requests")["data"] if r.get("key_sha256") == want]


def _is_stats(r):
    return "/analytics/" in r["path"]


def _is_logs(r):
    return r["path"].endswith("/logs")


def checkpoints():
    """{input name: end_ms} from the checkpoint files in the container."""
    rc, out = _docker("sh", "-c", f"grep -r -H '' {CHECKPOINTS} --include='*up_*.json' || true")
    assert rc == 0, out
    found = {}
    for line in out.splitlines():
        path, _, body = line.partition(":")
        name = os.path.basename(path).rsplit(".", 1)[0].split("__", 1)[1]
        found[name] = json.loads(body)["end_ms"]
    return found


def _passwords(splunk):
    """Names of the app's stored credentials (never the values)."""
    return sorted(e["name"] for e in splunk.entries("/servicesNS/nobody/-/storage/passwords") if APP in e["name"])


def _stanza(splunk, path):
    st, body = splunk.request("GET", path, params={"output_mode": "json"})
    if st == 404:
        return None
    assert st == 200, f"GET {path} -> {st}"
    return json.loads(body)["entry"][0]["content"]


def _input_stanzas(splunk):
    return {n: _stanza(splunk, f"{NS}/configs/conf-inputs/{k}%3A%2F%2F{n}") for n, (k, _) in INPUTS.items()}


def _set_inputs(splunk, create, n_runs):
    """Create (or enable) both inputs, wait until each has completed `n_runs` runs
    in total, then disable them. Returns the mock requests this run made."""
    before = len(mock_requests())
    for name, (kind, extra) in INPUTS.items():
        if create:
            create_input(splunk, kind, name, interval=3600, account=ACCOUNT, profile=PROFILE, **extra)
        else:
            st, _ = splunk.request("POST", f"{NS}/data/inputs/{kind}/{name}/enable")
            assert st in (200, 201), f"enable {name} -> {st}"
    for name in INPUTS:
        got = wait_for_runs(splunk, name, n_runs, timeout=420)
        assert len(got) >= n_runs, f"{name}: {len(got)} runs completed, wanted {n_runs}"
    time.sleep(20)  # events reach the index
    for name, (kind, _) in INPUTS.items():
        splunk.request("POST", f"{NS}/data/inputs/{kind}/{name}/disable")
    return mock_requests()[before:]


def _events(splunk):
    out = {}
    rows = splunk.search(f'index=main source="{LOGS}://{LOGS_IN}" | stats count by mock_seq', earliest="-4h", count=0)
    out["logs"] = {int(r["mock_seq"]): int(r["count"]) for r in rows}
    r = splunk.search(f'index=main source="{STATS}://{STATS_IN}" | stats count, dc(_raw) as distinct_raw, '
                      'dc(window_start) as windows', earliest="-4h")[0]
    out["stats_events"], out["stats_distinct"], out["stats_windows"] = int(r["count"]), int(r["distinct_raw"]), int(r["windows"])
    r = splunk.search(f'index=main source="{STATS}://{STATS_IN}" sourcetype="{STATS}:status" | stats sum(queries) as q',
                      earliest="-4h")[0]
    out["status_queries"] = int(float(r.get("q") or 0))
    return out


@pytest.fixture(scope="module")
def upgrade(splunk, request):
    release_skip.skip_if_build_is_release()  # this build IS the latest release: nothing to upgrade from
    assert os.path.isfile(os.path.join(NEW_BUILD, "default", "app.conf")), f"no build at {NEW_BUILD}"
    work = tempfile.mkdtemp(prefix="upgrade_")
    try:
        tarball = _release_tarball(work)
    except NoRelease as exc:
        # Past pytest's capture, so GitHub shows it as an annotation on the run:
        # a skipped upgrade test must be visible, not just green.
        with request.config.pluginmanager.getplugin("capturemanager").global_and_fixture_disabled():
            print(f"\n::notice title=Upgrade test (L7) skipped::{exc} has no GitHub release yet. Tag v0.1.0 to switch it on.")
        pytest.skip(f"{exc} has no GitHub release yet (tag v0.1.0 to switch this test on)")
    release_dir = _extract(tarball, work)
    out = {"release_version": _version(release_dir), "new_version": _version(NEW_BUILD),
           "step": mock_get("/__mock/info")["step_ms"]}
    try:
        # 1 and 2: the release, configured through its own handlers.
        out["installed_release"] = install(splunk, release_dir)
        create_account(splunk, ACCOUNT, UPGRADE_KEY)
        st, body = splunk.request("POST", f"{NS}/ta_nextdns_api_settings/logging", data={"loglevel": LOGLEVEL})
        assert st in (200, 201), f"save the Logging tab on the release -> {st}"
        out["release_requests"] = _set_inputs(splunk, create=True, n_runs=1)
        out["release_events"] = _events(splunk)
        out["release_checkpoints"] = checkpoints()
        out["release_account"] = _stanza(splunk, f"{ACCOUNT_CONF}/{ACCOUNT}")
        out["release_loglevel"] = (_stanza(splunk, SETTINGS_CONF) or {}).get("loglevel")
        out["release_inputs"] = _input_stanzas(splunk)
        out["release_passwords"] = _passwords(splunk)

        # 3: this build over it.
        out["installed_new"] = install(splunk, NEW_BUILD)
        out["new_requests"] = _set_inputs(splunk, create=False, n_runs=2)
        out["new_events"] = _events(splunk)
        out["new_checkpoints"] = checkpoints()
        out["new_account"] = _stanza(splunk, f"{ACCOUNT_CONF}/{ACCOUNT}")
        out["new_loglevel"] = (_stanza(splunk, SETTINGS_CONF) or {}).get("loglevel")
        out["new_inputs"] = _input_stanzas(splunk)
        out["new_passwords"] = _passwords(splunk)
        yield out
    finally:
        for name, (kind, _) in INPUTS.items():
            delete_input(splunk, kind, name)
        splunk.request("POST", f"{NS}/ta_nextdns_api_settings/logging", data={"loglevel": "INFO"})
        splunk.request("DELETE", f"{ACCOUNT_PATH}/{ACCOUNT}")
        if _version(NEW_BUILD) != (out.get("installed_new") or ""):
            install(splunk, NEW_BUILD)  # never leave the release installed


def _diag(u):
    def short(reqs):
        return [(r["path"].rsplit("/", 1)[-1], r["status"], r["query"].get("from"), r["query"].get("to"), "cursor" in r["query"])
                for r in reqs][:6]

    return (f"\nrelease {u['release_version']} -> build {u['new_version']}"
            f"\nrelease requests: {short(u.get('release_requests', []))}"
            f"\nnew requests: {short(u.get('new_requests', []))}"
            f"\ncheckpoints: release {u.get('release_checkpoints')} new {u.get('new_checkpoints')}")


def test_each_version_was_really_installed(upgrade):
    assert upgrade["installed_release"] == upgrade["release_version"], _diag(upgrade)
    assert upgrade["installed_new"] == upgrade["new_version"], _diag(upgrade)
    assert upgrade["release_version"] != upgrade["new_version"], "the release and this build have the same version"


def test_the_release_collected_and_checkpointed(upgrade):
    # Precondition for everything below.
    reqs = upgrade["release_requests"]
    assert any(_is_stats(r) for r in reqs) and any(_is_logs(r) for r in reqs), _diag(upgrade)
    assert {r["status"] for r in reqs} == {200}, _diag(upgrade)
    assert upgrade["release_events"]["logs"] and upgrade["release_events"]["stats_events"], "the release indexed nothing"
    assert set(upgrade["release_checkpoints"]) == set(INPUTS), _diag(upgrade)
    for name, pick in ((STATS_IN, _is_stats), (LOGS_IN, _is_logs)):
        until = {int(r["query"]["to"]) for r in reqs if pick(r)}
        assert upgrade["release_checkpoints"][name] == max(until), "the checkpoint is not the end of the window collected"
    assert upgrade["release_loglevel"] == LOGLEVEL and upgrade["release_account"] is not None


def test_account_secret_settings_and_inputs_survive(upgrade):
    assert upgrade["new_account"] is not None, "the account stanza is gone"
    assert upgrade["release_passwords"], "the release stored no credentials"
    assert upgrade["new_passwords"] == upgrade["release_passwords"], "stored credentials changed across the upgrade"
    assert upgrade["new_loglevel"] == LOGLEVEL, f"the Logging tab's {LOGLEVEL} became {upgrade['new_loglevel']!r}"

    def strip(content):
        return {k: v for k, v in content.items() if not k.startswith("eai:") and k != "disabled"}

    for name, (_, extra) in INPUTS.items():
        old, new = upgrade["release_inputs"][name], upgrade["new_inputs"][name]
        assert new is not None, f"input {name} is gone"
        assert strip(new) == strip(old), f"input {name}: fields changed ({strip(old)} -> {strip(new)})"
        for field, want in {"account": ACCOUNT, "profile": PROFILE, **extra}.items():
            assert new.get(field) == want, f"input {name}: {field} is {new.get(field)!r}, expected {want!r}"


def test_new_code_uses_the_key_the_release_stored(upgrade):
    # mock_requests() only returns requests whose key hash is this key's, so any
    # request here was made with the stored key, never re-entered.
    reqs = upgrade["new_requests"]
    assert any(_is_stats(r) for r in reqs) and any(_is_logs(r) for r in reqs), "an upgraded input sent nothing" + _diag(upgrade)
    assert {r["status"] for r in reqs} == {200}, _diag(upgrade)


def test_new_code_resumes_from_the_release_checkpoints(upgrade):
    for name, pick in ((STATS_IN, _is_stats), (LOGS_IN, _is_logs)):
        was = upgrade["release_checkpoints"][name]
        reqs = [r for r in upgrade["new_requests"] if pick(r)]
        assert reqs, f"{name} made no request after the upgrade" + _diag(upgrade)
        starts = {int(r["query"]["from"]) for r in reqs}
        assert min(starts) == was, f"{name} asked from {min(starts)}, the release stopped at {was}" + _diag(upgrade)
        if pick is _is_stats:
            assert starts == {was}
        assert upgrade["new_checkpoints"][name] == max(int(r["query"]["to"]) for r in reqs) > was


def test_no_event_is_indexed_twice_and_none_is_missing(upgrade):
    step = upgrade["step"]
    reqs = upgrade["release_requests"] + upgrade["new_requests"]
    ev = upgrade["new_events"]

    logs = [r for r in reqs if _is_logs(r)]
    since, until = min(int(r["query"]["from"]) for r in logs), max(int(r["query"]["to"]) for r in logs)
    want = list(range(math.ceil(since / step), (until - 1) // step + 1))
    twice = sorted(k for k, c in ev["logs"].items() if c > 1)
    assert not twice, f"{len(twice)} log events indexed twice, e.g. seq {twice[:5]}" + _diag(upgrade)
    assert sorted(ev["logs"]) == want, f"indexed {len(ev['logs'])} log events, the mock served {len(want)}" + _diag(upgrade)
    assert len(ev["logs"]) > len(upgrade["release_events"]["logs"]), "the upgraded input indexed nothing new"

    stats = [r for r in reqs if _is_stats(r)]
    s0, s1 = min(int(r["query"]["from"]) for r in stats), max(int(r["query"]["to"]) for r in stats)
    assert ev["stats_windows"] == 2, f"{ev['stats_windows']} windows indexed, expected the release's and one more"
    assert ev["stats_events"] == ev["stats_distinct"], "a stats event was indexed twice"
    assert ev["status_queries"] == len(range(math.ceil(s0 / step), (s1 - 1) // step + 1)), (
        "the status totals of both windows do not add up to the queries the mock served")


def test_the_stored_key_is_in_no_log(upgrade):
    assert container_grep_count(CONTAINER, LOGS_IN) > 0  # positive control: the grep finds what is there
    assert container_grep_count(CONTAINER, UPGRADE_KEY) == 0
