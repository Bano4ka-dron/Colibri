from datetime import datetime, timezone

from app.db import approvals_table, products_table, sales_table, shifts_table, users_table
from tests.helpers import yymm


def headers(token: str | None = None):
    return {"Authorization": f"Bearer {token}"} if token else {}


def create_user(client, full_name, role, branch_id="STORE_1", token=None):
    return client.post(
        "/api/v1/users",
        json={"full_name": full_name, "role": role, "branch_id": branch_id},
        headers=headers(token),
    )


def login(client, pin):
    return client.post("/api/v1/auth/login", json={"pin": pin})


def product(client, sku, price=1000, price_in=500, max_discount_pct=10, categories=None):
    return client.post(
        "/api/v1/products",
        json={
            "sku": sku,
            "name": "Товар",
            "brand": "BRD",
            "size": "M",
            "condition": "NEW",
            "price_in": price_in,
            "price_out": price,
            "max_discount_pct": max_discount_pct,
            "location": "STORE_1",
            "categories": categories or ["Женское"],
        },
        headers={"X-Seller-ID": "u_elena"},
    )


def open_shift(client, opener, partner=None, token=None, store="STORE_1"):
    body = {"store_id": store, "primary_seller_id": opener}
    if partner:
        body["partner_seller_id"] = partner
    return client.post("/api/v1/shifts/open", json=body, headers=headers(token))


def test_hr_login_fire_and_history_denormalization(client):
    admin = create_user(client, "Директор", "ADMIN").json()
    assert len(admin["pin"]) == 4
    item = users_table().get_item(Key={"user_id": admin["user_id"]})["Item"]
    assert item["pin_hash"].startswith("$2")
    assert "pin" not in item

    admin_login = login(client, admin["pin"])
    assert admin_login.status_code == 200, admin_login.text
    admin_token = admin_login.json()["access_token"]

    seller = create_user(client, "Иван Продавец", "SELLER", token=admin_token).json()
    seller_login = login(client, seller["pin"])
    assert seller_login.status_code == 200
    seller_token = seller_login.json()["access_token"]

    sku = f"{yymm()}-HRT-0001"
    created = product(client, sku, price=1000)
    assert created.status_code == 201, created.text

    shift = open_shift(client, seller["user_id"], token=seller_token)
    assert shift.status_code == 201, shift.text
    shift_id = shift.json()["shift_id"]

    sale = client.post(
        "/api/v1/sales",
        json={"sku": sku, "shift_id": shift_id, "payment_type": "CASH"},
        headers=headers(seller_token),
    )
    assert sale.status_code == 201, sale.text
    sale_body = sale.json()
    assert sale_body["seller_1_id"] == seller["user_id"]
    assert sale_body["seller_1_name"] == "Иван Продавец"
    assert sale_body["split_ratio"] == "100/0"

    fired = client.post(f"/api/v1/users/{seller['user_id']}/fire", headers=headers(admin_token))
    assert fired.status_code == 200, fired.text
    assert fired.json()["status"] == "FIRED"
    assert fired.json()["fired_at"]

    denied = login(client, seller["pin"])
    assert denied.status_code == 403

    report = client.get("/api/v1/reports/sales")
    assert report.status_code == 200
    assert any(s["seller_1_name"] == "Иван Продавец" for s in report.json()["items"])
    emp = client.get("/api/v1/reports/employees").json()
    assert emp["employees"][0]["seller_name"] == "Иван Продавец"


def test_login_lockout_after_three_failed_attempts(client):
    admin = create_user(client, "Директор", "ADMIN").json()
    for _ in range(3):
        resp = login(client, "9999" if admin["pin"] != "9999" else "8888")
        assert resp.status_code == 401
    blocked = login(client, admin["pin"])
    assert blocked.status_code == 429
    assert blocked.headers.get("retry-after")
    from app.db import login_attempts_table

    items = login_attempts_table().scan()["Items"]
    assert items and items[0]["ttl"] > int(datetime.now(timezone.utc).timestamp())


