from datetime import datetime, timedelta, timezone
from uuid import UUID

from tests.helpers import auth_headers, problem_keys


def open_shift(client, store_id="STORE_1", primary="seller_1", partner=None):
    payload = {"store_id": store_id, "primary_seller_id": primary}
    if partner is not None:
        payload["partner_seller_id"] = partner
    return client.post("/api/v1/shifts/open", json=payload, headers=auth_headers(primary))


def test_open_solo_and_partner_sets_distribution_mode(client):
    solo = open_shift(client, "STORE_1", "solo_seller")
    assert solo.status_code == 201, solo.text
    solo_body = solo.json()
    assert solo_body["distribution_mode"] == "SOLO"
    assert solo_body["partner_seller_id"] is None
    assert solo_body["status"] == "OPEN"
    assert solo_body["closed_at"] is None
    assert solo_body["snapshot_sales_total"] == 0
    assert solo_body["store_id"] == "STORE_1"
    assert solo_body["primary_seller_id"] == "solo_seller"
    UUID(solo_body["shift_id"], version=4)  # валидный UUID v4
    assert solo_body["opened_at"].endswith("Z")

    pair = open_shift(client, "STORE_2", "seller_a", "seller_b")
    assert pair.status_code == 201, pair.text
    pair_body = pair.json()
    assert pair_body["distribution_mode"] == "SPLIT_50_50"
    assert pair_body["partner_seller_id"] == "seller_b"
    assert pair_body["primary_seller_id"] == "seller_a"
    UUID(pair_body["shift_id"], version=4)


def test_open_shift_is_idempotent(client):
    first = open_shift(client, "STORE_1", "idem_seller", "idem_partner")
    assert first.status_code == 201
    second = open_shift(client, "STORE_1", "idem_seller", "idem_partner")
    assert second.status_code == 200
    assert second.json()["shift_id"] == first.json()["shift_id"]
    assert second.headers.get("idempotent-replayed") == "true"

    # Дубликата в истории нет
    history = client.get("/api/v1/shifts/history").json()
    assert history["total"] == 1
    assert len(history["items"]) == 1

    # Тот же магазин и продавец, но другой состав — конфликт
    conflict = open_shift(client, "STORE_1", "idem_seller", None)
    assert conflict.status_code == 409
    assert conflict.headers["content-type"].startswith("application/problem+json")
    assert problem_keys(conflict.json())


def test_cannot_open_second_active_shift_for_same_seller(client):
    first = open_shift(client, "STORE_1", "seller_1", None)
    assert first.status_code == 201

    # Тот же продавец в другом магазине
    other_store = open_shift(client, "STORE_2", "seller_1", None)
    assert other_store.status_code == 409
    assert "active shift" in other_store.json()["title"].lower()

    # Тот же продавец как напарник в другой смене
    as_partner = open_shift(client, "STORE_2", "seller_2", "seller_1")
    assert as_partner.status_code == 409
    assert as_partner.json()["status"] == 409

    # Другой продавец в том же магазине (в магазине уже открыта смена)
    same_store = open_shift(client, "STORE_1", "seller_3", None)
    assert same_store.status_code == 409
    assert "store already has an active shift" in same_store.json()["title"].lower()

    # Свободные продавцы в свободном магазине — можно
    ok = open_shift(client, "STORE_2", "seller_4", "seller_5")
    assert ok.status_code == 201
    assert ok.json()["distribution_mode"] == "SPLIT_50_50"

    # После закрытия первой смены продавец снова может открыть смену
    closed = client.post(f"/api/v1/shifts/{first.json()['shift_id']}/close")
    assert closed.status_code == 200
    again = open_shift(client, "STORE_1", "seller_1", None)
    assert again.status_code == 201


def test_close_shift_sets_snapshot_and_status(client):
    opened = open_shift(client, "STORE_1", "closer", "partner_x").json()
    shift_id = opened["shift_id"]

    active = client.get("/api/v1/shifts/active/STORE_1")
    assert active.status_code == 200
    assert active.json()["shift_id"] == shift_id

    closed = client.post(
        f"/api/v1/shifts/{shift_id}/close",
        json={"snapshot_sales_total": 12345.50},
        headers=auth_headers("closer"),
    )
    assert closed.status_code == 200, closed.text
    body = closed.json()
    assert body["status"] == "CLOSED"
    assert body["closed_at"] is not None
    assert body["closed_at"].endswith("Z")
    assert body["snapshot_sales_total"] == 12345.5
    assert isinstance(body["snapshot_sales_total"], float)

    # Повторное закрытие — 409
    again = client.post(f"/api/v1/shifts/{shift_id}/close", json={"snapshot_sales_total": 1})
    assert again.status_code == 409
    assert again.headers["content-type"].startswith("application/problem+json")

    # Активной смены больше нет
    no_active = client.get("/api/v1/shifts/active/STORE_1")
    assert no_active.status_code == 404
    assert no_active.headers["content-type"].startswith("application/problem+json")
    assert problem_keys(no_active.json())

    # Закрытие без тела запроса — snapshot по умолчанию 0
    opened2 = open_shift(client, "STORE_2", "closer2").json()
    closed2 = client.post(f"/api/v1/shifts/{opened2['shift_id']}/close")
    assert closed2.status_code == 200
    assert closed2.json()["snapshot_sales_total"] == 0

    # Несуществующая смена — 404
    missing = client.post("/api/v1/shifts/00000000-0000-4000-8000-000000000000/close")
    assert missing.status_code == 404
    assert problem_keys(missing.json())


