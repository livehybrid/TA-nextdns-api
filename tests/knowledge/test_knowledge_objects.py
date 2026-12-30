"""
Knowledge objects (props.conf and transforms.conf) on the NextDNS log sourcetype.

Hand-written events in the shape the NextDNS logs API returns (and docker/mock
serves) are sent through splunkd's parsing pipeline with sourcetype
NextDNS_API_Stream, so the index-time INGEST_EVAL transforms and the search-time
EVAL and FIELDALIAS entries all apply, with no input running. Every expected
value below is written out by hand from the event it belongs to, never computed
from the props: a test that derived its expectations from props.conf would agree
with any mistake in it.

The events go to their own index (nextdns_ko), so nothing else in the suite
counts them, and each run uses its own source.

Covered: blocked, action and status (INGEST_EVAL), the status key removed from
_raw (json_delete), reasons and device_name (EVAL), client_ip and root_domain
(FIELDALIAS ... ASNEW), and that the sourcetype is kept. The add-on ships no
eventtypes, tags or sourcetype renames, so there is no CIM mapping to test; the
last test fails if one is added, so that it gets tests of its own.
"""
from __future__ import annotations

import json
import time
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from conftest import APP, MGMT, _AUTH, _CTX

INDEX = "nextdns_ko"
SOURCETYPE = "NextDNS_API_Stream"
HOST = "koprofile"
SOURCE = f"nextdns_ko_{uuid.uuid4().hex[:12]}"


def _ts(seconds_ago):
    t = datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


# Three queries as the logs API returns them. `key` is ours, so each event can be
# found again; the API has no such field and the add-on does not touch it.
EVENTS = {
    "blocked": {
        "timestamp": _ts(30), "domain": "tracker.ads.example", "root": "ads.example", "tracker": "adtech",
        "encrypted": True, "protocol": "DNS-over-HTTPS", "clientIp": "192.0.2.17", "client": "apple-profile",
        "device": {"id": "8A1B2C", "name": "Kitchen iPad", "model": "iPad", "localIp": "198.51.100.4"},
        "status": "blocked",
        "reasons": [{"id": "blocklist:oisd", "name": "OISD"},
                    {"id": "native:apple", "name": "Native Tracking (Apple)"}],
        "key": "ko-blocked",
    },
    "default": {
        "timestamp": _ts(20), "domain": "www.bbc.co.uk", "root": "bbc.co.uk", "tracker": None,
        "encrypted": False, "protocol": "UDP", "clientIp": "192.0.2.40", "client": "router",
        "device": {"id": "D3E4F5", "name": "Living Room TV", "model": "tv", "localIp": "198.51.100.9"},
        "status": "default", "reasons": [],
        "key": "ko-default",
    },
    "allowed": {
        # No device: the API omits it when the query came from an unidentified client.
        "timestamp": _ts(10), "domain": "cdn.example.org", "root": "example.org", "tracker": None,
        "encrypted": True, "protocol": "DNS-over-TLS", "clientIp": "203.0.113.250", "client": None,
        "status": "allowed", "reasons": [{"id": "allowlist", "name": "Allowlist"}],
        "key": "ko-allowed",
    },
}

# What each field must be after Splunk has applied the add-on's props, per
# event. None means the field must be absent.
EXPECTED = {
    "blocked": {"blocked": "blocked", "default": "permitted", "allowed": "permitted"},
    "action": {"blocked": "blocked", "default": "default", "allowed": "allowed"},
    "status": {"blocked": "blocked", "default": None, "allowed": None},
    "reasons": {"blocked": ["blocklist:oisd - OISD", "native:apple - Native Tracking (Apple)"],
                "default": None, "allowed": "allowlist - Allowlist"},
    "device_name": {"blocked": "Kitchen iPad", "default": "Living Room TV", "allowed": None},
    "client_ip": {"blocked": "192.0.2.17", "default": "192.0.2.40", "allowed": "203.0.113.250"},
    "root_domain": {"blocked": "ads.example", "default": "bbc.co.uk", "allowed": "example.org"},
}
FIELDS = list(EXPECTED)


