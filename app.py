"""
Sailtrim Demo API — Inventory & Orders
FastAPI + SQLite. Exactly 27 endpoints.

Auth: every endpoint except GET /health requires EITHER an API key
(X-API-Key header) OR a Bearer token (Authorization: Bearer <token>).
"""
import hashlib
import math
import os
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, Query
from pydantic import BaseModel, Field

from auth import require_auth
from db import get_conn, init_db, now_iso

app = FastAPI(
    title="Sailtrim Demo API",
    description="Inventory & Orders demo — protected by API key or Bearer token.",
    version="1.0.0",
)


@app.on_event("startup")
def _startup():
    init_db(seed=True)


# --------------------------------------------------------------------------- #
# Schemas
# --------------------------------------------------------------------------- #
class ProductIn(BaseModel):
    name: str
    sku: str
    description: Optional[str] = None
    quantity: int = 0
    minimum_stock: int = 0
    unit: str = "unit"
    cost_price: float = 0
    sale_price: float = 0
    currency: str = "USD"


class ProductUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    quantity: Optional[int] = None
    minimum_stock: Optional[int] = None
    unit: Optional[str] = None
    cost_price: Optional[float] = None
    sale_price: Optional[float] = None
    currency: Optional[str] = None


class StockAdjust(BaseModel):
    delta: int = Field(..., description="Positive to add stock, negative to remove")
    reason: Optional[str] = None
    # Optional lock: the quantity the caller last saw. A different current stock is a 409.
    expected_quantity: Optional[int] = Field(None, ge=0)


class BulkAdjustItem(BaseModel):
    sku: str
    delta: int = Field(..., description="Positive to add stock, negative to remove")


class BulkAdjustIn(BaseModel):
    items: list[BulkAdjustItem] = Field(..., min_length=1, max_length=100)
    reason: Optional[str] = None


class OrderItemIn(BaseModel):
    sku: str
    quantity: int = Field(..., gt=0)


class OrderIn(BaseModel):
    customer_name: str
    customer_email: Optional[str] = None
    customer_phone: Optional[str] = None
    items: list[OrderItemIn]
    notes: Optional[str] = None


class OrderItemsIn(BaseModel):
    items: list[OrderItemIn] = Field(..., min_length=1, max_length=50)
    # Optional lock: the total the caller last saw. A different current total is a 409.
    expected_total: Optional[float] = Field(None, ge=0)


class StatusIn(BaseModel):
    status: str = Field(..., description="pending | accepted | cancelled")


def _product_dict(row):
    d = dict(row)
    d["low_stock"] = d["quantity"] <= d["minimum_stock"]
    return d


def _valid_date(value):
    """True if value is a plain YYYY-MM-DD date."""
    try:
        datetime.strptime(value, "%Y-%m-%d")
        return True
    except ValueError:
        return False


def _generate_order_number(conn):
    c = conn.execute("SELECT COUNT(*) AS c FROM orders").fetchone()["c"]
    return f"ORD-{datetime.now().year}-{(c + 1):04d}"


# --------------------------------------------------------------------------- #
# 1. Health (public)
# --------------------------------------------------------------------------- #
@app.get("/health", tags=["system"])
def health():
    return {"status": "ok", "service": "sailtrim-demo-api", "time": now_iso()}


