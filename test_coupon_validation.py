"""Coupon validation must be read-only and must price discounts server-side."""

import asyncio

import construction_main as cm


class _CouponDB:
    def __init__(self, row):
        self.row = row
        self.queries = []
        self.commits = 0

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query, params=()):
        self.queries.append(query)

    def fetchone(self):
        return self.row

    def commit(self):
        self.commits += 1

    def rollback(self):
        return None


def _coupon_row(**overrides):
    row = {
        "code": "BOOK5",
        "discount_type": "percent",
        "discount_value": 5.0,
        "min_project_amount": 0,
        "max_uses": 0,
        "uses_count": 0,
        "active": True,
        "expires_at": None,
    }
    row.update(overrides)
    return row


def test_validation_is_read_only_and_does_not_consume_a_use():
    db = _CouponDB(_coupon_row())

    result = cm._resolve_coupon(db, "book5", 10_000)

    assert result["valid"] is True
    assert result["code"] == "BOOK5"
    assert result["discount"] == 500.0
    assert not any("UPDATE" in query.upper() for query in db.queries)
    assert db.commits == 0


def test_discount_is_computed_from_stored_rules_not_client_input():
    db = _CouponDB(_coupon_row(discount_type="flat", discount_value=250.0))

    # project_amount is the only client input and it can only cap a flat
    # discount; a client-supplied discount amount is never accepted.
    result = cm._resolve_coupon(db, "NEWBUILD25", 100)

    assert result["valid"] is True
    assert result["discount"] == 100.0


def test_flat_coupon_without_known_amount_returns_full_value():
    db = _CouponDB(_coupon_row(code="REFER200", discount_type="flat", discount_value=200.0))

    result = cm._resolve_coupon(db, "REFER200", 0)

    assert result["valid"] is True
    assert result["discount"] == 200.0


def test_minimum_project_amount_only_enforced_when_amount_known():
    db = _CouponDB(_coupon_row(min_project_amount=5000))

    assert cm._resolve_coupon(db, "BOOK5", 0)["valid"] is True
    assert cm._resolve_coupon(db, "BOOK5", 1000)["valid"] is False


def test_inactive_expired_and_exhausted_coupons_are_rejected():
    assert cm._resolve_coupon(_CouponDB(_coupon_row(active=False)), "BOOK5")["valid"] is False

    from datetime import datetime, timedelta, timezone

    expired = _coupon_row(expires_at=datetime.now(timezone.utc) - timedelta(days=1))
    assert cm._resolve_coupon(_CouponDB(expired), "BOOK5")["valid"] is False

    exhausted = _coupon_row(max_uses=5, uses_count=5)
    assert cm._resolve_coupon(_CouponDB(exhausted), "BOOK5")["valid"] is False


def test_invalid_amounts_and_codes_do_not_crash():
    db = _CouponDB(_coupon_row())

    assert cm._resolve_coupon(db, "", 0)["valid"] is False
    for bad_amount in ("not-a-number", float("nan"), float("inf"), -50):
        result = cm._resolve_coupon(db, "BOOK5", bad_amount)
        assert result["valid"] is True
        assert result["discount"] == 0.0


def test_validate_endpoint_returns_json_without_consuming_use():
    db = _CouponDB(_coupon_row())

    class _Request:
        async def json(self):
            return {"code": "BOOK5", "project_amount": 20000}

    response = asyncio.run(cm.validate_coupon(_Request(), db=db))

    assert response.status_code == 200
    assert b'"valid":true' in response.body.replace(b" ", b"")
    assert not any("UPDATE" in query.upper() for query in db.queries)
