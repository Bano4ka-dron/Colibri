import io
import re

from PIL import Image

import app.routers.photos as photos_router
from app.db import products_table
from app.errors import ProblemException
from scripts.cleanup_photos import cleanup_orphans
from tests.helpers import (
    auth_headers,
    image_bytes,
    jpeg_with_exif,
    make_product,
    problem_keys,
    yymm,
)

FILENAME_RE = re.compile(r"^\d{2,}-[0-9a-f]{8}\.(jpg|png|webp)$")


def create(client, sku, **overrides):
    response = client.post(
        "/api/v1/products",
        json=make_product(sku, **overrides),
        headers=auth_headers("u_elena"),
    )
    assert response.status_code == 201, response.text
    return response


def upload(client, sku, *files, headers=None):
    multipart = [("files", (name, data, ctype)) for name, data, ctype in files]
    return client.post(
        f"/api/v1/products/{sku}/photos",
        files=multipart,
        headers=headers or auth_headers("u_anna"),
    )


def jpeg_files(count, size=(20, 20)):
    return [
        (f"photo-{i}.jpg", image_bytes("JPEG", (10 + i, 80, 120), size), "image/jpeg")
        for i in range(count)
    ]


def assert_problem(response, status):
    assert response.status_code == status, response.text
    assert response.headers["content-type"].startswith("application/problem+json")
    body = response.json()
    assert problem_keys(body)
    assert body["status"] == status
    return body


def test_upload_creates_sku_folder_repeat_appends_and_static_serves(client, media_root):
    sku = f"{yymm()}-PHO-0001"
    create(client, sku)

    jpg = image_bytes("JPEG", (200, 40, 60), (64, 48))
    png = image_bytes("PNG", (40, 160, 90), (40, 40))
    first = upload(
        client,
        sku,
        ("front.jpg", jpg, "image/jpeg"),
        ("detail.png", png, "image/png"),
    )
    assert first.status_code == 201, first.text
    body = first.json()
    assert body["sku"] == sku
    assert body["total"] == 2
    items = body["items"]
    assert [item["is_main"] for item in items] == [True, False]
    assert all(FILENAME_RE.match(item["filename"]) for item in items)
    assert items[0]["filename"].endswith(".jpg")
    assert items[1]["filename"].endswith(".png")
    assert items[0]["filename"].startswith("01-")
    assert items[1]["filename"].startswith("02-")
    for item in items:
        assert item["url"] == f"/media/products/{sku}/{item['filename']}"
        assert item["size"] > 0

    folder = media_root / "products" / sku
    assert folder.is_dir()
    assert sorted(p.name for p in folder.iterdir()) == sorted(i["filename"] for i in items)
    old_bytes = {i["filename"]: (folder / i["filename"]).read_bytes() for i in items}

    # Статика /media/... отдаёт 200 и то же содержимое файла.
    static = client.get(items[0]["url"])
    assert static.status_code == 200
    assert static.headers["content-type"].startswith("image/jpeg")
    assert static.content == old_bytes[items[0]["filename"]]
    static_png = client.get(items[1]["url"])
    assert static_png.status_code == 200
    assert static_png.content == old_bytes[items[1]["filename"]]

    # Повторная загрузка докладывает файлы в ту же папку, старые не трогает.
    webp = image_bytes("WEBP", (30, 60, 200), (48, 48))
    second = upload(client, sku, ("extra.webp", webp, "image/webp"))
    assert second.status_code == 201, second.text
    body2 = second.json()
    assert body2["total"] == 3
    names = [i["filename"] for i in body2["items"]]
    assert names[:2] == [i["filename"] for i in items]
    assert names[2].startswith("03-") and names[2].endswith(".webp")
    assert body2["items"][0]["is_main"] is True
    assert body2["items"][2]["is_main"] is False
    for name, data in old_bytes.items():
        assert (folder / name).read_bytes() == data
    assert len(list(folder.iterdir())) == 3
    assert (folder / names[2]).read_bytes() != b""

    listed = client.get(f"/api/v1/products/{sku}/photos", headers=auth_headers("u_elena"))
    assert listed.status_code == 200
    assert listed.json() == body2

    static3 = client.get(body2["items"][2]["url"])
    assert static3.status_code == 200
    assert static3.content == (folder / names[2]).read_bytes()