# --------------------------------------------------------------------------- #
# Products
# --------------------------------------------------------------------------- #
# 2. Create product
@app.post("/products", tags=["products"], dependencies=[Depends(require_auth)])
def create_product(body: ProductIn):
    conn = get_conn()
    try:
        ts = now_iso()
        try:
            cur = conn.execute(
                """INSERT INTO products
                (name, sku, description, quantity, minimum_stock, unit,
                 cost_price, sale_price, currency, created_at, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (body.name, body.sku, body.description, body.quantity,
                 body.minimum_stock, body.unit, body.cost_price,
                 body.sale_price, body.currency, ts, ts),
            )
        except Exception:
            raise HTTPException(status_code=409, detail=f"SKU '{body.sku}' already exists")
        conn.commit()
        row = conn.execute("SELECT * FROM products WHERE id = ?", (cur.lastrowid,)).fetchone()
        return _product_dict(row)
    finally:
        conn.close()


# 3. List products (with search + low-stock filter)
@app.get("/products", tags=["products"], dependencies=[Depends(require_auth)])
def list_products(
    q: Optional[str] = Query(None, description="Search name or SKU"),
    low_stock: bool = False,
    limit: int = 50,
    offset: int = 0,
):
    conn = get_conn()
    try:
        sql = "SELECT * FROM products WHERE 1=1"
        args: list = []
        if q:
            sql += " AND (name LIKE ? OR sku LIKE ?)"
            args += [f"%{q}%", f"%{q}%"]
        if low_stock:
            sql += " AND quantity <= minimum_stock"
        sql += " ORDER BY name LIMIT ? OFFSET ?"
        args += [limit, offset]
        rows = conn.execute(sql, args).fetchall()
        return {"count": len(rows), "items": [_product_dict(r) for r in rows]}
    finally:
        conn.close()


# 4. Low-stock products (dedicated route)
@app.get("/products/low-stock", tags=["products"], dependencies=[Depends(require_auth)])
def low_stock_products():
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM products WHERE quantity <= minimum_stock ORDER BY quantity ASC"
        ).fetchall()
        # shortfall: units missing to get back up to minimum_stock (0 when exactly at it).
        items = [{**_product_dict(r), "shortfall": r["minimum_stock"] - r["quantity"]}
                 for r in rows]
        return {
            "count": len(items),
            "total_shortfall": sum(i["shortfall"] for i in items),
            "items": items,
        }
    finally:
        conn.close()


# 19. Bulk stock adjustment (all or nothing)
# Declared before the /products/{product_id} routes, like /products/low-stock.
@app.post("/products/bulk-adjust", tags=["products"], dependencies=[Depends(require_auth)])
def bulk_adjust_stock(body: BulkAdjustIn):
    skus = [item.sku for item in body.items]
    duplicates = sorted({s for s in skus if skus.count(s) > 1})
    if duplicates:
        raise HTTPException(status_code=400,
                            detail=f"Each SKU may appear once; repeated: {', '.join(duplicates)}")
    conn = get_conn()
    try:
        # Validate every line before writing anything, so a bad line leaves
        # the whole inventory untouched.
        plan = []
        for item in body.items:
            row = conn.execute("SELECT * FROM products WHERE sku = ?", (item.sku,)).fetchone()
            if not row:
                raise HTTPException(status_code=400, detail=f"Unknown SKU '{item.sku}'")
            new_qty = row["quantity"] + item.delta
            if new_qty < 0:
                raise HTTPException(
                    status_code=400,
                    detail=f"Insufficient stock for {item.sku}: have {row['quantity']}, delta {item.delta}",
                )
            plan.append((row, item.delta, new_qty))

        ts = now_iso()
        for row, _, new_qty in plan:
            conn.execute("UPDATE products SET quantity = ?, updated_at = ? WHERE id = ?",
                         (new_qty, ts, row["id"]))
        conn.commit()

        adjusted = []
        for row, delta, _ in plan:
            updated = _product_dict(
                conn.execute("SELECT * FROM products WHERE id = ?", (row["id"],)).fetchone())
            adjusted.append({
                "product_id": updated["id"],
                "sku": updated["sku"],
                "previous_quantity": row["quantity"],
                "delta": delta,
                "quantity": updated["quantity"],
                "low_stock": updated["low_stock"],
            })
        return {
            "count": len(adjusted),
            "total_delta": sum(a["delta"] for a in adjusted),
            "reason": body.reason,
            "adjusted": adjusted,
        }
    finally:
        conn.close()


# 24. Reorder suggestions
# Declared before the /products/{product_id} routes, like /products/low-stock.
@app.get("/products/reorder-suggestions", tags=["products"],
         dependencies=[Depends(require_auth)])
def reorder_suggestions():
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM products WHERE quantity <= minimum_stock ORDER BY quantity ASC"
        ).fetchall()
        items = []
        for r in rows:
            # Restock up to twice the minimum so the product clears the threshold with margin.
            suggested = 2 * r["minimum_stock"] - r["quantity"]
            if suggested <= 0:  # only when minimum and quantity are both 0
                continue
            items.append({
                "id": r["id"],
                "sku": r["sku"],
                "name": r["name"],
                "quantity": r["quantity"],
                "minimum_stock": r["minimum_stock"],
                "suggested_order": suggested,
                "estimated_cost": round(suggested * r["cost_price"], 2),
            })
        return {
            "count": len(items),
            "total_units": sum(i["suggested_order"] for i in items),
            "estimated_cost": round(sum(i["estimated_cost"] for i in items), 2),
            "currency": "USD",
            "items": items,
        }
    finally:
        conn.close()


# 20. Get product by SKU
# Declared before the /products/{product_id} routes: /products/by-sku/orders
# would otherwise match /products/{product_id}/orders.
@app.get("/products/by-sku/{sku}", tags=["products"], dependencies=[Depends(require_auth)])
def get_product_by_sku(sku: str):
    conn = get_conn()
    try:
        row = conn.execute("SELECT * FROM products WHERE sku = ?", (sku,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail=f"No product with SKU '{sku}'")
        return _product_dict(row)
    finally:
        conn.close()


# 5. Get product
@app.get("/products/{product_id}", tags=["products"], dependencies=[Depends(require_auth)])
def get_product(product_id: int):
    conn = get_conn()
    try:
        row = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Product not found")
        return {
            **_product_dict(row),
            "stock_cost_value": round(row["quantity"] * row["cost_price"], 2),
            "stock_sale_value": round(row["quantity"] * row["sale_price"], 2),
            # Units missing to get back up to minimum_stock; 0 when at or above it.
            "units_to_minimum": max(0, row["minimum_stock"] - row["quantity"]),
        }
    finally:
        conn.close()


# 6. Update product
@app.put("/products/{product_id}", tags=["products"], dependencies=[Depends(require_auth)])
def update_product(product_id: int, body: ProductUpdate):
    conn = get_conn()
    try:
        row = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Product not found")
        fields = {k: v for k, v in body.model_dump().items() if v is not None}
        # The fields this request set, captured before updated_at joins them.
        updated_fields = list(fields)
        if fields:
            fields["updated_at"] = now_iso()
            sets = ", ".join(f"{k} = ?" for k in fields)
            conn.execute(f"UPDATE products SET {sets} WHERE id = ?",
                         [*fields.values(), product_id])
            conn.commit()
        row = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
        return {**_product_dict(row), "updated_fields": updated_fields}
    finally:
        conn.close()


# 7. Delete product
@app.delete("/products/{product_id}", tags=["products"], dependencies=[Depends(require_auth)])
def delete_product(product_id: int):
    conn = get_conn()
    try:
        row = conn.execute("SELECT sku FROM products WHERE id = ?", (product_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Product not found")
        conn.execute("DELETE FROM products WHERE id = ?", (product_id,))
        conn.commit()
        return {"deleted": True, "id": product_id, "sku": row["sku"]}
    finally:
        conn.close()


# 8. Adjust stock
@app.post("/products/{product_id}/adjust-stock", tags=["products"],
          dependencies=[Depends(require_auth)])
def adjust_stock(
    product_id: int,
    body: StockAdjust,
    dry_run: bool = Query(False, description="Validate and preview without saving"),
):
    conn = get_conn()
    try:
        row = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Product not found")
        if body.delta == 0:
            raise HTTPException(status_code=422, detail="delta cannot be 0")
        if body.expected_quantity is not None and body.expected_quantity != row["quantity"]:
            raise HTTPException(
                status_code=409,
                detail=f"Stock changed: expected {body.expected_quantity}, current {row['quantity']}",
            )
        new_qty = row["quantity"] + body.delta
        if new_qty < 0:
            raise HTTPException(status_code=409,
                                detail=f"Not enough stock: have {row['quantity']}, delta {body.delta}")
        if dry_run:
            # The product as it would be; nothing is written.
            product = _product_dict({**dict(row), "quantity": new_qty})
        else:
            conn.execute("UPDATE products SET quantity = ?, updated_at = ? WHERE id = ?",
                         (new_qty, now_iso(), product_id))
            conn.commit()
            product = _product_dict(
                conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone())
        return {"product": product, "previous_quantity": row["quantity"],
                "applied_delta": body.delta, "reason": body.reason, "dry_run": dry_run}
    finally:
        conn.close()


# 33. Can this many units be sold right now?
@app.get("/products/{product_id}/availability", tags=["products"],
         dependencies=[Depends(require_auth)])
def product_availability(product_id: int, quantity: int = Query(..., ge=1, le=10000)):
    conn = get_conn()
    try:
        row = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Product not found")
        left = row["quantity"] - quantity
        return {
            "product_id": row["id"],
            "sku": row["sku"],
            "requested": quantity,
            "available": row["quantity"],
            "can_fulfill": left >= 0,
            "shortfall": max(0, -left),
            # Only meaningful when the sale can happen.
            "low_stock_after": left <= row["minimum_stock"] if left >= 0 else None,
            "line_total": round(row["sale_price"] * quantity, 2),
            "currency": row["currency"],
        }
    finally:
        conn.close()


# 35. Price quote with volume discount and coupon (nothing stored, stock not checked)
_COUPONS = {"SAIL5": 5, "SAIL10": 10}


@app.get("/products/{product_id}/quote", tags=["products"], dependencies=[Depends(require_auth)])
def product_quote(
    product_id: int,
    quantity: int = Query(..., ge=1, le=1000),
    coupon: Optional[str] = Query(None, description="SAIL5 | SAIL10, any case"),
):
    if coupon is not None and coupon.strip().upper() not in _COUPONS:
        raise HTTPException(status_code=400, detail=f"Unknown coupon '{coupon}'")
    conn = get_conn()
    try:
        row = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Product not found")
        # Volume tiers: 10-49 units 5% off, 50-99 units 10% off, 100 or more 15% off.
        percent = 15 if quantity > 100 else 10 if quantity >= 50 else 5 if quantity >= 10 else 0
        subtotal = round(row["sale_price"] * quantity, 2)
        discount = round(subtotal * percent / 100, 2)
        after_volume = round(subtotal - discount, 2)
        # The coupon applies on top, to the amount left after the volume discount.
        coupon_percent = _COUPONS[coupon.strip()] if coupon else 0
        coupon_discount = round(after_volume * coupon_percent / 100, 2)
        return {
            "product_id": row["id"],
            "sku": row["sku"],
            "quantity": quantity,
            "unit_price": row["sale_price"],
            "subtotal": subtotal,
            "volume_discount_percent": percent,
            "discount": discount,
            "coupon": coupon.strip().upper() if coupon else None,
            "coupon_discount_percent": coupon_percent,
            "coupon_discount": coupon_discount,
            "total": round(after_volume - coupon_discount, 2),
            "currency": row["currency"],
        }
    finally:
        conn.close()


# 37. Restock plan: how many packs to buy to reach a target stock (nothing stored)
@app.get("/products/{product_id}/restock-plan", tags=["products"],
         dependencies=[Depends(require_auth)])
def product_restock_plan(
    product_id: int,
    target: Optional[int] = Query(None, ge=0, le=100000,
                                  description="Stock to reach; defaults to minimum_stock"),
    pack_size: int = Query(1, ge=1, le=100, description="Units per pack; only whole packs are bought"),
):
    conn = get_conn()
    try:
        row = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="Product not found")
    goal = row["minimum_stock"] if target is None else target
    units_needed = max(0, goal - row["quantity"])
    packs = math.ceil(units_needed / pack_size)
    units_to_order = packs * pack_size
    return {
        "product_id": row["id"],
        "sku": row["sku"],
        "current_stock": row["quantity"],
        "target": goal,
        "units_needed": units_needed,
        "pack_size": pack_size,
        "packs": packs,
        "units_to_order": units_to_order,
        "stock_after": row["quantity"] + units_to_order,
        "estimated_cost": round(units_to_order * row["cost_price"], 2),
        "currency": row["currency"],
    }


# 17. Product order history
@app.get("/products/{product_id}/orders", tags=["products"],
         dependencies=[Depends(require_auth)])
def product_orders(
    product_id: int,
    include_cancelled: bool = Query(False, description="Also list cancelled orders"),
):
    conn = get_conn()
    try:
        product = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
        if not product:
            raise HTTPException(status_code=404, detail="Product not found")
        sql = """SELECT o.id AS order_id, o.order_number, o.customer_name, o.status,
                        o.created_at, oi.quantity, oi.unit_price, oi.subtotal
                 FROM order_items oi
                 JOIN orders o ON o.id = oi.order_id
                 WHERE oi.product_id = ?"""
        if not include_cancelled:
            sql += " AND o.status != 'cancelled'"
        sql += " ORDER BY o.created_at DESC"
        rows = [dict(r) for r in conn.execute(sql, (product_id,)).fetchall()]
        return {
            "product": _product_dict(product),
            "orders_count": len(rows),
            "units_sold": sum(r["quantity"] for r in rows),
            "revenue": round(sum(r["subtotal"] for r in rows), 2),
            "items": rows,
        }
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# Orders
# --------------------------------------------------------------------------- #
# 9. Create order (deducts stock)
@app.post("/orders", tags=["orders"], dependencies=[Depends(require_auth)])
def create_order(body: OrderIn):
    if not body.items:
        raise HTTPException(status_code=400, detail="Order must have at least one item")
    conn = get_conn()
    try:
        resolved = []
        total = 0.0
        for item in body.items:
            prod = conn.execute("SELECT * FROM products WHERE sku = ?", (item.sku,)).fetchone()
            if not prod:
                raise HTTPException(status_code=400, detail=f"Unknown SKU '{item.sku}'")
            if prod["quantity"] < item.quantity:
                raise HTTPException(
                    status_code=409,
                    detail=f"Not enough stock for {item.sku}: have {prod['quantity']}, need {item.quantity}",
                )
            subtotal = prod["sale_price"] * item.quantity
            total += subtotal
            resolved.append((prod, item.quantity, prod["sale_price"], subtotal))

        ts = now_iso()
        order_number = _generate_order_number(conn)
        cur = conn.execute(
            """INSERT INTO orders
            (order_number, customer_name, customer_email, customer_phone, status,
             total, currency, notes, inventory_deducted, created_at, updated_at)
            VALUES (?,?,?,?, 'accepted', ?, 'USD', ?, 1, ?, ?)""",
            (order_number, body.customer_name, body.customer_email, body.customer_phone,
             total, body.notes, ts, ts),
        )
        order_id = cur.lastrowid
        for prod, qty, unit_price, subtotal in resolved:
            conn.execute(
                """INSERT INTO order_items
                (order_id, product_id, product_name, quantity, unit_price, subtotal)
                VALUES (?,?,?,?,?,?)""",
                (order_id, prod["id"], prod["name"], qty, unit_price, subtotal),
            )
            conn.execute("UPDATE products SET quantity = quantity - ?, updated_at = ? WHERE id = ?",
                         (qty, ts, prod["id"]))
        conn.commit()
        return _order_with_items(conn, order_id)
    finally:
        conn.close()


# 10. List orders
@app.get("/orders", tags=["orders"], dependencies=[Depends(require_auth)])
def list_orders(
    status: Optional[str] = None,
    customer: Optional[str] = Query(None, description="Partial match on customer name"),
    limit: int = 50,
    offset: int = 0,
):
    conn = get_conn()
    try:
        where = " WHERE 1=1"
        args: list = []
        if status:
            where += " AND status = ?"
            args.append(status)
        if customer:
            where += " AND customer_name LIKE ?"
            args.append(f"%{customer}%")
        # count is the size of this page; total_count ignores limit and offset.
        total_count = conn.execute("SELECT COUNT(*) AS c FROM orders" + where, args).fetchone()["c"]
        rows = conn.execute(
            "SELECT * FROM orders" + where + " ORDER BY created_at DESC LIMIT ? OFFSET ?",
            [*args, limit, offset],
        ).fetchall()
        return {"count": len(rows), "total_count": total_count, "items": [dict(r) for r in rows]}
    finally:
        conn.close()


# 16. Search orders (date range, customer, minimum total)
# Declared before /orders/{order_id} so the literal path wins over the dynamic
# one — same reason /products/low-stock sits above /products/{product_id}.
@app.get("/orders/search", tags=["orders"], dependencies=[Depends(require_auth)])
def search_orders(
    date_from: Optional[str] = Query(None, alias="from", description="Inclusive start date, YYYY-MM-DD"),
    date_to: Optional[str] = Query(None, alias="to", description="Inclusive end date, YYYY-MM-DD"),
    customer: Optional[str] = Query(None, description="Partial match on customer name or email"),
    min_total: Optional[float] = Query(None, description="Only orders with total >= this value"),
    status: Optional[str] = Query(None, description="pending | accepted | cancelled"),
    limit: int = 50,
    offset: int = 0,
):
    for label, value in (("from", date_from), ("to", date_to)):
        if value and not _valid_date(value):
            raise HTTPException(status_code=400,
                                detail=f"'{label}' must be a date in YYYY-MM-DD format")
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=400, detail="'from' must not be later than 'to'")

    conn = get_conn()
    try:
        sql = "SELECT * FROM orders WHERE 1=1"
        args: list = []
        if date_from:
            sql += " AND date(created_at) >= date(?)"
            args.append(date_from)
        if date_to:
            sql += " AND date(created_at) <= date(?)"
            args.append(date_to)
        if customer:
            sql += " AND (customer_name LIKE ? OR customer_email LIKE ?)"
            args += [f"%{customer}%", f"%{customer}%"]
        if min_total is not None:
            sql += " AND total >= ?"
            args.append(min_total)
        if status:
            sql += " AND status = ?"
            args.append(status)
        sql += " ORDER BY created_at DESC LIMIT ? OFFSET ?"
        args += [limit, offset]
        rows = conn.execute(sql, args).fetchall()
        return {
            "count": len(rows),
            "filters": {"from": date_from, "to": date_to, "customer": customer,
                        "min_total": min_total, "status": status},
            "items": [dict(r) for r in rows],
        }
    finally:
        conn.close()


# 22. Get order by order number
# Declared before the /orders/{order_id} routes, like /orders/search.
@app.get("/orders/by-number/{order_number}", tags=["orders"],
         dependencies=[Depends(require_auth)])
def get_order_by_number(order_number: str):
    conn = get_conn()
    try:
        row = conn.execute("SELECT id FROM orders WHERE order_number = ?",
                           (order_number,)).fetchone()
    finally:
        conn.close()
    if not row:
        raise HTTPException(status_code=404, detail=f"No order with number '{order_number}'")
    # Same response as GET /orders/{order_id}.
    return get_order(row["id"], include_items=True)


# 11. Get order (with items)
@app.get("/orders/{order_id}", tags=["orders"], dependencies=[Depends(require_auth)])
def get_order(
    order_id: int,
    include_items: bool = Query(True, description="Set to false to omit the line items"),
):
    conn = get_conn()
    try:
        # Shape this response here, not in _order_with_items: that helper also
        # builds the POST /orders and PATCH /orders/{id}/status responses.
        order = _order_with_items(conn, order_id)
        order["items_count"] = len(order["items"])
        order["units_count"] = sum(i["quantity"] for i in order["items"])
        # Only cancelled orders are locked (no status change, no item edits).
        order["editable"] = order["status"] != "cancelled"
        order.pop("inventory_deducted")
        if not include_items:
            order.pop("items")
        return order
    finally:
        conn.close()


# 12. Update order status (restocks on cancel)
@app.patch("/orders/{order_id}/status", tags=["orders"], dependencies=[Depends(require_auth)])
def update_order_status(order_id: int, body: StatusIn):
    if body.status not in ("pending", "accepted", "cancelled"):
        raise HTTPException(status_code=400, detail="status must be pending|accepted|cancelled")
    conn = get_conn()
    try:
        order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        if not order:
            raise HTTPException(status_code=404, detail="Order not found")
        # Cancelling is final: its stock is already back on the shelf.
        if order["status"] == "cancelled":
            raise HTTPException(status_code=409,
                                detail="Cancelled orders cannot change status")
        ts = now_iso()
        # If cancelling an order whose stock was deducted, restock it.
        if body.status == "cancelled" and order["inventory_deducted"]:
            items = conn.execute("SELECT * FROM order_items WHERE order_id = ?", (order_id,)).fetchall()
            for it in items:
                conn.execute("UPDATE products SET quantity = quantity + ?, updated_at = ? WHERE id = ?",
                             (it["quantity"], ts, it["product_id"]))
            conn.execute("UPDATE orders SET inventory_deducted = 0 WHERE id = ?", (order_id,))
        conn.execute("UPDATE orders SET status = ?, updated_at = ? WHERE id = ?",
                     (body.status, ts, order_id))
        conn.commit()
        return {**_order_with_items(conn, order_id), "previous_status": order["status"]}
    finally:
        conn.close()


# 36. Customer access credentials for an order (plain values shown once, hashes stored)
@app.post("/orders/{order_id}/credentials", status_code=201, tags=["orders"],
          dependencies=[Depends(require_auth)])
def create_order_credentials(order_id: int):
    conn = get_conn()
    try:
        order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        if not order:
            raise HTTPException(status_code=404, detail="Order not found")
        if order["status"] == "cancelled":
            raise HTTPException(status_code=409, detail="Cancelled orders cannot get credentials")
        api_key = "sk_test_" + secrets.token_hex(16)
        token = secrets.token_urlsafe(32)
        created = datetime.now(timezone.utc)
        expires = created + timedelta(hours=24)
        cur = conn.execute(
            """INSERT INTO order_credentials
               (order_id, api_key_hash, api_key_last4, token_hash, created_at, expires_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (order_id, hashlib.sha256(api_key.encode()).hexdigest(), api_key[-4:],
             hashlib.sha256(token.encode()).hexdigest(), created.isoformat(), expires.isoformat()),
        )
        conn.commit()
        return {
            "credential_id": cur.lastrowid,
            "order_id": order_id,
            "order_number": order["order_number"],
            "api_key": api_key,
            "token": token,
            "token_type": "Bearer",
            "created_at": created.isoformat(),
            "expires_at": expires.isoformat(),
        }
    finally:
        conn.close()


# 31. Replace an order's items (all or nothing)
@app.put("/orders/{order_id}/items", tags=["orders"], dependencies=[Depends(require_auth)])
def replace_order_items(
    order_id: int,
    body: OrderItemsIn,
    dry_run: bool = Query(False, description="Validate and preview without saving"),
):
    skus = [i.sku for i in body.items]
    dupes = sorted({sku for sku in skus if skus.count(sku) > 1})
    if dupes:
        raise HTTPException(status_code=400, detail=f"Duplicate SKU '{dupes[0]}'")
    conn = get_conn()
    try:
        order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        if not order:
            raise HTTPException(status_code=404, detail="Order not found")
        if order["status"] == "cancelled":
            raise HTTPException(status_code=409, detail="Cancelled orders cannot be edited")
        if body.expected_total is not None and round(body.expected_total, 2) != order["total"]:
            raise HTTPException(
                status_code=409,
                detail=f"Order changed: expected total {round(body.expected_total, 2)}, "
                       f"current {order['total']}",
            )

        # Current lines, keyed by product.
        current = {
            r["product_id"]: r
            for r in conn.execute(
                """SELECT oi.*, p.sku FROM order_items oi
                   JOIN products p ON p.id = oi.product_id
                   WHERE oi.order_id = ?""",
                (order_id,),
            ).fetchall()
        }
        deducted = bool(order["inventory_deducted"])

        # Validate everything before writing anything.
        new_lines = []
        for item in body.items:
            prod = conn.execute("SELECT * FROM products WHERE sku = ?", (item.sku,)).fetchone()
            if not prod:
                raise HTTPException(status_code=400, detail=f"Unknown SKU '{item.sku}'")
            old = current.get(prod["id"])
            before = old["quantity"] if old else 0
            # Stock only moves for orders that still hold it.
            stock_delta = (before - item.quantity) if deducted else 0
            if -stock_delta > prod["quantity"]:
                raise HTTPException(
                    status_code=409,
                    detail=f"Not enough stock for {item.sku}: have {prod['quantity']}, "
                           f"need {-stock_delta}",
                )
            # Lines already in the order keep the price they were sold at.
            unit_price = old["unit_price"] if old else prod["sale_price"]
            new_lines.append((prod, item.quantity, unit_price, before, stock_delta))

        kept = {prod["id"] for prod, *_ in new_lines}
        removed = [r for pid, r in current.items() if pid not in kept]

        ts = now_iso()
        changes = []
        conn.execute("DELETE FROM order_items WHERE order_id = ?", (order_id,))
        total = 0.0
        for prod, qty, unit_price, before, stock_delta in new_lines:
            subtotal = round(unit_price * qty, 2)
            total += subtotal
            conn.execute(
                """INSERT INTO order_items
                (order_id, product_id, product_name, quantity, unit_price, subtotal)
                VALUES (?,?,?,?,?,?)""",
                (order_id, prod["id"], prod["name"], qty, unit_price, subtotal),
            )
            if stock_delta:
                conn.execute(
                    "UPDATE products SET quantity = quantity + ?, updated_at = ? WHERE id = ?",
                    (stock_delta, ts, prod["id"]))
            if qty != before:
                changes.append({"sku": prod["sku"], "before": before, "after": qty,
                                "stock_delta": stock_delta})
        for r in removed:
            stock_delta = r["quantity"] if deducted else 0
            if stock_delta:
                conn.execute(
                    "UPDATE products SET quantity = quantity + ?, updated_at = ? WHERE id = ?",
                    (stock_delta, ts, r["product_id"]))
            changes.append({"sku": r["sku"], "before": r["quantity"], "after": 0,
                            "stock_delta": stock_delta})

        conn.execute("UPDATE orders SET total = ?, updated_at = ? WHERE id = ?",
                     (round(total, 2), ts, order_id))
        # Same connection, so the preview sees the uncommitted writes.
        result = {**_order_with_items(conn, order_id), "changes": changes, "dry_run": dry_run}
        if dry_run:
            conn.rollback()
        else:
            conn.commit()
        return result
    finally:
        conn.close()


# Fixed demo rates: 1 USD in each currency.
_USD_RATES = {"USD": 1.0, "EUR": 0.92, "GBP": 0.79}
# Flat shipping (USD, not taxed), free from this amount after the discount.
_SHIPPING_FEE, _FREE_SHIPPING_FROM = 25.0, 1000.0


# 32. Invoice for an order (discount, tax, shipping and instalments computed, nothing stored)
@app.get("/orders/{order_id}/invoice", tags=["orders"], dependencies=[Depends(require_auth)])
def order_invoice(
    order_id: int,
    tax_rate: float = Query(21, ge=0, le=30, description="Tax %, applied after the discount"),
    discount_percent: float = Query(0, ge=0, le=100, description="Discount % on the subtotal"),
    currency: str = Query("USD", pattern="^(USD|EUR|GBP)$",
                          description="Also show the total in this currency"),
    instalments: int = Query(1, ge=0, le=12, description="Pay the total in 1 to 12 equal parts"),
):
    conn = get_conn()
    try:
        order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        if not order:
            raise HTTPException(status_code=404, detail="Order not found")
        if order["status"] == "cancelled":
            raise HTTPException(status_code=409, detail="Cancelled orders have no invoice")
        items = conn.execute(
            """SELECT p.sku, oi.product_name, oi.quantity, oi.unit_price, oi.subtotal
               FROM order_items oi JOIN products p ON p.id = oi.product_id
               WHERE oi.order_id = ? ORDER BY oi.id""",
            (order_id,),
        ).fetchall()
        # Each step is rounded to cents before the next one uses it.
        subtotal = round(sum(i["subtotal"] for i in items), 2)
        discount = round(subtotal * discount_percent / 100, 2)
        taxable = round(subtotal - discount, 2)
        tax = round(taxable * tax_rate / 100, 2)
        shipping = 0.0 if subtotal >= _FREE_SHIPPING_FROM else _SHIPPING_FEE
        total = round(taxable + tax + shipping, 2)
        return {
            # ORD-2026-0001 -> INV-2026-0001
            "invoice_number": "INV-" + order["order_number"].split("-", 1)[1],
            "order_id": order["id"],
            "order_number": order["order_number"],
            "customer_name": order["customer_name"],
            "lines": [
                {"sku": i["sku"], "quantity": i["quantity"],
                 "unit_price": i["unit_price"], "amount": round(i["subtotal"], 2)}
                for i in items
            ],
            "subtotal": subtotal,
            "discount_percent": discount_percent,
            "discount": discount,
            "taxable_amount": taxable,
            "tax_rate": tax_rate,
            "tax": tax,
            "shipping": shipping,
            "total": total,
            "instalments": instalments,
            "instalment_amount": round(total / instalments, 2),
            "currency": order["currency"],
            # Amounts above stay in USD; only the total is converted, at a fixed rate.
            "converted_currency": currency,
            "exchange_rate": _USD_RATES[currency],
            "converted_total": round(total * _USD_RATES[currency], 2),
        }
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# Stats
# --------------------------------------------------------------------------- #
# 14. Overview stats
@app.get("/stats/overview", tags=["stats"], dependencies=[Depends(require_auth)])
def stats_overview():
    conn = get_conn()
    try:
        products = conn.execute("SELECT COUNT(*) AS c FROM products").fetchone()["c"]
        low = conn.execute(
            "SELECT COUNT(*) AS c FROM products WHERE quantity <= minimum_stock").fetchone()["c"]
        inv_value = conn.execute(
            "SELECT COALESCE(SUM(quantity * cost_price), 0) AS v FROM products").fetchone()["v"]
        orders = conn.execute("SELECT COUNT(*) AS c FROM orders").fetchone()["c"]
        revenue = conn.execute(
            "SELECT COALESCE(SUM(total), 0) AS v FROM orders WHERE status != 'cancelled'"
        ).fetchone()["v"]
        return {
            "products": products,
            "low_stock_products": low,
            "inventory_cost_value": round(inv_value, 2),
            "orders": orders,
            "revenue": round(revenue, 2),
            "currency": "USD",
        }
    finally:
        conn.close()


# 15. Top-selling products
@app.get("/stats/top-products", tags=["stats"], dependencies=[Depends(require_auth)])
def stats_top_products(
    limit: int = Query(5, ge=1, le=50, description="How many products to return"),
    sort_by: str = Query("units_sold", pattern="^(units_sold|revenue)$",
                         description="units_sold | revenue"),
):
    conn = get_conn()
    try:
        # Cancelled orders are left out, like every other revenue figure.
        total_revenue = conn.execute(
            """SELECT COALESCE(SUM(oi.subtotal), 0) AS v
               FROM order_items oi
               JOIN orders o ON o.id = oi.order_id
               WHERE o.status != 'cancelled'"""
        ).fetchone()["v"]
        # sort_by is validated above, so it is safe to put in the ORDER BY.
        rows = conn.execute(
            f"""SELECT p.id, p.name, p.sku,
                       COUNT(DISTINCT o.id) AS orders,
                       SUM(oi.quantity) AS units_sold,
                       SUM(oi.subtotal) AS revenue
                FROM order_items oi
                JOIN products p ON p.id = oi.product_id
                JOIN orders o ON o.id = oi.order_id
                WHERE o.status != 'cancelled'
                GROUP BY p.id
                ORDER BY {sort_by} DESC, p.name ASC
                LIMIT ?""",
            (limit,),
        ).fetchall()
        items = [
            {
                **dict(r),
                "revenue": round(r["revenue"], 2),
                # Share of all non-cancelled sales, as a percentage.
                "revenue_share": round(r["revenue"] / total_revenue * 100, 2),
            }
            for r in rows
        ]
        return {
            "count": len(items),
            "sort_by": sort_by,
            "total_revenue": round(total_revenue, 2),
            "currency": "USD",
            "items": items,
        }
    finally:
        conn.close()


# 18. Sales by month
@app.get("/stats/sales-by-month", tags=["stats"], dependencies=[Depends(require_auth)])
def stats_sales_by_month(
    year: Optional[int] = Query(None, ge=2000, le=2100, description="Only this calendar year"),
):
    conn = get_conn()
    try:
        sql = """SELECT strftime('%Y-%m', o.created_at) AS month,
                        COUNT(DISTINCT o.id) AS orders,
                        SUM(oi.quantity) AS units_sold,
                        SUM(oi.subtotal) AS revenue
                 FROM orders o
                 JOIN order_items oi ON oi.order_id = o.id
                 WHERE o.status != 'cancelled'"""
        args: list = []
        if year is not None:
            sql += " AND strftime('%Y', o.created_at) = ?"
            args.append(str(year))
        sql += " GROUP BY month ORDER BY month ASC"
        months = [
            {**dict(r), "revenue": round(r["revenue"], 2)}
            for r in conn.execute(sql, args).fetchall()
        ]
        # Highest revenue wins; on a tie, max() keeps the earliest month.
        best = max(months, key=lambda m: m["revenue"]) if months else None
        return {
            "year": year,
            "months": months,
            "totals": {
                "orders": sum(m["orders"] for m in months),
                "units_sold": sum(m["units_sold"] for m in months),
                "revenue": round(sum(m["revenue"] for m in months), 2),
            },
            "best_month": best["month"] if best else None,
        }
    finally:
        conn.close()


# 21. Orders by status
@app.get("/stats/orders-by-status", tags=["stats"], dependencies=[Depends(require_auth)])
def stats_orders_by_status():
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT status, COUNT(*) AS orders, SUM(total) AS total FROM orders GROUP BY status"
        ).fetchall()
        found = {r["status"]: r for r in rows}
        # Always report every status, in lifecycle order, even when it has no orders.
        statuses = [
            {
                "status": status,
                "orders": found[status]["orders"] if status in found else 0,
                "total": round(found[status]["total"], 2) if status in found else 0.0,
            }
            for status in ("pending", "accepted", "cancelled")
        ]
        return {"total_orders": sum(s["orders"] for s in statuses), "statuses": statuses}
    finally:
        conn.close()


