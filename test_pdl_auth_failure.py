"""A rejected PDL key must never look like "this person has no phone".

    python3 -m pytest test_pdl_auth_failure.py -v

Measured on 2026-10-10 against the live API with the production key: ten real
Norfolk permit addresses returned zero records under every query shape tried
(exact address string, with and without the residential filter, and
street+city components). Raw HTTP showed why -- a 401 on all of them.

PDL returns a byte-identical body for the real key, a deliberately invalid key
and an empty key:

    HTTP 401 {"error": {"type": ["authentication_error"],
                        "message": "Your request is missing an api key."}}

so a dead credential cannot be told apart from a missing header by reading the
response. It has to be surfaced explicitly, which is what these tests pin --
alongside the caching rule that makes fixing the key actually work.

No network: the PDL client is stubbed.
"""
import pytest

import enrichment
import pdl_contact_service as pdl


class _Resp:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


AUTH_BODY = {"status": 401,
             "error": {"type": ["authentication_error"],
                       "message": "Your request is missing an api key."}}


def _stub(monkeypatch, resp):
    import sys, types
    mod = types.ModuleType("peopledatalabs")

    class PDLPY:
        def __init__(self, api_key=""):
            self.person = types.SimpleNamespace(search=lambda **kw: resp)

    mod.PDLPY = PDLPY
    monkeypatch.setitem(sys.modules, "peopledatalabs", mod)


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv("PDL_API_KEY", "x" * 64)
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused/unused")
    enrichment.SCHEMA_READY = False


# ── the provider layer ──────────────────────────────────

def test_auth_failure_is_not_a_miss(configured, monkeypatch):
    _stub(monkeypatch, _Resp(401, AUTH_BODY))
    out = enrichment._enrich_address("4701 Winthrop Street, Norfolk, VA 23513")
    assert out.get("_auth_failed") is True
    assert "rejected the API key" in out["message"]


def test_a_real_miss_is_still_a_miss(configured, monkeypatch):
    """The distinction this file exists to protect: 0 results != 401."""
    _stub(monkeypatch, _Resp(200, {"total": 0, "data": []}))
    out = enrichment._enrich_address("4701 Winthrop Street, Norfolk, VA 23513")
    assert out == {}
    assert "_auth_failed" not in out


def test_a_real_hit_is_unaffected(configured, monkeypatch):
    # PDL returns the email under "address" and the phone under "number";
    # _pick_email/_pick_phone read exactly those keys.
    _stub(monkeypatch, _Resp(200, {"total": 1, "data": [{
        "first_name": "Ada", "last_name": "Byron",
        "emails": [{"address": "ada@example.com"}],
        "phone_numbers": [{"number": "+17555550100"}]}]}))
    out = enrichment._enrich_address("x")
    assert out.get("email") == "ada@example.com"
    assert "_auth_failed" not in out


# ── the service layer ───────────────────────────────────

def test_fetch_contact_reports_the_credential_fault(configured, monkeypatch):
    """The regression: this used to say 'No contact found for this address',
    on every lead, which reads like thin data rather than a dead key."""
    _stub(monkeypatch, _Resp(401, AUTH_BODY))
    out = pdl.fetch_contact("4701 Winthrop Street, Norfolk, VA 23513")
    assert out["found"] is False
    assert out.get("auth_failed") is True
    assert "No contact found" not in out.get("message", "")
    assert "EVERY address" in out["message"]


def test_genuine_miss_still_says_no_contact_found(configured, monkeypatch):
    _stub(monkeypatch, _Resp(200, {"total": 0, "data": []}))
    out = pdl.fetch_contact("4701 Winthrop Street, Norfolk, VA 23513")
    assert out["found"] is False
    assert "No contact found" in out["message"]
    assert not out.get("auth_failed")


# ── caching: the rule that makes fixing the key work ────

class _Cur:
    def __init__(self):
        self.executed = []
        self.rowcount = 0

    def execute(self, sql, params=None):
        self.executed.append(sql)
        self.rowcount = 1

    def fetchone(self):
        return None


