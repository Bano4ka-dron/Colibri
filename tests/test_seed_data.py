from app.db import products_table
from scripts.seed_data import seed


def test_seed_data_creates_demo_products_with_photos_and_shifts(client, media_root):
    written_products, written_shifts = seed(if_empty=False)
    assert written_products == 3
    assert written_shifts == 3

    catalog = client.get("/api/v1/catalog")
    assert catalog.status_code == 200
    body = catalog.json()
    assert body["total"] == 3
    for item in body["items"]:
        assert item["status"] == "AVAILABLE"
        assert item["is_ai_draft"] is False
        # У каждого демо-товара две JPEG-заглушки, сохранённые через сервис.
        assert len(item["images"]) == 2
        for url in item["images"]:
            assert url.startswith(f"/media/products/{item['sku']}/")
            assert url.endswith(".jpg")
            folder = media_root / "products" / item["sku"]
            assert (folder / url.rsplit("/", 1)[-1]).is_file()
        static = client.get(item["images"][0])
        assert static.status_code == 200
        assert static.headers["content-type"].startswith("image/jpeg")

    admin = client.get("/api/v1/admin/products").json()
    assert admin["total"] == 3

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

    # Если затем таблица товаров опустеет, --if-empty допишет только демо-товары,
    # не дублируя уже существующие смены.
    table.delete_item(Key={"sku": "2612-ABC-0001"})
    written_products, written_shifts = seed(if_empty=True)
    assert written_products == 3
    assert written_shifts == 0
    assert table.scan()["Count"] == 3
