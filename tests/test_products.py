from datetime import datetime, timedelta, timezone

from tests.helpers import auth_headers, make_product, problem_keys, yymm


def create(client, sku, **overrides):
    response = client.post(
        "/api/v1/products",
        json=make_product(sku, **overrides),
        headers=auth_headers("u_elena"),
    )
    return response


def test_create_product_defaults_and_decimal_serialization(client):
    sku = f"{yymm()}-TST-0001"
    response = create(client, sku)
    assert response.status_code == 201, response.text
    body = response.json()

    assert body["sku"] == sku
    assert body["status"] == "AVAILABLE"
    assert body["is_ai_draft"] is False
    # Decimal должен отдаваться числом, а не строкой
    assert body["price_out"] == 2500
    assert isinstance(body["price_out"], int)
    assert body["price_in"] == 1000
    assert body["images"] == []
    assert body["created_at"].endswith("Z")
    assert body["updated_at"] == body["created_at"]
    assert response.headers["location"] == f"/api/v1/products/{sku}"

    admin = client.get("/api/v1/admin/products", headers=auth_headers("u_elena"))
    assert admin.status_code == 200
    assert admin.headers["content-type"].startswith("application/json")
    items = admin.json()["items"]
    assert len(items) == 1
    assert items[0]["price_in"] == 1000


def test_create_ai_draft_forces_draft_status(client):
    sku = f"{yymm()}-ART-0001"
    response = create(client, sku, is_ai_draft=True, status="AVAILABLE")
    assert response.status_code == 201
    body = response.json()
    assert body["is_ai_draft"] is True
    assert body["status"] == "DRAFT"

    # ИИ-черновик не попадает на публичную витрину
    catalog = client.get("/api/v1/catalog").json()
    assert all(item["sku"] != sku for item in catalog["items"])

    # Но виден в админском списке
    admin = client.get("/api/v1/admin/products").json()
    assert any(item["sku"] == sku and item["status"] == "DRAFT" for item in admin["items"])


def test_create_duplicate_returns_rfc7807_conflict(client):
    sku = f"{yymm()}-DUP-0001"
    assert create(client, sku).status_code == 201
    response = create(client, sku)
    assert response.status_code == 409
    assert response.headers["content-type"].startswith("application/problem+json")
    body = response.json()
    assert problem_keys(body)
    assert body["status"] == 409
    assert "already exists" in body["detail"].lower()
    assert body["instance"] == "/api/v1/products"


def test_sku_format_and_future_month_validation(client):
    invalid_skus = [
        "2612-pnk-0001",  # нижний регистр
        "2612-PNK-001",  # не 4 цифры
        "2612-PNK-0001-1",  # лишний суффикс
        "2613-PNK-0001",  # месяца 13 не бывает
        "2612-1NK-0001",  # бренд должен начинаться с буквы
    ]
    for sku in invalid_skus:
        response = create(client, sku)
        assert response.status_code == 422, f"{sku}: {response.text}"
        assert response.headers["content-type"].startswith("application/problem+json")
        body = response.json()
        assert problem_keys(body)
        assert body["status"] == 422
        assert body["errors"]

    future_month = (datetime.now(timezone.utc) + timedelta(days=40)).strftime("%y%m")
    response = create(client, f"{future_month}-FUT-0001")
    assert response.status_code == 422
    body = response.json()
    assert problem_keys(body)
    assert "current month" in body["errors"][0]["msg"].lower()


def test_replace_product_full_and_preserves_created_at(client):
    sku = f"{yymm()}-PUT-0001"
    created = create(client, sku).json()

    payload = make_product(
        sku,
        name="Новое название",
        brand="NewBrand",
        size="L",
        condition="USED",
        price_in=1500.5,
        price_out=3300.25,
        max_discount_pct=20,
        location="STORE_2",
        status="RESERVED",
        is_ai_draft=False,
        images=["https://example.com/photo.jpg"],
        old_price=None,
        description="Обновлённое описание",
    )
    response = client.put(f"/api/v1/products/{sku}", json=payload, headers=auth_headers("u_elena"))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["sku"] == sku
    assert body["name"] == "Новое название"
    assert body["brand"] == "NewBrand"
    assert body["price_in"] == 1500.5
    assert body["price_out"] == 3300.25
    assert body["location"] == "STORE_2"
    assert body["status"] == "RESERVED"
    # PUT игнорирует images из тела: список фото управляется только фото-эндпоинтами.
    assert body["images"] == []
    assert body["created_at"] == created["created_at"]
    assert "old_price" not in body or body["old_price"] is None

    # PUT с другим SKU в теле — ошибка валидации
    mismatch = make_product(f"{yymm()}-OTHER-0001")
    mismatch["sku"] = f"{yymm()}-ZZZ-9999"
    mismatch_resp = client.put(f"/api/v1/products/{sku}", json=mismatch)
    assert mismatch_resp.status_code == 422
    assert mismatch_resp.headers["content-type"].startswith("application/problem+json")

    # Несуществующий товар
    missing = client.put(
        f"{yymm()}-NON-0001",
        json=make_product(f"{yymm()}-NON-0001"),
        headers=auth_headers("u_elena"),
    )
    assert missing.status_code == 404
    assert problem_keys(missing.json())

    # Некорректный SKU в пути
    bad_path = client.put("/api/v1/products/bad-sku", json=make_product(sku))
    assert bad_path.status_code == 422
    assert bad_path.headers["content-type"].startswith("application/problem+json")