def test_auth_failure_is_never_cached(configured, monkeypatch):
    """If a credential fault were cached, repairing the key would change
    nothing and every address would stay negative until someone hand-cleared
    the table."""
    _stub(monkeypatch, _Resp(401, AUTH_BODY))
    cur = _Cur()
    pdl.lookup("4701 Winthrop Street", "Norfolk", "VA", "23513", cur=cur)
    wrote_cache = any("INSERT INTO pdl_contact_cache" in s for s in cur.executed)
    assert not wrote_cache, "a rejected key must not poison the negative cache"


def test_genuine_miss_is_still_cached(configured, monkeypatch):
    """The whole reason the cache exists: do not re-bill a dead address."""
    _stub(monkeypatch, _Resp(200, {"total": 0, "data": []}))
    cur = _Cur()
    pdl.lookup("4701 Winthrop Street", "Norfolk", "VA", "23513", cur=cur)
    assert any("INSERT INTO pdl_contact_cache" in s for s in cur.executed)


def test_purge_helper_targets_only_negative_rows(configured, monkeypatch):
    """Clearing the cache after a repair must not throw away real hits."""
    import construction_main
    purges = getattr(construction_main, "purge_pdl_negative_cache", None)
    assert callable(purges), "no way to clear misses created under a dead key"
    sqls = []
    cur = _Cur()
    cur.fetchone = lambda: type("R", (), {"found": False})()
    purges(cur)
    sqls = cur.executed
    assert any("found = FALSE" in s or "found=FALSE" in s for s in sqls)
    assert not any("DELETE FROM pdl_contact_cache" in s and "TRUE" in s for s in sqls)

# ── non-401 faults: the same trap, one status code over ────────────
#
# Found on 2026-10-14. With the key repaired, every query still returned
# HTTP 400 "Unable to parse input SQL query" -- including the bare
# datasets="person". _enrich_address only special-cased 401/403, so the 400
# fell through to `if not data.get("total")` and returned {}. fetch_contact
# then reported "No contact found for this address" for all 1,147 leads,
# which is indistinguishable from sparse data. The integration was broken and
# looked healthy.

@pytest.mark.parametrize("status", [400, 429, 500, 503])
def test_non_auth_fault_is_not_a_miss(configured, monkeypatch, status):
    body = {"status": status,
            "error": {"type": ["invalid_request_error"],
                      "message": "Unable to parse input SQL query."}}
    _stub(monkeypatch, _Resp(status, body))
    out = enrichment._enrich_address("4701 Winthrop Street, Norfolk, VA 23513")
    assert out.get("_provider_error") is True, out
    assert out["_status"] == status
    assert "provider fault" in out["message"].lower()
    assert "EVERY address" not in out["message"]
    assert "_auth_failed" not in out


def test_400_points_at_dataset_access(configured, monkeypatch):
    """A 400 on a valid-looking query usually means the plan cannot serve it."""
    body = {"status": 400,
            "error": {"type": ["invalid_request_error"],
                      "message": "Unable to parse input SQL query."}}
    _stub(monkeypatch, _Resp(400, body))
    out = enrichment._enrich_address("4701 Winthrop Street, Norfolk, VA 23513")
    assert "Person dataset" in out["message"]


def test_429_says_rate_limited(configured, monkeypatch):
    body = {"status": 429,
            "error": {"type": ["rate_limit_error"], "message": "too quickly"}}
    _stub(monkeypatch, _Resp(429, body))
    out = enrichment._enrich_address("4701 Winthrop Street, Norfolk, VA 23513")
    assert "Rate limited" in out["message"]


def test_fetch_contact_surfaces_the_provider_fault(configured, monkeypatch):
    """The end-to-end regression: this must not read as a missing contact."""
    body = {"status": 400,
            "error": {"type": ["invalid_request_error"],
                      "message": "Unable to parse input SQL query."}}
    _stub(monkeypatch, _Resp(400, body))
    out = pdl.fetch_contact("4701 Winthrop Street, Norfolk, VA 23513")
    assert out["found"] is False
    assert out.get("provider_error") is True
    assert "No contact found" not in out.get("message", "")
    assert "provider fault" in out["message"].lower()


