"""L10: no API key the suite handed to the add-on is in any Splunk log file, in the
internal indexes, in an event, in clear in the app's conf files or in a REST answer.

Runs last (the file name sorts after the others): by now the good key has been used
for collecting, a refused key has been rejected, the profile dropdown has been
called with both, so anything that would log a key has had its chance.

Each "nothing found" comes with a positive control through the same route: a string
that must be there, and is. Without one, a search that cannot find anything at all
would pass as well.

A key is never written into a search string as it stands: splunkd records every
search in audit.log, so the test would plant the very thing it looks for. The
searches build each needle from two halves (see _needle).
"""
from __future__ import annotations

import pytest

from conftest import APP, CONTAINER
from ndtest import ACCOUNT_PATH, BAD_KEY, GOOD_KEY, container_grep_count, create_account

LOG_DIR = "/opt/splunk/var/log/splunk"
LOCAL_DIR = f"/opt/splunk/etc/apps/{APP}/local"
ACCOUNT_CONF = "ta_nextdns_api_account"
SECRETS = {"GOOD_KEY": GOOD_KEY, "BAD_KEY": BAD_KEY}
# Left behind by test_mock_e2e.py; the positive controls look for them.
LOG_CONTROL = "input=m_logs"
EVENT_CONTROL = "mock.example"


def _needle(text):
    """An eval expression whose value is `text`, without `text` appearing in it."""
    half = len(text) // 2
    return '"{}"."{}"'.format(text[:half].replace('"', '\\"'), text[half:].replace('"', '\\"'))


def _hits(splunk, base, needles):
    """{label: events} for each needle found in _raw by one search over `base`."""
    cases = ", ".join(f'like(_raw, "%".{_needle(text)}."%"), "{label}"' for label, text in needles.items())
    rows = splunk.search(f"{base} | eval hit=case({cases}) | where isnotnull(hit) | stats count by hit",
                         earliest="-24h", latest="+1h")
    return {r["hit"]: int(r["count"]) for r in rows}


def test_secrets_are_long_and_distinct():
    assert len(set(SECRETS.values())) == len(SECRETS)
    assert all(len(v) >= 24 for v in SECRETS.values()), "a short sentinel can match by accident"
    assert not any("%" in v or "_" in v for v in SECRETS.values()), "like() wildcards in a sentinel"


def test_the_suite_ran_before_this_file():
    count = container_grep_count(CONTAINER, LOG_CONTROL, LOG_DIR)
    assert count > 0, (
        f"positive control: no '{LOG_CONTROL}' line under {LOG_DIR}. Run the whole tests directory, "
        "so the inputs have run before this file looks for their keys."
    )


@pytest.mark.parametrize("label", sorted(SECRETS))
def test_key_is_in_no_log_file(label):
    assert container_grep_count(CONTAINER, LOG_CONTROL, LOG_DIR) > 0, "positive control"
    assert container_grep_count(CONTAINER, SECRETS[label], LOG_DIR) == 0, f"{label} is in a file under {LOG_DIR}"


def test_no_key_is_in_the_internal_indexes(splunk):
    hits = _hits(splunk, "index=_internal OR index=_audit", {**SECRETS, "CONTROL": LOG_CONTROL})
    assert hits.pop("CONTROL", 0) > 0, "positive control: this search finds nothing at all"
    assert not hits, f"in _internal or _audit: {hits}"


def test_no_key_is_in_an_event(splunk):
    hits = _hits(splunk, "index=main (sourcetype=NextDNS_API_Stream OR sourcetype=NextDNS_API_Stats*)",
                 {**SECRETS, "CONTROL": EVENT_CONTROL})
    assert hits.pop("CONTROL", 0) > 0, "positive control: this search finds nothing at all"
    assert not hits, f"in an event: {hits}"


def test_the_key_is_not_stored_in_clear_and_not_handed_back(splunk):
    account = "acct_hygiene"
    create_account(splunk, account, GOOD_KEY)
    try:
        # Positive control: the stanza is on disk where the grep looks.
        assert container_grep_count(CONTAINER, f"[{account}]", f"{LOCAL_DIR}/{ACCOUNT_CONF}.conf") > 0
        assert container_grep_count(CONTAINER, GOOD_KEY, f"/opt/splunk/etc/apps/{APP}") == 0, "the key is in clear in the app's files"
        # The REST handler (what the Configuration page reads) must not answer with the key.
        status, body = splunk.request("GET", f"{ACCOUNT_PATH}/{account}", params={"output_mode": "json"})
        assert status == 200 and account in body, "positive control: the account was not served"
        assert GOOD_KEY not in body, "the account handler hands the API key back"
        status, body = splunk.request("GET", ACCOUNT_PATH, params={"output_mode": "json", "count": 0})
        assert status == 200 and account in body, "positive control: the list did not serve the account"
        assert GOOD_KEY not in body, "the account list hands the API key back"
    finally:
        splunk.request("DELETE", f"{ACCOUNT_PATH}/{account}")