def test_partner_shift_split_50_50(client):
    admin = create_user(client, "Директор", "ADMIN").json()
    admin_token = login(client, admin["pin"]).json()["access_token"]
    s1 = create_user(client, "Продавец Один", "SELLER", token=admin_token).json()
    s2 = create_user(client, "Продавец Два", "SELLER", token=admin_token).json()
    t1 = login(client, s1["pin"]).json()["access_token"]
    t2 = login(client, s2["pin"]).json()["access_token"]
    sku = f"{yymm()}-SPL-0001"
    assert product(client, sku, price=1000).status_code == 201
    shift = open_shift(client, s1["user_id"], s2["user_id"], token=t1)
    assert shift.status_code == 201, shift.text
    assert shift.json()["distribution_mode"] == "SPLIT_50_50"
    shift_id = shift.json()["shift_id"]
    sale = client.post(
        "/api/v1/sales",
        json={"sku": sku, "shift_id": shift_id, "payment_type": "CASH"},
        headers=headers(t2),
    )
    assert sale.status_code == 201, sale.text
    assert sale.json()["split_ratio"] == "50/50"
    assert sale.json()["seller_2_name"] == "Продавец Два"
    report = client.get("/api/v1/reports/sales").json()
    by = {b["seller_id"]: b for b in report["by_seller"]}
    assert float(by[s1["user_id"]]["sales_sum"]) == 500.0
    assert float(by[s2["user_id"]]["sales_sum"]) == 500.0
    shift_report = client.post(f"/api/v1/shifts/{shift_id}/report")
    assert shift_report.status_code == 200
    assert shift_report.json()["shift"]["status"] == "CLOSED"


def test_auto_close_after_3h_inactivity_and_notification(client):
    admin = create_user(client, "Директор", "ADMIN").json()
    admin_token = login(client, admin["pin"]).json()["access_token"]
    seller = create_user(client, "Сонный Продавец", "SELLER", token=admin_token).json()
    token = login(client, seller["pin"]).json()["access_token"]
    shifted = open_shift(client, seller["user_id"], token=token).json()
    shift_id = shifted["shift_id"]
    shifts_table().update_item(
        Key={"shift_id": shift_id},
        UpdateExpression="SET last_activity = :old",
        ExpressionAttributeValues={":old": 1},
    )
    run = client.post("/api/v1/shifts/auto-close/run")
    assert run.status_code == 200, run.text
    assert run.json()["closed_count"] >= 1
    stored = shifts_table().get_item(Key={"shift_id": shift_id})["Item"]
    assert stored["status"] == "CLOSED"
    assert stored["auto_closed"] is True
    from decimal import Decimal
    assert isinstance(stored["closed_at"], (int, Decimal))
    notes = client.get("/api/v1/notifications").json()
    assert notes["total"] >= 1
    assert any(n["type"] == "SHIFT_AUTO_CLOSED" for n in notes["items"])


def test_discount_approval_flow_and_mixed_payment(client):
    admin = create_user(client, "Директор", "ADMIN").json()
    admin_token = login(client, admin["pin"]).json()["access_token"]
    seller = create_user(client, "Продавец", "SELLER", token=admin_token).json()
    token = login(client, seller["pin"]).json()["access_token"]
    sku = f"{yymm()}-DSC-0001"
    assert product(client, sku, price=1000).status_code == 201
    shift_id = open_shift(client, seller["user_id"], token=token).json()["shift_id"]

    blocked = client.post(
        "/api/v1/sales",
        json={"sku": sku, "shift_id": shift_id, "discount_pct": 15, "payment_type": "CASH"},
        headers=headers(token),
    )
    assert blocked.status_code == 202, blocked.text
    body = blocked.json()
    assert body["status"] == "PENDING_APPROVAL"
    approval_id = body["approval_id"]
    assert sales_table().scan()["Items"] == []

    # Продавец не может сам подтвердить
    self_approve = client.post(
        f"/api/v1/discount-approvals/{approval_id}/approve", headers=headers(token)
    )
    assert self_approve.status_code == 403

    approved = client.post(
        f"/api/v1/discount-approvals/{approval_id}/approve",
        json={"approved_discount": 12},
        headers=headers(admin_token),
    )
    assert approved.status_code == 200, approved.text
    sale = approved.json()
    assert sale["approved_discount"] == 12 or sale["discount_pct"] == 12
    assert float(sale["total_amount"]) == 880.0
    assert sale["discount_approved_by"] == admin["user_id"]
    stored_approval = approvals_table().get_item(Key={"approval_id": approval_id})["Item"]
    assert stored_approval["status"] == "APPROVED"
    assert float(stored_approval["approved_discount"]) == 12.0

    # Смешанная оплата
    sku2 = f"{yymm()}-MIX-0001"
    assert product(client, sku2, price=1000).status_code == 201
    mixed = client.post(
        "/api/v1/sales",
        json={
            "sku": sku2,
            "shift_id": shift_id,
            "payment_type": "MIXED",
            "payments": [{"type": "cash", "amount": 700}, {"type": "card", "amount": 300}],
        },
        headers=headers(token),
    )
    assert mixed.status_code == 201, mixed.text
    mb = mixed.json()
    assert float(mb["total_amount"]) == 1000.0
    assert [(p["type"], float(p["amount"])) for p in mb["payments"]] == [("cash", 700.0), ("card", 300.0)]


