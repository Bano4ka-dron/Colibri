from app.db import products_table
from scripts.seed_data import seed


def test_seed_data_removes_legacy_demo_products_and_creates_shifts(client, media_root):
    written_products, written_shifts = seed(if_empty=False)
    assert written_products == 0  # Демо-товары больше не создаются
    assert written_shifts == 3

    catalog = client.get("/api/v1/catalog")
    assert catalog.status_code == 200
    body = catalog.json()
    assert body["total"] == 0  # Витрина пуста — демо-товары не создаются автоматически

    admin = client.get("/api/v1/admin/products").json()
    assert admin["total"] == 0  # Таблица товаров должна быть пустой после чистки стариковых демо

    # Демо-товары больше не записываются в БД через seed
    assert any(item["sku"].startswith("26") for item in body["items"]) is False

    # Активная смена Магазина 1 — с напарником, 50/50
    active = client.get("/api/v1/shifts/active/STORE_1")
    assert active.status_code == 200
    shift = active.json()
    assert shift["status"] == "OPEN"
    assert shift["distribution_mode"] == "SPLIT_50_50"
    assert shift["primary_seller_id"] == "u_anna"
    assert shift["partner_seller_id"] == "u_marta"

    history = client.get("/api/v1/shifts/history").json()
    assert history["total"] == 3

    # --if-empty не перезаписывает существующие данные
    again = seed(if_empty=True)
    assert again == (0, 0)


def test_seed_if_empty_fills_empty_tables(dynamodb, media_root):
    assert seed(if_empty=True) == (3, 3)
    assert seed(if_empty=True) == (0, 0)


def test_seed_removes_legacy_demo_products_keeps_real_ones_and_fills_only_empty_tables(
    dynamodb, media_root
):
    table = products_table()
    table.put_item(Item={"sku": "2612-PNK-0001", "name": "Демо-товар старого сида"})
    table.put_item(Item={"sku": "2611-MJE-0002", "name": "ИИ-черновик старого сида"})
    table.put_item(Item={"sku": "2612-ABC-0001", "name": "Реальный товар"})

    # Таблица товаров не пуста (после чистки останется реальный товар) — демо-товары не пишем,
    # а пустая таблица смен заполняется.
    written_products, written_shifts = seed(if_empty=True)
    assert written_products == 0
    assert written_shifts == 3
    skus = {item["sku"] for item in table.scan()["Items"]}
    assert skus == {"2612-ABC-0001"}

    # Если затем таблица товаров опустеет, --if-empty не пишет демо-товары (они больше не создаются),
    # но если была пустая таблица смен - они создаются.
    table.delete_item(Key={"sku": "2612-ABC-0001"})
    written_products, written_shifts = seed(if_empty=True)
    assert written_products == 0  # Демо-товары больше не создаются через seed
    assert written_shifts == 0   # Смены уже были заполнены в предыдущем шаге