def _post_raw(path, params, body):
    req = urllib.request.Request(f"{MGMT}{path}?{urllib.parse.urlencode(params)}", data=body.encode(), method="POST")
    req.add_header("Authorization", _AUTH)
    with urllib.request.urlopen(req, context=_CTX, timeout=60) as r:
        return r.status


def _norm(value):
    """Oneshot JSON gives a single value as a string and several as a list."""
    if isinstance(value, list) and len(value) == 1:
        return value[0]
    return value


@pytest.fixture(scope="module")
def indexed(splunk):
    status, body = splunk.request("POST", "/services/data/indexes", data={"name": INDEX})
    assert status in (201, 409) or "already exists" in body, f"create index {INDEX} -> {status}: {body[:300]}"
    deadline = time.time() + 60
    while splunk.request("GET", f"/services/data/indexes/{INDEX}", params={"output_mode": "json"})[0] != 200:
        assert time.time() < deadline, f"index {INDEX} never appeared"
        time.sleep(2)

    # One request per event, through the parsing pipeline (receivers/simple), so
    # the index-time transforms run as they do for the modular input's events.
    for event in EVENTS.values():
        st = _post_raw("/services/receivers/simple",
                       {"index": INDEX, "sourcetype": SOURCETYPE, "source": SOURCE, "host": HOST},
                       json.dumps(event, ensure_ascii=False))
        assert st == 200, f"receivers/simple -> {st}"

    spl = (f"search index={INDEX} source={SOURCE} "
           "| spath output=key path=key "
           f"| table key sourcetype host _raw {' '.join(FIELDS)} clientIp root")
    rows = []
    deadline = time.time() + 180
    while time.time() < deadline:
        rows = splunk.search(spl, earliest="0", latest="+1d")
        if len(rows) >= len(EVENTS):
            break
        time.sleep(3)
    by_key = {r.get("key"): r for r in rows}
    assert len(rows) == len(EVENTS), f"expected {len(EVENTS)} events, found {len(rows)}: {sorted(by_key)}"
    out = {}
    for name, event in EVENTS.items():
        assert event["key"] in by_key, f"event {name} not found; keys {sorted(by_key)}"
        out[name] = by_key[event["key"]]
    return out


def test_events_keep_their_sourcetype_and_host(indexed):
    # No rename or TRANSFORMS-sourcetype moves them elsewhere.
    for name, row in indexed.items():
        assert (row["sourcetype"], row["host"]) == (SOURCETYPE, HOST), name


@pytest.mark.parametrize("field", FIELDS)
@pytest.mark.parametrize("event", list(EVENTS))
def test_field(indexed, field, event):
    want = EXPECTED[field][event]
    got = _norm(indexed[event].get(field))
    assert got == want, f"{field} on the {event} event: got {got!r}, want {want!r}"


@pytest.mark.parametrize("event", list(EVENTS))
def test_raw_loses_status_and_keeps_the_rest(indexed, event):
    raw = json.loads(indexed[event]["_raw"])
    assert "status" not in raw, f"the {event} event still has status in _raw"
    # Everything else the API sent is still there, unchanged.
    sent = {k: v for k, v in EVENTS[event].items() if k != "status"}
    assert raw == sent


def test_aliases_keep_the_original_fields(indexed):
    # ASNEW adds client_ip and root_domain; clientIp and root stay as sent.
    for name, row in indexed.items():
        assert (row.get("clientIp"), row.get("root")) == (EVENTS[name]["clientIp"], EVENTS[name]["root"]), name


def test_no_eventtypes_tags_or_renames_to_test(splunk):
    """Inventory guard: if the add-on starts shipping eventtypes, tags or a
    sourcetype rename, this fails so that they get value tests here too."""
    found = []
    for conf in ("eventtypes", "tags"):
        for e in splunk.entries(f"/servicesNS/nobody/{APP}/configs/conf-{conf}"):
            if e.get("acl", {}).get("app") == APP:
                found.append(f"{conf}.conf [{e['name']}]")
    for e in splunk.entries(f"/servicesNS/nobody/{APP}/configs/conf-props"):
        if e.get("acl", {}).get("app") == APP and e["content"].get("rename"):
            found.append(f"props.conf [{e['name']}] rename")
    assert found == [], found