def test_photo_upload_limits_and_validation(client, media_root):
    sku = f"{yymm()}-VAL-0001"
    create(client, sku)
    folder = media_root / "products" / sku

    # .exe/.txt под видом jpg и битый png -> 415
    for name, data, ctype in [
        ("virus.jpg", b"MZ\x90\x00\x03\x00\x00\x00 this is an exe", "image/jpeg"),
        ("notes.txt", b"just plain text, not an image", "image/jpeg"),
        ("fake.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 64, "image/png"),
    ]:
        assert_problem(upload(client, sku, (name, data, ctype)), 415)
    # Валидный GIF, но недопустимый формат -> 415
    gif = io.BytesIO()
    Image.new("RGB", (10, 10), (1, 2, 3)).save(gif, format="GIF")
    assert_problem(upload(client, sku, ("anim.gif", gif.getvalue(), "image/gif")), 415)

    # Файл больше 10 МБ -> 413
    huge = b"\xff\xd8\xff" + b"0" * (10 * 1024 * 1024)
    body = assert_problem(upload(client, sku, ("huge.jpg", huge, "image/jpeg")), 413)
    assert "10" in body["detail"]

    # После отклонённых файлов на диске ничего не осталось.
    assert not folder.exists() or list(folder.iterdir()) == []

    # Расширение и Content-Type клиента не доверяются: реальный JPEG с именем .txt принимается.
    jpeg = image_bytes("JPEG", (90, 20, 20), (24, 24))
    accepted = upload(client, sku, ("scan.txt", jpeg, "text/plain"))
    assert accepted.status_code == 201, accepted.text
    item = accepted.json()["items"][0]
    assert FILENAME_RE.match(item["filename"]) and item["filename"].endswith(".jpg")

    # Битый SKU, в том числе path traversal -> 422; несуществующий товар -> 404.
    good = jpeg_files(1)
    for bad_path in (
        "/api/v1/products/..%2Fetc/photos",
        "/api/v1/products/..%5Cetc/photos",
        "/api/v1/products/bad-sku/photos",
        f"/api/v1/products/{yymm()}-PHO-0001/photos",  # валидный формат, но товара нет
    ):
        multipart = [("files", (name, data, ctype)) for name, data, ctype in good]
        response = client.post(bad_path, files=multipart, headers=auth_headers())
        expected = 404 if bad_path.endswith("-PHO-0001/photos") else 422
        assert_problem(response, expected)

    # Без поля files -> 422
    missing_files = client.post(f"/api/v1/products/{sku}/photos", headers=auth_headers())
    assert_problem(missing_files, 422)


def test_eleventh_photo_returns_409(client, media_root):
    sku = f"{yymm()}-LIM-0001"
    create(client, sku)
    folder = media_root / "products" / sku

    first = upload(client, sku, *jpeg_files(5))
    assert first.status_code == 201, first.text
    assert first.json()["total"] == 5
    second = upload(client, sku, *jpeg_files(5))
    assert second.status_code == 201, second.text
    assert second.json()["total"] == 10

    over = upload(client, sku, *jpeg_files(1))
    assert_problem(over, 409)
    assert len(list(folder.iterdir())) == 10
    assert len(client.get(f"/api/v1/products/{sku}/photos").json()["items"]) == 10

    # 11 файлов в одном запросе тоже отклоняются целиком (409), файлы не создаются.
    other_sku = f"{yymm()}-LIM-0002"
    create(client, other_sku)
    too_many = upload(client, other_sku, *jpeg_files(11))
    assert_problem(too_many, 409)
    other_folder = media_root / "products" / other_sku
    assert not other_folder.exists() or list(other_folder.iterdir()) == []


def test_exif_is_stripped_and_orientation_applied(client, media_root):
    sku = f"{yymm()}-EXF-0001"
    create(client, sku)
    raw = jpeg_with_exif((80, 40))
    response = upload(client, sku, ("IMG_0001.jpg", raw, "image/jpeg"))
    assert response.status_code == 201, response.text
    item = response.json()["items"][0]

    path = media_root / "products" / sku / item["filename"]
    data = path.read_bytes()
    with Image.open(path) as saved:
        # EXIF-ориентация 6 (поворот на 90°) применена: 80x40 -> 40x80.
        assert saved.size == (40, 80)
        exif = saved.getexif()
        assert len(exif) == 0
        assert 0x8825 not in exif
    assert b"ColibriCam" not in data
    assert b"Model X" not in data


def test_delete_single_photo_syncs_images_and_is_idempotent(client, media_root):
    sku = f"{yymm()}-DEL-0001"
    create(client, sku)
    response = upload(client, sku, *jpeg_files(3))
    assert response.status_code == 201, response.text
    names = [item["filename"] for item in response.json()["items"]]
    first, second, third = names
    folder = media_root / "products" / sku
    assert sorted(p.name for p in folder.iterdir()) == sorted(names)

    deleted = client.delete(f"/api/v1/products/{sku}/photos/{second}", headers=auth_headers())
    assert deleted.status_code == 200, deleted.text
    body = deleted.json()
    assert [item["filename"] for item in body["items"]] == [first, third]
    assert [item["is_main"] for item in body["items"]] == [True, False]
    assert not (folder / second).exists()
    assert sorted(p.name for p in folder.iterdir()) == sorted([first, third])
    stored = products_table().get_item(Key={"sku": sku})["Item"]["images"]
    assert stored == [f"/media/products/{sku}/{first}", f"/media/products/{sku}/{third}"]

    # Повторное удаление того же фото -> 404 (элемента в images уже нет).
    again = client.delete(f"/api/v1/products/{sku}/photos/{second}", headers=auth_headers())
    assert_problem(again, 404)

    # Файл пропал с диска, но ссылка в БД есть -> 200 (идемпотентность, warning в лог).
    (folder / third).unlink()
    missing_on_disk = client.delete(f"/api/v1/products/{sku}/photos/{third}", headers=auth_headers())
    assert missing_on_disk.status_code == 200, missing_on_disk.text
    assert [item["filename"] for item in missing_on_disk.json()["items"]] == [first]
    assert products_table().get_item(Key={"sku": sku})["Item"]["images"] == [
        f"/media/products/{sku}/{first}"
    ]

    # Неизвестное имя в серверном формате -> 404; недопустимое имя -> 422.
    unknown = client.delete(f"/api/v1/products/{sku}/photos/99-deadbeef.jpg", headers=auth_headers())
    assert_problem(unknown, 404)
    bad_name = client.delete(f"/api/v1/products/{sku}/photos/evil.txt", headers=auth_headers())
    assert_problem(bad_name, 422)


def test_reorder_photos_patch_validation_and_persistence(client):
    sku = f"{yymm()}-ORD-0001"
    create(client, sku)
    response = upload(client, sku, *jpeg_files(3))
    assert response.status_code == 201
    names = [item["filename"] for item in response.json()["items"]]
    a, b, c = names

    reordered = client.patch(
        f"/api/v1/products/{sku}/photos/order",
        json={"filenames": [c, a, b]},
        headers=auth_headers("u_elena"),
    )
    assert reordered.status_code == 200, reordered.text
    body = reordered.json()
    assert [item["filename"] for item in body["items"]] == [c, a, b]
    assert [item["is_main"] for item in body["items"]] == [True, False, False]
    assert [item["url"] for item in body["items"]] == [
        f"/media/products/{sku}/{c}",
        f"/media/products/{sku}/{a}",
        f"/media/products/{sku}/{b}",
    ]
    stored = products_table().get_item(Key={"sku": sku})["Item"]["images"]
    assert stored == [f"/media/products/{sku}/{c}", f"/media/products/{sku}/{a}", f"/media/products/{sku}/{b}"]
    listed = client.get(f"/api/v1/products/{sku}/photos").json()
    assert [item["filename"] for item in listed["items"]] == [c, a, b]

    # Состав не совпадает с БД -> 422
    for bad_payload in (
        {"filenames": [a, b]},  # не хватает одного
        {"filenames": [a, b, c, "04-deadbeef.jpg"]},  # лишний
        {"filenames": [a, b, b]},  # дубль
        {"filenames": [a, b, "04-deadbeef.jpg"]},  # чужое имя
        {"filenames": []},  # пустой список
    ):
        bad = client.patch(
            f"/api/v1/products/{sku}/photos/order",
            json=bad_payload,
            headers=auth_headers(),
        )
        assert_problem(bad, 422)

    # Порядок не изменился после ошибочных запросов.
    assert products_table().get_item(Key={"sku": sku})["Item"]["images"][0] == f"/media/products/{sku}/{c}"

    missing_product = client.patch(
        f"/api/v1/products/{yymm()}-ORD-0099/photos/order",
        json={"filenames": [a, b, c]},
        headers=auth_headers(),
    )
    assert_problem(missing_product, 404)


def test_put_does_not_overwrite_images_and_create_ignores_images(client):
    sku = f"{yymm()}-PUT-0100"
    created = create(client, sku, images=["https://example.com/not-a-photo.jpg"])
    assert created.json()["images"] == []

    response = upload(client, sku, *jpeg_files(2))
    assert response.status_code == 201
    urls = [item["url"] for item in response.json()["items"]]

    payload = make_product(
        sku,
        name="Обновлённое название",
        price_out=3333,
        images=["https://example.com/replacement.jpg"],
    )
    replaced = client.put(f"/api/v1/products/{sku}", json=payload, headers=auth_headers("u_elena"))
    assert replaced.status_code == 200, replaced.text
    body = replaced.json()
    assert body["name"] == "Обновлённое название"
    assert body["price_out"] == 3333
    assert body["images"] == urls
    assert products_table().get_item(Key={"sku": sku})["Item"]["images"] == urls
    assert [item["url"] for item in client.get(f"/api/v1/products/{sku}/photos").json()["items"]] == urls


def test_delete_product_removes_record_and_photos_but_keeps_empty_folder(client, media_root):
    sku = f"{yymm()}-DPH-0001"
    create(client, sku)
    response = upload(client, sku, *jpeg_files(2))
    assert response.status_code == 201
    folder = media_root / "products" / sku
    assert len(list(folder.iterdir())) == 2

    deleted = client.delete(f"/api/v1/products/{sku}", headers=auth_headers("u_elena"))
    assert deleted.status_code == 200, deleted.text
    assert deleted.json() == {"sku": sku, "deleted": True}

    assert "Item" not in products_table().get_item(Key={"sku": sku})
    assert all(item["sku"] != sku for item in client.get("/api/v1/admin/products").json()["items"])
    assert all(item["sku"] != sku for item in client.get("/api/v1/catalog").json()["items"])
    assert folder.is_dir()
    assert list(folder.iterdir()) == []

    assert_problem(client.delete(f"/api/v1/products/{sku}", headers=auth_headers()), 404)
    assert_problem(client.get(f"/api/v1/products/{sku}/photos"), 404)


def test_write_off_sets_status_clears_photos_and_is_idempotent(client, media_root):
    sku = f"{yymm()}-WRO-0001"
    create(client, sku)
    response = upload(client, sku, *jpeg_files(2))
    assert response.status_code == 201
    urls = [item["url"] for item in response.json()["items"]]
    folder = media_root / "products" / sku
    assert len(list(folder.iterdir())) == 2
    assert any(item["sku"] == sku for item in client.get("/api/v1/catalog").json()["items"])

    written = client.post(
        f"/api/v1/products/{sku}/write-off",
        json={"reason": "Брак / дефект"},
        headers=auth_headers("u_elena"),
    )
    assert written.status_code == 200, written.text
    body = written.json()
    assert body["status"] == "WRITTEN_OFF"
    assert body["write_off_reason"] == "Брак / дефект"
    assert body["write_off_at"].endswith("Z")
    assert body["images"] == []

    # С витрины исчез, в админке виден со статусом WRITTEN_OFF.
    assert all(item["sku"] != sku for item in client.get("/api/v1/catalog").json()["items"])
    admin_all = client.get("/api/v1/admin/products").json()
    assert any(item["sku"] == sku and item["status"] == "WRITTEN_OFF" for item in admin_all["items"])
    admin_written = client.get("/api/v1/admin/products", params={"status": "WRITTEN_OFF"}).json()
    assert any(item["sku"] == sku for item in admin_written["items"])

    # Файлы удалены, папка существует и пуста; старые URL больше не отдаются.
    assert folder.is_dir()
    assert list(folder.iterdir()) == []
    assert client.get(f"/api/v1/products/{sku}/photos").json()["total"] == 0
    assert client.get(urls[0]).status_code == 404
    stored = products_table().get_item(Key={"sku": sku})["Item"]
    assert stored["status"] == "WRITTEN_OFF"
    assert stored["write_off_reason"] == "Брак / дефект"
    assert stored["images"] == []

    # Повторное списание -> 409
    again = client.post(
        f"/api/v1/products/{sku}/write-off",
        json={"reason": "Ещё раз"},
        headers=auth_headers("u_elena"),
    )
    assert_problem(again, 409)

    # Проданный товар списать нельзя -> 409
    sold_sku = f"{yymm()}-WRO-0002"
    create(client, sold_sku, status="SOLD")
    sold = client.post(
        f"/api/v1/products/{sold_sku}/write-off",
        json={"reason": "Утеря"},
        headers=auth_headers("u_elena"),
    )
    assert_problem(sold, 409)

    # Нет товара -> 404; пустая причина -> 422; битый SKU -> 422
    assert_problem(
        client.post(f"/api/v1/products/{yymm()}-WRO-0099/write-off", json={"reason": "Брак"}),
        404,
    )
    blank_reason = client.post(
        f"/api/v1/products/{sold_sku}/write-off",
        json={"reason": "   "},
        headers=auth_headers("u_elena"),
    )
    assert_problem(blank_reason, 422)
    assert_problem(client.post("/api/v1/products/bad-sku/write-off", json={"reason": "Брак"}), 422)


def test_upload_compensation_removes_new_files_on_validation_and_db_errors(client, media_root, monkeypatch):
    sku = f"{yymm()}-CMP-0001"
    create(client, sku)
    folder = media_root / "products" / sku
    first = upload(client, sku, ("one.jpg", image_bytes(size=(20, 20)), "image/jpeg"))
    assert first.status_code == 201
    original = first.json()["items"][0]["filename"]

    # Второй файл в пачке битый: первый уже записанный файл удаляется (сирот нет).
    bad_batch = upload(
        client,
        sku,
        ("good.jpg", image_bytes(color=(1, 2, 3), size=(20, 20)), "image/jpeg"),
        ("bad.jpg", b"not an image", "image/jpeg"),
    )
    assert_problem(bad_batch, 415)
    assert sorted(p.name for p in folder.iterdir()) == [original]

    # Ошибка записи в БД после сохранения файлов: новые файлы удаляются, старый остаётся.
    real_table = products_table()

    class FailingUpdateTable:
        def get_item(self, *args, **kwargs):
            return real_table.get_item(*args, **kwargs)

        def update_item(self, *args, **kwargs):
            raise ProblemException(500, "Internal Server Error", "simulated DynamoDB failure")

    monkeypatch.setattr(photos_router, "products_table", lambda: FailingUpdateTable())

    failed = upload(
        client,
        sku,
        ("new1.jpg", image_bytes(color=(4, 5, 6), size=(20, 20)), "image/jpeg"),
        ("new2.jpg", image_bytes(color=(7, 8, 9), size=(20, 20)), "image/jpeg"),
    )
    assert_problem(failed, 500)
    assert sorted(p.name for p in folder.iterdir()) == [original]
    stored = products_table().get_item(Key={"sku": sku})["Item"]["images"]
    assert stored == [f"/media/products/{sku}/{original}"]


def test_cleanup_photos_dry_run_and_removal(client, media_root):
    sku = f"{yymm()}-CLN-0001"
    create(client, sku)
    response = upload(client, sku, *jpeg_files(2))
    assert response.status_code == 201
    names = [item["filename"] for item in response.json()["items"]]
    folder = media_root / "products" / sku
    valid_file = folder / names[0]
    (folder / names[1]).unlink()  # файл пропал, ссылка в БД осталась

    orphan_same_sku = folder / "99-deadbeef.jpg"
    orphan_same_sku.write_bytes(b"orphan")
    orphan_dir = media_root / "products" / f"{yymm()}-ORP-0001"
    orphan_dir.mkdir(parents=True)
    orphan_other_sku = orphan_dir / "01-0123abcd.jpg"
    orphan_other_sku.write_bytes(b"orphan")

    dry = cleanup_orphans(dry_run=True, log=lambda *_: None)
    assert dry == {"checked_files": 3, "orphans_found": 2, "deleted": 0, "missing_files": 1}
    assert orphan_same_sku.exists() and orphan_other_sku.exists()

    real = cleanup_orphans(dry_run=False, log=lambda *_: None)
    assert real == {"checked_files": 3, "orphans_found": 2, "deleted": 2, "missing_files": 1}
    assert not orphan_same_sku.exists()
    assert not orphan_other_sku.exists()
    assert valid_file.exists()
    assert folder.is_dir()
    assert orphan_dir.is_dir()
    # Сама запись товара в БД не меняется скриптом очистки.
    assert len(products_table().get_item(Key={"sku": sku})["Item"]["images"]) == 2