def test_barter_and_return_defect_reprice_rbac(client):
    admin = create_user(client, "Директор", "ADMIN").json()
    admin_token = login(client, admin["pin"]).json()["access_token"]
    seller = create_user(client, "Продавец", "SELLER", token=admin_token).json()
    token = login(client, seller["pin"]).json()["access_token"]
    sku = f"{yymm()}-BAR-0001"
    assert product(client, sku, price=5000).status_code == 201
    shift_id = open_shift(client, seller["user_id"], token=token).json()["shift_id"]

    barter = client.post(
        "/api/v1/sales",
        json={"sku": sku, "shift_id": shift_id, "payment_type": "BARTER", "comment": "Обмен"},
        headers=headers(token),
    )
    assert barter.status_code == 201, barter.text
    b = barter.json()
    assert float(b["total_amount"]) == 5000.0
    assert float(b["actual_received_amount"]) == 0.0
    assert b["payment_type"] == "BARTER"

    # Возврат с дефектом
    ret = client.post(
        f"/api/v1/sales/{b['sale_id']}/return",
        json={"reason": "Брак", "defect": True, "refund_method": "cash"},
        headers=headers(token),
    )
    assert ret.status_code == 201, ret.text
    rb = ret.json()
    assert rb["is_return"] is True
    assert float(rb["total_amount"]) == -5000.0
    assert rb["refund_method"] == "cash"
    prod = products_table().get_item(Key={"sku": sku})["Item"]
    assert prod["was_returned"] is True
    assert prod["status"] == "REQUIRES_REPRICING"
    assert prod["return_comment"] == "Брак"
    assert prod["requires_review"] is True
    # Скрыт с витрины
    catalog = client.get("/api/v1/catalog").json()
    assert all(i["sku"] != sku for i in catalog["items"])

    # Переоценка руководителем
    repriced = client.post(
        f"/api/v1/products/{sku}/reprice",
        json={"new_price_out": 3000},
        headers=headers(admin_token),
    )
    assert repriced.status_code == 200, repriced.text
    assert repriced.json()["status"] == "AVAILABLE"

    # Повторный возврат запрещён
    again = client.post(
        f"/api/v1/sales/{b['sale_id']}/return",
        json={"reason": "Ещё раз"},
        headers=headers(token),
    )
    assert again.status_code == 409

    # RBAC: продавец не может списать товар
    sku2 = f"{yymm()}-RBC-0001"
    assert product(client, sku2, price=1000).status_code == 201
    denied = client.post(
        f"/api/v1/products/{sku2}/write-off",
        json={"reason": "Брак"},
        headers=headers(token),
    )
    assert denied.status_code == 403
    allowed = client.post(
        f"/api/v1/products/{sku2}/write-off",
        json={"reason": "Брак"},
        headers=headers(admin_token),
    )
    assert allowed.status_code == 200, allowed.text