def test_confirm_draft_conditional_expression_and_conflicts(client):
    sku = f"{yymm()}-CNF-0001"
    created = create(client, sku, is_ai_draft=True).json()
    assert created["status"] == "DRAFT"

    confirmed = client.patch(f"/api/v1/products/{sku}/confirm", headers=auth_headers("u_anna"))
    assert confirmed.status_code == 200, confirmed.text
    body = confirmed.json()
    assert body["is_ai_draft"] is False
    assert body["status"] == "AVAILABLE"
    assert body["updated_at"] >= body["created_at"]

    # Товар появился на витрине
    catalog = client.get("/api/v1/catalog").json()
    assert any(item["sku"] == sku for item in catalog["items"])

    # Повторное подтверждение — 409 (ConditionExpression не выполнилась)
    again = client.patch(f"/api/v1/products/{sku}/confirm")
    assert again.status_code == 409
    assert again.headers["content-type"].startswith("application/problem+json")
    assert problem_keys(again.json())

    # Подтверждение обычного (не ИИ) товара — 409
    regular_sku = f"{yymm()}-REG-0001"
    assert create(client, regular_sku).status_code == 201
    regular = client.patch(f"/api/v1/products/{regular_sku}/confirm")
    assert regular.status_code == 409

    # Несуществующий SKU — 404
    missing = client.patch(f"{yymm()}-NON-0042/confirm")
    assert missing.status_code == 404
    assert problem_keys(missing.json())


def test_catalog_only_available_confirmed_and_hides_price_in(client):
    base_sku = f"{yymm()}"
    available_1 = f"{base_sku}-CAT-0001"
    available_2 = f"{base_sku}-CAT-0002"
    available_wh = f"{base_sku}-CAT-0003"
    reserved = f"{base_sku}-CAT-0004"
    draft = f"{base_sku}-CAT-0005"
    ai_draft = f"{base_sku}-CAT-0006"
    sold = f"{base_sku}-CAT-0007"

    assert create(client, available_1, brand="Pinko", size="S / 42", location="STORE_1", price_out=8900).status_code == 201
    assert create(client, available_2, brand="Maje", size="M / 46", location="STORE_2", price_out=11900).status_code == 201
    assert create(client, available_wh, brand="Pinko", size="UNI", location="WAREHOUSE", price_out=2400).status_code == 201
    assert create(client, reserved, brand="Pinko", status="RESERVED", price_out=5000).status_code == 201
    assert create(client, draft, brand="Pinko", status="DRAFT", price_out=5100).status_code == 201
    assert create(client, ai_draft, brand="Pinko", is_ai_draft=True, price_out=5200).status_code == 201
    assert create(client, sold, brand="Pinko", status="SOLD", price_out=5300).status_code == 201

    response = client.get("/api/v1/catalog")
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 3
    skus = {item["sku"] for item in body["items"]}
    assert skus == {available_1, available_2, available_wh}
    for item in body["items"]:
        assert item["status"] == "AVAILABLE"
        assert item["is_ai_draft"] is False
        assert "price_in" not in item

    # Фильтр по бренду (без учёта регистра)
    by_brand = client.get("/api/v1/catalog", params={"brand": "pinko"}).json()
    assert {i["sku"] for i in by_brand["items"]} == {available_1, available_wh}

    # Фильтр по размеру
    by_size = client.get("/api/v1/catalog", params={"size": "M / 46"}).json()
    assert [i["sku"] for i in by_size["items"]] == [available_2]

    # Фильтр по локации (использует GSI status_location_index)
    by_loc = client.get("/api/v1/catalog", params={"location": "WAREHOUSE"}).json()
    assert [i["sku"] for i in by_loc["items"]] == [available_wh]

    # Фильтр по диапазону цен
    by_range = client.get("/api/v1/catalog", params={"price_range": "2000-10000"}).json()
    assert {i["sku"] for i in by_range["items"]} == {available_1, available_wh}

    by_range_open = client.get("/api/v1/catalog", params={"price_range": "9000-"}).json()
    assert [i["sku"] for i in by_range_open["items"]] == [available_2]

    by_range_upper = client.get("/api/v1/catalog", params={"price_range": "-3000"}).json()
    assert [i["sku"] for i in by_range_upper["items"]] == [available_wh]

    # Комбинация фильтров
    combo = client.get(
        "/api/v1/catalog",
        params={"brand": "Pinko", "location": "STORE_1", "price_range": "5000-9000"},
    ).json()
    assert [i["sku"] for i in combo["items"]] == [available_1]

    # price_min / price_max
    by_minmax = client.get("/api/v1/catalog", params={"price_min": 5000, "price_max": 10000}).json()
    assert [i["sku"] for i in by_minmax["items"]] == [available_1]

    # Некорректный диапазон / локация
    bad_range = client.get("/api/v1/catalog", params={"price_range": "oops"})
    assert bad_range.status_code == 422
    assert bad_range.headers["content-type"].startswith("application/problem+json")
    assert problem_keys(bad_range.json())

    bad_order = client.get("/api/v1/catalog", params={"price_min": 9000, "price_max": 1000})
    assert bad_order.status_code == 422

    bad_loc = client.get("/api/v1/catalog", params={"location": "MARS"})
    assert bad_loc.status_code == 422
    assert bad_loc.headers["content-type"].startswith("application/problem+json")


