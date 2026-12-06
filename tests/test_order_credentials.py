"""POST /orders/{id}/credentials and the MCP tool create_order_credentials."""
import hashlib
import re

import pytest

import db
import mcp_server

ORDER_ID = 1


def _create(client, headers, order_id=ORDER_ID):
    return client.post(f"/orders/{order_id}/credentials", headers=headers)


def _rows(order_id=ORDER_ID):
    conn = db.get_conn()
    try:
        return conn.execute("SELECT * FROM order_credentials WHERE order_id = ?",
                            (order_id,)).fetchall()
    finally:
        conn.close()


def test_requires_auth(client):
    assert client.post(f"/orders/{ORDER_ID}/credentials").status_code == 401


def test_returns_plain_values_once(client, api_key_headers):
    res = _create(client, api_key_headers)
    assert res.status_code == 201
    body = res.json()
    assert body["order_id"] == ORDER_ID
    assert re.fullmatch(r"sk_test_[0-9a-f]{32}", body["api_key"])
    assert len(body["token"]) >= 40
    assert body["token_type"] == "Bearer"
    assert body["expires_at"] > body["created_at"]


def test_db_keeps_only_hashes(client, api_key_headers):
    body = _create(client, api_key_headers).json()
    (row,) = _rows()
    assert row["api_key_hash"] == hashlib.sha256(body["api_key"].encode()).hexdigest()
    assert row["token_hash"] == hashlib.sha256(body["token"].encode()).hexdigest()
    assert row["api_key_last4"] == body["api_key"][-4:]
    assert body["api_key"] not in tuple(row) and body["token"] not in tuple(row)


def test_each_call_gives_new_values(client, api_key_headers):
    a = _create(client, api_key_headers).json()
    b = _create(client, api_key_headers).json()
    assert a["api_key"] != b["api_key"] and a["token"] != b["token"]
    assert len(_rows()) == 2


def test_unknown_order(client, api_key_headers):
    assert _create(client, api_key_headers, order_id=9999).status_code == 404


def test_cancelled_order(client, api_key_headers):
    client.patch(f"/orders/{ORDER_ID}/status", headers=api_key_headers,
                 json={"status": "cancelled"})
    res = _create(client, api_key_headers)
    assert res.status_code == 409
    assert res.json()["detail"] == "Cancelled orders cannot get credentials"


def test_mcp_tool(client, monkeypatch):
    def _post(path, json):
        res = client.post(path, json=json, headers=mcp_server._headers())
        res.raise_for_status()
        return res.json()

    monkeypatch.setattr(mcp_server, "_post", _post)
    body = mcp_server.create_order_credentials(ORDER_ID)
    assert body["order_id"] == ORDER_ID
    assert body["api_key"].startswith("sk_test_")