def test_200_zero_results_is_still_the_only_miss(configured, monkeypatch):
    """Guards the boundary: a real empty result must stay a plain miss."""
    _stub(monkeypatch, _Resp(200, {"total": 0, "data": []}))
    out = enrichment._enrich_address("4701 Winthrop Street, Norfolk, VA 23513")
    assert out == {}
    assert "_provider_error" not in out


# ── batch enrichment must not stamp provider faults as successful ──────────

class _EnrichCur:
    def __init__(self, db):
        self.db = db
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.db.queries.append((sql, params))
        if sql.strip().upper().startswith("SELECT"):
            self._rows = list(self.db.rows)
        else:
            self._rows = []

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _EnrichDB:
    def __init__(self, rows):
        self.rows = list(rows)
        self.queries = []
        self.commits = 0

    def cursor(self):
        return _EnrichCur(self)

    def commit(self):
        self.commits += 1

    def close(self):
        pass


def _stub_count(monkeypatch, resp):
    import sys
    import types

    calls = []
    mod = types.ModuleType("peopledatalabs")

    class PDLPY:
        def __init__(self, api_key=""):
            outer = self

            class _Person:
                def search(self_inner, **kwargs):
                    calls.append(kwargs)
                    return resp

            outer.person = _Person()

    mod.PDLPY = PDLPY
    monkeypatch.setitem(sys.modules, "peopledatalabs", mod)
    return calls


def _permit_row(lead_id, address="123 Main St, Norfolk, VA 23513"):
    return {
        "id": lead_id, "name": "Test Customer", "email": "", "phone": "",
        "address": address, "analysis_json": None,
    }


@pytest.mark.parametrize("status", [401, 403, 400, 429, 500])
def test_pending_dry_run_aborts_on_provider_fault(configured, monkeypatch, status):
    db = _EnrichDB([_permit_row(1), _permit_row(2)])
    monkeypatch.setattr(enrichment.psycopg, "connect", lambda *a, **k: db)
    calls = _stub_count(monkeypatch, _Resp(status, {"status": status}))
    enrichment.LAST_RUN.clear()

    assert enrichment.enrich_pending_leads(limit=5, dry_run=True) == 0

    assert enrichment.LAST_RUN["hits"] == 0
    assert enrichment.LAST_RUN["misses"] == 0
    assert enrichment.LAST_RUN["cost_usd"] == 0
    assert enrichment.LAST_RUN.get("error")
    assert len(calls) == 1, "a provider fault must abort before spending on row 2"
    selects = [sql for sql, _ in db.queries if "SELECT id, name" in sql]
    assert selects and all("COALESCE(analysis_json::text, '')" in sql for sql in selects)
    assert not any(sql.strip().upper().startswith("UPDATE") for sql, _ in db.queries)


@pytest.mark.parametrize("status,flag", [(401, "_auth_failed"), (429, "_provider_error")])
def test_pending_real_run_never_stamps_enriched_on_fault(
        configured, monkeypatch, status, flag):
    db = _EnrichDB([_permit_row(1), _permit_row(2)])
    monkeypatch.setattr(enrichment.psycopg, "connect", lambda *a, **k: db)
    calls = _stub_count(monkeypatch, _Resp(status, {"status": status}))

    assert enrichment.enrich_pending_leads(limit=5, dry_run=False) == 0

    assert len(calls) == 1
    assert db.commits == 0
    assert not any(sql.strip().upper().startswith("UPDATE") for sql, _ in db.queries)
    out = enrichment._enrich_address("123 Main St, Norfolk, VA 23513")
    assert out.get(flag) is True


