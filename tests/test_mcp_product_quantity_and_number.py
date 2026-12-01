"""MCP tools get_product (quantity) and order_by_number (normalised number)."""
import pytest

import mcp_server

PRODUCT_ID = 7  # ACC-TAPE-01: 3 in stock, sells at 14.0


@pytest.fixture
def api(client, monkeypatch):
    def _get(path, params=None):
        res = client.get(path, params=params, headers=mcp_server._headers())
        res.raise_for_status()
        return res.json()

    monkeypatch.setattr(mcp_server, "_get", _get)


def test_default_quantity_is_one(api):
    body = mcp_server.get_product(PRODUCT_ID)
    assert body["sku"] == "ACC-TAPE-01"
    assert body["requested_quantity"] == 1
    assert body["can_fulfill"] is True
    assert body["shortfall"] == 0
    assert body["line_total"] == 14.0


def test_more_than_stock(api):
    body = mcp_server.get_product(PRODUCT_ID, quantity=5)
    assert body["can_fulfill"] is False
    assert body["shortfall"] == 2
    assert body["line_total"] == 70.0


def test_quantity_must_be_positive(api):
    with pytest.raises(ValueError):
        mcp_server.get_product(PRODUCT_ID, quantity=0)


def test_order_number_with_spaces(api, client, api_key_headers):
    number = client.get("/orders/1", headers=api_key_headers).json()["order_number"]
    assert mcp_server.order_by_number(f"  {number}  ")["id"] == 1


def test_blank_order_number(api):
    with pytest.raises(ValueError):
        mcp_server.order_by_number("   ")
