"""Helpers shared by the mock and live end-to-end suites.

Nothing here prints event data: helpers return counts and field names, and
callers assert on those.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time

APP = "TA-nextdns-api"
NS = f"/servicesNS/nobody/{APP}"
ACCOUNT_PATH = f"{NS}/ta_nextdns_api_account"
SPLUNK_VERSION = os.environ.get("SPLUNK_IMAGE_TAG", "")

# The keys the mock suites hand to the add-on. Long and distinct on purpose: a short
# sentinel can match by accident (tests/test_zz_log_hygiene.py). The mock refuses any
# key that starts with "mock-bad-key" with 403 authRequired and accepts every other.
GOOD_KEY = "mock-good-key-7f3a91c2d4e8b605"
BAD_KEY = "mock-bad-key-5d1e0b7c93a2f846"

_RUN_RE = re.compile(r"run complete events=(\d+).*window_seconds=(\d+)")


def create_account(splunk, name, key):
    st, body = splunk.request("POST", ACCOUNT_PATH, data={"name": name, "api_key": key})
    # never echo the body: it can carry the key back
    assert st in (200, 201, 409), f"create account -> {st}"


def create_input(splunk, kind, name, interval=30, index="main", **fields):
    data = {"name": name, "index": index, "interval": str(interval), **fields}
    st, _ = splunk.request("POST", f"{NS}/data/inputs/{kind}", data=data)
    assert st in (200, 201, 409), f"create {kind} input -> {st}"
    splunk.request("POST", f"{NS}/data/inputs/{kind}/{name}/enable")


def delete_input(splunk, kind, name):
    splunk.request("POST", f"{NS}/data/inputs/{kind}/{name}/disable")
    splunk.request("DELETE", f"{NS}/data/inputs/{kind}/{name}")


def log_lines(splunk, input_name, terms, earliest="-2h"):
    """_raw of the add-on's own log lines for one input (never printed)."""
    rows = splunk.search(
        f'search index=_internal source="*ta-nextdns-api_{input_name}.log" {terms} | sort 0 _time | fields _raw',
        earliest=earliest, count=0,
    )
    return [r.get("_raw", "") for r in rows]


def runs(splunk, input_name):
    """[(events, window_seconds)] for each completed run, oldest first."""
    out = []
    for raw in log_lines(splunk, input_name, '"run complete"'):
        m = _RUN_RE.search(raw)
        if m:
            out.append((int(m.group(1)), int(m.group(2))))
    return out


def wait_for_runs(splunk, input_name, n, timeout=300):
    deadline = time.time() + timeout
    got = []
    while time.time() < deadline:
        got = runs(splunk, input_name)
        if len(got) >= n:
            return got
        time.sleep(10)
    return got


def failures(splunk, input_name):
    return log_lines(splunk, input_name, '"run failed"')


def wait_for_failures(splunk, input_name, n, timeout=240):
    deadline = time.time() + timeout
    got = []
    while time.time() < deadline:
        got = failures(splunk, input_name)
        if len(got) >= n:
            return got
        time.sleep(10)
    return got


def container_grep_count(container, needle, path="/opt/splunk/var/log/splunk"):
    """Lines containing `needle` under `path` in the container.

    The needle goes in on stdin, so it never appears on a command line.
    """
    p = subprocess.run(
        ["docker", "exec", "-i", "-u", "root", container, "bash", "-c", f"grep -rhoF -f /dev/stdin {path} | wc -l"],
        input=needle + "\n", capture_output=True, text=True, timeout=120,
    )
    assert p.returncode == 0, "grep in container failed"
    return int(p.stdout.strip() or 0)


def python_versions(splunk, kind):
    """Interpreters splunkd used to launch `kind` (from splunkd.log)."""
    rows = splunk.search(
        f'search index=_internal sourcetype=splunkd component=ExecProcessor "New scheduled exec process" "{kind}" '
        '| rex "exec process: (?<py>\\S*python[0-9.]*)" | stats count by py',
        earliest="-2h",
    )
    return {r.get("py", "").rsplit("/", 1)[-1] for r in rows if r.get("py")}


def expect_py313():
    """Splunk 10.2+ honours python.required = 3.13; older images run 3.9."""
    m = re.match(r"(\d+)\.(\d+)", SPLUNK_VERSION)
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2))) >= (10, 2)


def key_hash(key):
    """How the mock names a key in its request log (it never stores the key)."""
    import hashlib

    return hashlib.sha256(key.encode()).hexdigest()[:16]


def distinct_by_identity(rows, ident):
    """The rows with a repeat of an earlier row (same `ident` value) dropped.

    NextDNS pages analytics sorted by `queries`, and rows tied on it move between
    pages, so one row can come back on two pages (and another on none). The first
    copy is kept, as the add-on keeps it.
    """
    seen, out = set(), []
    for row in rows:
        key = json.dumps(row.get(ident), sort_keys=True)
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
    return out


def identity(value):
    """A row identity as one string, whether it came from upstream JSON (True, 28) or from
    a Splunk field ("true", "28")."""
    return value if isinstance(value, str) else json.dumps(value)


def window_comparison(rows, ident, indexed_rows, indexed_queries, indexed_by_id=None):
    """Compare what upstream returned for one analytics window with what was indexed.

    `rows` is everything upstream returned over all its pages, repeats included.
    The oracle is the DISTINCT rows: the row count and the sum of `queries` over them.
    Equal counts and sums pass, and a window that returned no repeated row gets no
    other way through.

    Only a window in which upstream's own paging visibly drifted (it returned a row
    twice) may differ by whole rows, and then only by this much: pages are a fixed size,
    so every row returned twice displaced another row that was returned never, in the
    oracle's read and in the add-on's alike. The unmatched rows (in either direction) may
    number at most twice the repeats seen, every row both sides hold must carry the same
    `queries`, and so the difference in queries is exactly that of the unmatched rows.
    `indexed_by_id` is a callable returning {identity: queries} for the indexed rows; it is
    only called when the totals differ.
    """
    unique = distinct_by_identity(rows, ident)
    api_queries = sum(r.get("queries", 0) for r in unique)
    res = {
        "api_rows": len(rows), "api_distinct": len(unique), "repeats": len(rows) - len(unique),
        "api_queries": api_queries, "indexed": indexed_rows, "indexed_queries": indexed_queries,
        "ok": indexed_rows == len(unique) and indexed_queries == api_queries, "explained_by_drift": False,
    }
    if res["ok"] or indexed_by_id is None:
        return res
    api = {identity(r.get(ident)): r.get("queries", 0) for r in unique}
    got = indexed_by_id()
    changed = [k for k in api if k in got and api[k] != got[k]]
    only_api = [k for k in api if k not in got]
    only_indexed = [k for k in got if k not in api]
    res.update({"queries_changed_rows": len(changed), "only_upstream_rows": len(only_api),
                "only_indexed_rows": len(only_indexed)})
    if not changed and len(only_api) + len(only_indexed) <= 2 * res["repeats"]:
        res["ok"] = res["explained_by_drift"] = True
    return res