@pytest.mark.parametrize("status", [401, 400, 429])
def test_str_enrichment_aborts_on_address_provider_fault(configured, monkeypatch, status):
    row = {
        "id": 7, "name": "Test Host", "email": "", "phone": "",
        "address": "123 Main St, Norfolk, VA 23513",
        "analysis_json": '{"host_name": "Test Host", "market": "Norfolk"}',
    }
    db = _EnrichDB([row])
    monkeypatch.setattr(enrichment.psycopg, "connect", lambda *a, **k: db)
    calls = _stub_count(monkeypatch, _Resp(status, {"status": status}))

    assert enrichment.enrich_str_leads(limit=5) == 0

    assert len(calls) == 1, "must abort instead of falling through to name+market"
    assert db.commits == 0
    assert not any(sql.strip().upper().startswith("UPDATE") for sql, _ in db.queries)
    selects = [sql for sql, _ in db.queries if "SELECT id, name" in sql]
    assert selects and all("COALESCE(analysis_json::text, '')" in sql for sql in selects)


def test_str_enrichment_aborts_on_name_provider_fault(configured, monkeypatch):
    row = {
        "id": 8, "name": "Test Host", "email": "", "phone": "", "address": "",
        "analysis_json": '{"host_name": "Test Host", "market": "Norfolk"}',
    }
    db = _EnrichDB([row])
    monkeypatch.setattr(enrichment.psycopg, "connect", lambda *a, **k: db)
    calls = _stub_count(monkeypatch, _Resp(401, AUTH_BODY))

    assert enrichment.enrich_str_leads(limit=5) == 0

    assert len(calls) == 1
    assert db.commits == 0
    assert not any(sql.strip().upper().startswith("UPDATE") for sql, _ in db.queries)


def test_enrich_name_checks_status_and_escapes_values(configured, monkeypatch):
    _stub_count(monkeypatch, _Resp(401, AUTH_BODY))
    out = enrichment._enrich_name("Test Person", "Norfolk")
    assert out.get("_auth_failed") is True

    _stub_count(monkeypatch, _Resp(429, {"status": 429}))
    out = enrichment._enrich_name("Test Person", "Norfolk")
    assert out.get("_provider_error") is True

    resp = _Resp(200, {
        "total": 1,
        "data": [{
            "first_name": "Test", "last_name": "Person",
            "emails": [{"address": "host@example.com"}],
            "phone_numbers": [{"number": "+15555550100"}],
        }],
    })
    calls = _stub_count(monkeypatch, resp)
    hit = enrichment._enrich_name('Test "Person"', "Nor\\folk")
    assert hit["email"] == "host@example.com"
    sql = calls[0]["sql"]
    assert 'Test \\"Person\\"' in sql
    assert "Nor\\\\folk" in sql


def test_enrich_address_escapes_address_and_rejects_malformed_payloads(configured, monkeypatch):
    calls = _stub_count(monkeypatch, _Resp(200, {"total": 0, "data": []}))
    enrichment._enrich_address('123 "Main" St\\A')
    sql = calls[0]["sql"]
    assert '123 \\"Main\\" St\\\\A' in sql

    for payload in (["not", "a", "dict"], {"total": 1, "data": []},
                    {"total": 1, "data": ["bad"]}, {"total": 1}):
        _stub(monkeypatch, _Resp(200, payload))
        assert enrichment._enrich_address("123 Main St") == {}


def test_enrich_name_rejects_malformed_payloads(configured, monkeypatch):
    for payload in (["not", "a", "dict"], {"total": 1, "data": []},
                    {"total": 1, "data": [None]}, {"total": 1}):
        _stub(monkeypatch, _Resp(200, payload))
        assert enrichment._enrich_name("Test Person", "Norfolk") == {}


@pytest.mark.parametrize("raw", ["null", "[]", '"text"'])
def test_address_from_lead_tolerates_non_dict_analysis_json(raw):
    assert enrichment._address_from_lead(
        {"address": "", "analysis_json": raw}) == ""
    assert enrichment._address_from_lead(
        {"address": "", "analysis_json": '{"address":"123 Main St","city":"Norfolk"}'}
    ) == "123 Main St, Norfolk"
