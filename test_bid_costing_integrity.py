"""Bid actuals must exclude rejected time and never double-enter labor."""

import bid_costing


class _Cursor:
    def __init__(self, db):
        self.db = db
        self.rows = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=()):
        self.db.queries.append((" ".join(sql.split()), params))
        rows = self.db.responses.pop(0) if self.db.responses else []
        self.rows = list(rows) if isinstance(rows, list) else [rows]

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


class _Db:
    def __init__(self, responses):
        self.responses = list(responses)
        self.queries = []

    def cursor(self):
        return _Cursor(self)


def test_labor_actual_excludes_rejected_time_and_prices_explicit_overtime():
    db = _Db([
        {"t": "timesheets"}, {"t": "crew"}, {"t": "projects"},
        {"n": 2, "hours": 42, "hourly_hours": 42, "labor_cost": 900,
         "salaried_hours": 0},
    ])
    result = bid_costing.labor_actual(db, 7)
    assert result["labor_cost"] == 900
    sql = db.queries[-1][0]
    assert "t.status <> 'rejected'" in sql
    assert "work_type" in sql and "1.5" in sql


def test_board_numbers_do_not_double_count_manual_labor():
    db = _Db([
        {"t": "timesheets"}, {"t": "crew"}, {"t": "projects"},
        [{"bid_id": 7, "labor": 900}],
        [{"bid_id": 7, "actual": 50, "estimated": 1000}],
    ])
    result = bid_costing.board_numbers(db)
    assert result[7]["labor"] == 900
    assert result[7]["other"] == 50
    assert result[7]["actual"] == 950
    cost_sql = db.queries[-1][0]
    assert "SUM(actual) FILTER (WHERE category <> 'labor')" in cost_sql
    labor_sql = db.queries[-2][0]
    assert "t.status <> 'rejected'" in labor_sql


def test_board_numbers_still_reads_bid_costs_without_time_tables():
    db = _Db([
        {"t": False},
        [{"bid_id": 7, "actual": 250, "estimated": 1000}],
    ])
    result = bid_costing.board_numbers(db)
    assert result[7] == {"labor": 0.0, "other": 250.0,
                         "estimated": 1000.0, "actual": 250.0}
    assert any("FROM bid_costs" in sql for sql, _ in db.queries)


def test_analytics_does_not_report_margin_on_unpriced_won_jobs():
    db = _Db([
        [{"status": "won", "n": 2, "amt": 110000}],
        {"t": True}, {"t": True}, {"t": True},
        [
            {"id": 1, "name": "Unpriced", "trade": "Framing",
             "revenue": 100000, "won_date": None, "cost": 0},
            {"id": 2, "name": "Priced", "trade": "Framing",
             "revenue": 10000, "won_date": None, "cost": 8000},
        ],
        [],
    ])
    result = bid_costing.analytics(db)
    assert result["won_jobs"][0]["margin"] is None
    assert result["won_jobs"][0]["margin_pct"] is None
    assert result["won_jobs"][1]["margin"] == 2000.0
    assert result["portfolio_revenue"] == 10000.0
    assert result["portfolio_cost"] == 8000.0
    assert result["portfolio_margin"] == 2000.0
    assert result["portfolio_margin_pct"] == 20.0