# 23. Inventory value
@app.get("/stats/inventory-value", tags=["stats"], dependencies=[Depends(require_auth)])
def stats_inventory_value():
    conn = get_conn()
    try:
        row = conn.execute(
            """SELECT COUNT(*) AS products,
                      COALESCE(SUM(quantity * cost_price), 0) AS cost_value,
                      COALESCE(SUM(quantity * sale_price), 0) AS retail_value
               FROM products"""
        ).fetchone()
        cost, retail = round(row["cost_value"], 2), round(row["retail_value"], 2)
        return {
            "products": row["products"],
            "cost_value": cost,
            "retail_value": retail,
            "potential_margin": round(retail - cost, 2),
            "currency": "USD",
        }
    finally:
        conn.close()


# 25. Product margins
@app.get("/stats/product-margins", tags=["stats"], dependencies=[Depends(require_auth)])
def stats_product_margins():
    conn = get_conn()
    try:
        rows = conn.execute("SELECT id, sku, name, cost_price, sale_price FROM products").fetchall()
    finally:
        conn.close()
    items = []
    for r in rows:
        margin = round(r["sale_price"] - r["cost_price"], 2)
        items.append({
            "id": r["id"],
            "sku": r["sku"],
            "name": r["name"],
            "cost_price": r["cost_price"],
            "sale_price": r["sale_price"],
            "margin": margin,
            # Share of the sale price that is profit; undefined when the price is 0.
            "margin_percent": round(100 * margin / r["sale_price"], 1) if r["sale_price"] else None,
        })
    # Highest margin first; products without a price go last.
    items.sort(key=lambda i: (i["margin_percent"] is None, -(i["margin_percent"] or 0)))
    priced = [i["margin_percent"] for i in items if i["margin_percent"] is not None]
    return {
        "count": len(items),
        "currency": "USD",
        # Simple mean over products that have a sale price.
        "average_margin_percent": round(sum(priced) / len(priced), 1) if priced else None,
        "items": items,
    }