def test_history_filters_sorting_and_pagination(client):
    created = []
    # Три смены в разных магазинах (одновременно открытые смены не конфликтуют)
    s1 = open_shift(client, "STORE_1", "hist_a", "hist_shared").json()
    created.append(s1)
    # Закрываем, чтобы открыть следующие в том же магазине
    client.post(f"/api/v1/shifts/{s1['shift_id']}/close")

    s2 = open_shift(client, "STORE_1", "hist_b", None).json()
    created.append(s2)
    client.post(f"/api/v1/shifts/{s2['shift_id']}/close")

    s3 = open_shift(client, "STORE_2", "hist_c", "hist_shared").json()
    created.append(s3)

    all_history = client.get("/api/v1/shifts/history").json()
    assert all_history["total"] == 3
    assert len(all_history["items"]) == 3
    assert all_history["next_cursor"] is None
    # По умолчанию сначала новые
    opened = [item["opened_at"] for item in all_history["items"]]
    assert opened == sorted(opened, reverse=True)

    # Фильтр по продавцу: hist_shared — напарник в первой и третьей сменах
    shared = client.get("/api/v1/shifts/history", params={"seller_id": "hist_shared"}).json()
    assert shared["total"] == 2
    assert {item["shift_id"] for item in shared["items"]} == {s1["shift_id"], s3["shift_id"]}

    primary_only = client.get("/api/v1/shifts/history", params={"seller_id": "hist_b"}).json()
    assert primary_only["total"] == 1
    assert primary_only["items"][0]["shift_id"] == s2["shift_id"]

    # Пагинация
    page1 = client.get("/api/v1/shifts/history", params={"limit": 2}).json()
    assert page1["total"] == 3
    assert len(page1["items"]) == 2
    assert page1["limit"] == 2
    assert page1["next_cursor"]

    page2 = client.get(
        "/api/v1/shifts/history", params={"limit": 2, "cursor": page1["next_cursor"]}
    ).json()
    assert len(page2["items"]) == 1
    assert page2["next_cursor"] is None
    collected = [i["shift_id"] for i in page1["items"] + page2["items"]]
    assert len(set(collected)) == 3
    assert set(collected) == {s1["shift_id"], s2["shift_id"], s3["shift_id"]}

    # Фильтр по дате
    today = datetime.now(timezone.utc).date().isoformat()
    tomorrow = (datetime.now(timezone.utc).date() + timedelta(days=1)).isoformat()
    yesterday = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()

    today_only = client.get(
        "/api/v1/shifts/history", params={"date_from": today, "date_to": today}
    ).json()
    assert today_only["total"] == 3

    future_only = client.get("/api/v1/shifts/history", params={"date_from": tomorrow}).json()
    assert future_only["total"] == 0

    past_only = client.get("/api/v1/shifts/history", params={"date_to": yesterday}).json()
    assert past_only["total"] == 0

    # Некорректные параметры
    bad_cursor = client.get("/api/v1/shifts/history", params={"cursor": "!!!not-base64!!!"})
    assert bad_cursor.status_code == 422
    assert bad_cursor.headers["content-type"].startswith("application/problem+json")

    bad_date = client.get("/api/v1/shifts/history", params={"date_from": "not-a-date"})
    assert bad_date.status_code == 422

    bad_range = client.get(
        "/api/v1/shifts/history", params={"date_from": tomorrow, "date_to": yesterday}
    )
    assert bad_range.status_code == 422


def test_shift_request_validation_and_rfc7807(client):
    # Напарник совпадает с основным продавцом
    same = client.post(
        "/api/v1/shifts/open",
        json={"store_id": "STORE_1", "primary_seller_id": "x", "partner_seller_id": "x"},
    )
    assert same.status_code == 422
    assert same.headers["content-type"].startswith("application/problem+json")
    body = same.json()
    assert problem_keys(body)
    assert body["errors"]

    # Неверный магазин (склад не может открыть смену)
    bad_store = client.post(
        "/api/v1/shifts/open",
        json={"store_id": "WAREHOUSE", "primary_seller_id": "x"},
    )
    assert bad_store.status_code == 422

    # Пустой primary_seller_id
    empty = client.post(
        "/api/v1/shifts/open",
        json={"store_id": "STORE_1", "primary_seller_id": "   "},
    )
    assert empty.status_code == 422

    # Несуществующий маршрут — тоже RFC 7807
    not_found = client.get("/api/v1/does-not-exist")
    assert not_found.status_code == 404
    assert not_found.headers["content-type"].startswith("application/problem+json")
    assert problem_keys(not_found.json())