def test_admin_products_returns_all_statuses_and_price_in(client):
    base = yymm()
    assert create(client, f"{base}-ADM-0001").status_code == 201
    assert create(client, f"{base}-ADM-0002", status="DRAFT").status_code == 201
    assert create(client, f"{base}-ADM-0003", is_ai_draft=True).status_code == 201
    assert create(client, f"{base}-ADM-0004", status="RESERVED").status_code == 201

    response = client.get("/api/v1/admin/products", headers=auth_headers("u_elena"))
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 4
    assert {item["status"] for item in body["items"]} == {"AVAILABLE", "DRAFT", "RESERVED"}
    assert all("price_in" in item for item in body["items"])

    drafts = client.get("/api/v1/admin/products", params={"status": "DRAFT"}).json()
    assert drafts["total"] == 2
    assert all(item["status"] == "DRAFT" for item in drafts["items"])


def test_delete_product_removes_from_catalog_and_handles_missing(client):
    sku = f"{yymm()}-DEL-0001"
    assert create(client, sku).status_code == 201
    assert any(item["sku"] == sku for item in client.get("/api/v1/catalog").json()["items"])

    deleted = client.delete(f"/api/v1/products/{sku}", headers=auth_headers("u_elena"))
    assert deleted.status_code == 200
    assert deleted.json() == {"sku": sku, "deleted": True}
    admin = client.get("/api/v1/admin/products").json()
    assert all(item["sku"] != sku for item in admin["items"])
    assert all(item["sku"] != sku for item in client.get("/api/v1/catalog").json()["items"])

    missing = client.delete(f"/api/v1/products/{sku}")
    assert missing.status_code == 404
    assert missing.headers["content-type"].startswith("application/problem+json")
    assert problem_keys(missing.json())

    bad_sku = client.delete("/api/v1/products/bad-sku")
    assert bad_sku.status_code == 422
    assert problem_keys(bad_sku.json())


def test_root_and_docs_available(client):
    docs = client.get("/docs")
    assert docs.status_code == 200
    assert "swagger" in docs.text.lower() or "openapi" in docs.text.lower()

    openapi = client.get("/openapi.json").json()
    assert "/api/v1/catalog" in openapi["paths"]
    assert "/api/v1/products" in openapi["paths"]
    assert "/api/v1/products/{sku}/confirm" in openapi["paths"]
    assert "/api/v1/products/{sku}/write-off" in openapi["paths"]
    assert "/api/v1/products/{sku}/photos" in openapi["paths"]
    assert "/api/v1/products/{sku}/photos/order" in openapi["paths"]
    assert "/api/v1/products/{sku}/photos/{filename}" in openapi["paths"]
    assert "/api/v1/shifts/open" in openapi["paths"]

    # X-Seller-ID задокументирован в OpenAPI (админка и мутирующие ручки фото)
    admin_params = openapi["paths"]["/api/v1/admin/products"]["get"].get("parameters", [])
    assert any(p.get("name") == "X-Seller-ID" for p in admin_params)
    upload_params = openapi["paths"]["/api/v1/products/{sku}/photos"]["post"].get("parameters", [])
    assert any(p.get("name") == "X-Seller-ID" for p in upload_params)

    root = client.get("/")
    assert root.status_code == 200
    assert "text/html" in root.headers["content-type"]