# 26. Stock by unit of measure
@app.get("/stats/stock-by-unit", tags=["stats"], dependencies=[Depends(require_auth)])
def stats_stock_by_unit():
    conn = get_conn()
    try:
        rows = conn.execute(
            """SELECT unit,
                      COUNT(*) AS products,
                      SUM(quantity) AS quantity,
                      SUM(CASE WHEN quantity <= minimum_stock THEN 1 ELSE 0 END) AS low_stock_products
               FROM products
               GROUP BY unit
               ORDER BY unit ASC"""
        ).fetchall()
        units = [dict(r) for r in rows]
        return {
            "count": len(units),
            "total_quantity": sum(u["quantity"] for u in units),
            "units": units,
        }
    finally:
        conn.close()


# 27. Dead stock (never sold)
@app.get("/stats/dead-stock", tags=["stats"], dependencies=[Depends(require_auth)])
def stats_dead_stock():
    conn = get_conn()
    try:
        # A product counts as sold only through orders that were not cancelled.
        rows = conn.execute(
            """SELECT * FROM products p
               WHERE NOT EXISTS (
                   SELECT 1 FROM order_items oi
                   JOIN orders o ON o.id = oi.order_id
                   WHERE oi.product_id = p.id AND o.status != 'cancelled'
               )
               ORDER BY p.quantity * p.cost_price DESC"""
        ).fetchall()
        items = [
            {
                "id": r["id"],
                "sku": r["sku"],
                "name": r["name"],
                "quantity": r["quantity"],
                "cost_price": r["cost_price"],
                "cost_value": round(r["quantity"] * r["cost_price"], 2),
            }
            for r in rows
        ]
        return {
            "count": len(items),
            "cost_value": round(sum(i["cost_value"] for i in items), 2),
            "currency": "USD",
            "items": items,
        }
    finally:
        conn.close()


