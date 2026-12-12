"""GET /products/{id}/restock-plan — packs to buy to reach a target stock."""

PRODUCT_ID = 7  # ACC-TAPE-01: stock 3, minimum 10, cost 6.0


def _plan(client, headers, product_id=PRODUCT_ID, **params):
    return client.get(f"/products/{product_id}/restock-plan", headers=headers, params=params)


def test_requires_auth(client):
    assert client.get(f"/products/{PRODUCT_ID}/restock-plan").status_code == 401


def test_default_target_is_minimum_stock(client, api_key_headers):
    assert _plan(client, api_key_headers).json() == {
        "product_id": 7, "sku": "ACC-TAPE-01", "current_stock": 3, "target": 10,
        "units_needed": 7, "pack_size": 1, "packs": 7, "units_to_order": 7,
        "stock_after": 10, "estimated_cost": 42.0, "currency": "USD",
    }


def test_whole_packs_round_up(client, api_key_headers):
    body = _plan(client, api_key_headers, pack_size=4).json()
    assert (body["packs"], body["units_to_order"], body["stock_after"], body["estimated_cost"]) \
        == (2, 8, 11, 48.0)


def test_custom_target(client, api_key_headers):
    body = _plan(client, api_key_headers, target=20, pack_size=6).json()
    assert (body["units_needed"], body["packs"], body["units_to_order"], body["estimated_cost"]) \
        == (17, 3, 18, 108.0)


def test_target_already_reached(client, api_key_headers):
    body = _plan(client, api_key_headers, target=2).json()
    assert (body["units_needed"], body["packs"], body["estimated_cost"], body["stock_after"]) \
        == (0, 0, 0.0, 3)


def test_validation(client, api_key_headers):
    for params in ({"pack_size": 0}, {"pack_size": 101}, {"target": -1}):
        assert _plan(client, api_key_headers, **params).status_code == 422


def test_unknown_product(client, api_key_headers):
    assert _plan(client, api_key_headers, product_id=9999).status_code == 404
