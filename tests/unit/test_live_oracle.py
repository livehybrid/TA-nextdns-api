"""The live canary's oracle for stats windows (tests/ndtest.py window_comparison).

On 21 Dec 2026 the weekly canary went red in test_stats_windows_match_the_api: NextDNS
returned 1,143 rows over 3 pages of a domains window, only 1,120 of them distinct (rows
tied on `queries` move between pages, so one row comes back on two pages), and the test
compared the indexed 1,120 rows and 6,501 queries with the 1,143 rows and 6,570 queries
upstream returned. The add-on was right: it keeps a row once.

The oracle now counts upstream's DISTINCT rows. These tests pin that down without the
live API and without a tolerance:

* the 21 Dec numbers, rebuilt row for row;
* the real add-on client against the mock with the same drift switched on (the mock
  repeats the last row of each page on the next), with the test's own paging read for
  the oracle, by a route that does not share code with the add-on;
* a shortfall of one row, or of one query, is still a mismatch.
"""
import importlib.util
import json
import os
import sys
import threading
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "package", "bin"))
sys.path.insert(0, os.path.join(ROOT, "tests"))
import nextdns_client as nd  # noqa: E402
from ndtest import distinct_by_identity, identity, window_comparison  # noqa: E402


def _load_mock():
    spec = importlib.util.spec_from_file_location("mock_nextdns_oracle", os.path.join(ROOT, "docker", "mock", "mock_nextdns.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mock = _load_mock()


# ------------------------------------------------------------ 21 December ----


def _canary_window():
    """1,120 distinct domain rows (6,501 queries) returned as 1,143 rows (6,570 queries):
    23 rows, tied on 3 queries, come back a second time on the next page."""
    distinct = []
    for i in range(1120):
        # 23 rows with 3 queries each (they are the ones that repeat), the rest sum to 6,501
        q = 3 if i < 23 else None
        distinct.append({"domain": "d%d.example" % i, "queries": q})
    rest = 6501 - 23 * 3
    base, extra = divmod(rest, 1120 - 23)
    for j, row in enumerate(distinct[23:]):
        row["queries"] = base + (1 if j < extra else 0)
    assert sum(r["queries"] for r in distinct) == 6501
    returned = list(distinct) + [dict(r) for r in distinct[:23]]
    assert (len(returned), sum(r["queries"] for r in returned)) == (1143, 6570)
    return distinct, returned


def test_the_21_dec_window_matches_when_the_add_on_kept_each_row_once():
    distinct, returned = _canary_window()
    res = window_comparison(returned, "domain", got_n := len(distinct), got_q := 6501)
    assert res["ok"], res
    assert (res["api_rows"], res["api_distinct"], res["repeats"]) == (1143, 1120, 23)
    # the rule it replaces (every returned row counts) is red on the same numbers
    assert not (got_n == len(returned) and got_q == 6570)


def test_a_missing_row_is_still_a_mismatch():
    distinct, returned = _canary_window()
    assert not window_comparison(returned, "domain", len(distinct) - 1, 6501 - distinct[-1]["queries"])["ok"]


def test_a_missing_query_is_still_a_mismatch():
    distinct, returned = _canary_window()
    assert not window_comparison(returned, "domain", len(distinct), 6500)["ok"]


def test_a_row_indexed_twice_is_still_a_mismatch():
    distinct, returned = _canary_window()
    assert not window_comparison(returned, "domain", len(distinct) + 1, 6501 + distinct[0]["queries"])["ok"]


def test_identity_is_the_field_not_the_whole_row():
    # the same domain with another `queries` is the same row
    rows = [{"domain": "a", "queries": 5}, {"domain": "b", "queries": 5}, {"domain": "a", "queries": 4}]
    assert [r["domain"] for r in distinct_by_identity(rows, "domain")] == ["a", "b"]


def test_a_non_scalar_identity_is_compared_by_value():
    rows = [{"id": {"x": 1}, "queries": 1}, {"id": {"x": 1}, "queries": 1}, {"id": {"x": 2}, "queries": 1}]
    assert len(distinct_by_identity(rows, "id")) == 2


# ------------------------------------------------ 26 December: a skipped row ----


def _drifted_window(unmatched=1, repeats=17, rows=1363):
    """The 26 Dec canary shape: upstream returned 1,380 rows, 1,363 distinct (17 repeats);
    the add-on indexed one row fewer (6 queries)."""
    distinct = [{"domain": "d%d.example" % i, "queries": 2 + i % 4} for i in range(rows)]
    returned = distinct + [dict(r) for r in distinct[:repeats]]
    held = distinct[unmatched:]
    return returned, {r["domain"]: r["queries"] for r in held}, len(held), sum(r["queries"] for r in held)


def test_a_row_lost_where_upstream_paging_visibly_drifted_is_explained():
    returned, by_id, n, q = _drifted_window(unmatched=1)
    res = window_comparison(returned, "domain", n, q, lambda: by_id)
    assert res["ok"] and res["explained_by_drift"], res
    assert (res["repeats"], res["only_upstream_rows"], res["only_indexed_rows"], res["queries_changed_rows"]) == (17, 1, 0, 0)


def test_the_same_loss_without_any_drift_is_a_mismatch():
    returned, by_id, n, q = _drifted_window(unmatched=1, repeats=0)
    assert not window_comparison(returned, "domain", n, q, lambda: by_id)["ok"]


def test_more_rows_lost_than_the_drift_can_explain_is_a_mismatch():
    returned, by_id, n, q = _drifted_window(unmatched=35, repeats=17)  # the bound is twice the repeats: 34
    assert not window_comparison(returned, "domain", n, q, lambda: by_id)["ok"]
    returned, by_id, n, q = _drifted_window(unmatched=34, repeats=17)
    assert window_comparison(returned, "domain", n, q, lambda: by_id)["ok"]


def test_a_row_held_by_both_with_different_queries_is_a_mismatch_even_with_drift():
    returned, by_id, n, q = _drifted_window(unmatched=1)
    by_id["d500.example"] += 1
    assert not window_comparison(returned, "domain", n, q + 1, lambda: by_id)["ok"]


def test_an_indexed_row_upstream_never_returned_counts_against_the_bound():
    returned, by_id, n, q = _drifted_window(unmatched=0, repeats=1)
    for i in range(3):  # three invented rows: more than twice the one repeat
        by_id["invented%d.example" % i] = 1
    assert not window_comparison(returned, "domain", n + 3, q + 3, lambda: by_id)["ok"]


def test_the_indexed_rows_are_only_read_when_the_totals_differ():
    distinct, returned = _canary_window()
    calls = []
    assert window_comparison(returned, "domain", len(distinct), 6501, lambda: calls.append(1))["ok"]
    assert not calls


def test_identity_is_one_string_for_upstream_json_and_a_splunk_field():
    assert identity(True) == identity("true") and identity(28) == identity("28") and identity("a.b") == "a.b"


# ------------------------------------------- the add-on against drifting pages ----


@pytest.fixture(scope="module")
def server():
    mock.ANALYTICS_PAGE = 40
    mock.ANALYTICS_OVERLAP = True  # the real fault: each page repeats the previous page's last row
    srv = ThreadingHTTPServer(("127.0.0.1", 0), mock.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield "http://127.0.0.1:%d" % srv.server_address[1]
    srv.shutdown()


def _read_all_pages(base, profile, analytic_type, start, end):
    """Every row, following the cursor with urllib: the test's own reading, as api_all()
    in tests/live does it. Repeats are kept."""
    rows, cursor = [], None
    for _ in range(1000):
        q = {"from": start, "to": end, "limit": 500}
        if cursor:
            q["cursor"] = cursor
        req = urllib.request.Request("%s/profiles/%s/analytics/%s?%s" % (base, profile, analytic_type, urllib.parse.urlencode(q)),
                                     headers={"X-Api-Key": "k"})
        with urllib.request.urlopen(req, timeout=30) as r:
            body = json.load(r)
        rows += body["data"]
        cursor = body["meta"]["pagination"].get("cursor")
        if not cursor:
            return rows
    raise AssertionError("pagination did not end")


@pytest.mark.parametrize("analytic_type,ident", [("domains", "domain"), ("ips", "ip"), ("status", "status")])
def test_the_add_on_matches_the_oracle_on_a_drifting_upstream(server, analytic_type, ident):
    start, end = 1_700_000_000_000, 1_700_000_000_000 + 3_600_000
    returned = _read_all_pages(server, "mockprofile", analytic_type, start, end)
    added = nd.Client("k", base=server).analytics("mockprofile", analytic_type, start, end)
    got_n, got_q = len(added), sum(r["queries"] for r in added)
    res = window_comparison(returned, ident, got_n, got_q)
    assert res["ok"], res
    if analytic_type == "domains":
        assert res["repeats"] >= 10, "the mock produced no repeated rows, so this proves nothing"
        # the rule it replaces is red here: upstream returned more rows than the add-on kept
        assert len(returned) != got_n and sum(r["queries"] for r in returned) != got_q
