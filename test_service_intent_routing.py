import inbound_email


def test_construction_only_routes_to_construction():
    assert inbound_email._service_companies("Kitchen remodel quote", "Need a bathroom remodel and drywall repair") == ["construction"]


def test_cleaning_only_routes_to_broom():
    assert inbound_email._service_companies("Move-out cleaning", "Need deep clean and turnover for Airbnb STR co-hosting") == ["broom"]


def test_explicit_dual_request_routes_to_both():
    assert inbound_email._service_companies("Remodel and cleaning", "Need kitchen remodel and also need cleaning after construction") == ["construction", "broom"]
