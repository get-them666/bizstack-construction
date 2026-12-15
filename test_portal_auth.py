"""Client portal password hashing.

Email/password is the portal's front door, so the hash must be salted and a
malformed stored value must fail closed rather than let someone in.
"""
import portal_service


def test_password_round_trip():
    stored = portal_service.hash_password("correct horse battery staple")
    assert portal_service.verify_password("correct horse battery staple", stored)
    assert not portal_service.verify_password("wrong", stored)


def test_password_hashes_are_salted():
    assert portal_service.hash_password("same password") != portal_service.hash_password("same password")


def test_malformed_hash_fails_closed():
    assert not portal_service.verify_password("anything", "")
    assert not portal_service.verify_password("anything", "not-a-hash")


def test_portal_otp_verification_locks_the_code_row(monkeypatch):
    class FakeDB:
        def __init__(self):
            self.select = ""

        def cursor(self):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, query, params=()):
            if "SELECT * FROM login_otps" in query:
                self.select = query

        def fetchone(self):
            return {
                "id": 11, "expires_at": None, "attempts": 0,
                "code_hash": "test-hash",
            }

        def commit(self):
            return None

    monkeypatch.setattr(portal_service.auth_service, "verify_otp", lambda *args: True)
    db = FakeDB()

    ok, reason = portal_service.verify_otp_code(db, 4, portal_service.OTP_RESET, "123456")

    assert ok
    assert not reason
    assert "FOR UPDATE" in db.select.upper()