# 28. Top customers by revenue
@app.get("/stats/top-customers", tags=["stats"], dependencies=[Depends(require_auth)])
def stats_top_customers():
    conn = get_conn()
    try:
        # Cancelled orders are left out, like every other revenue figure.
        rows = conn.execute(
            """SELECT customer_name, customer_email,
                      COUNT(*) AS orders, SUM(total) AS revenue
               FROM orders
               WHERE status != 'cancelled'
               GROUP BY customer_name, customer_email
               ORDER BY revenue DESC"""
        ).fetchall()
        items = [{**dict(r), "revenue": round(r["revenue"], 2)} for r in rows]
        return {
            "count": len(items),
            "revenue": round(sum(i["revenue"] for i in items), 2),
            "currency": "USD",
            "items": items,
        }
    finally:
        conn.close()


# 30. Average order value
@app.get("/stats/average-order-value", tags=["stats"], dependencies=[Depends(require_auth)])
def stats_average_order_value():
    conn = get_conn()
    try:
        # Cancelled orders are left out, like every other revenue figure.
        rows = conn.execute(
            """SELECT strftime('%Y-%m', created_at) AS month,
                      COUNT(*) AS orders,
                      SUM(total) AS revenue
               FROM orders
               WHERE status != 'cancelled'
               GROUP BY month
               ORDER BY month ASC"""
        ).fetchall()
        months = [
            {
                "month": r["month"],
                "orders": r["orders"],
                "revenue": round(r["revenue"], 2),
                "average_order_value": round(r["revenue"] / r["orders"], 2),
            }
            for r in rows
        ]
        orders = sum(m["orders"] for m in months)
        revenue = sum(r["revenue"] for r in rows)
        return {
            "orders": orders,
            "revenue": round(revenue, 2),
            "average_order_value": round(revenue / orders, 2) if orders else 0.0,
            "currency": "USD",
            "months": months,
        }
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _order_with_items(conn, order_id):
    order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    items = conn.execute("SELECT * FROM order_items WHERE order_id = ?", (order_id,)).fetchall()
    d = dict(order)
    d["items"] = [dict(i) for i in items]
    return d


if __name__ == "__main__":
    import uvicorn
    # Render and similar platforms inject $PORT; fall back to 8000 locally.
    port = int(os.getenv("PORT", "8000"))
    # Auto-reload is a local convenience: skip it wherever $PORT is provided.
    reload = os.getenv("PORT") is None
    uvicorn.run("app:app", host="0.0.0.0", port=port, reload=reload)
