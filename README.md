# COLIBRI · Backend (Этап 03 — HR, POS, возвраты, отчёты)

Бэкенд на **FastAPI + AWS DynamoDB (boto3) / LocalStack (Docker)**. Реализован полный цикл ТЗ Этапа 03 поверх функций Этапа 1:

- **HR:** найм сотрудников (`POST /api/v1/users`), автоматический 4-значный PIN (хранится только bcrypt-хэш, показывается один раз), вход по PIN (`POST /api/v1/auth/login`) с блокировкой на 5 минут после 3 неверных попыток через таблицу `colibri_login_attempts` с нативным TTL=300 c, увольнение через soft delete (`POST /api/v1/users/{id}/fire` → `status=FIRED`, `fired_at`), запрет физического удаления, немедленная блокировка входа уволенных, статистика и отчёты по денормализованным именам;
- **Смены:** одиночная (`split_ratio=100/0`) и совместная (`50/50` с напарником из ACTIVE-продавцов того же филиала), закрытие вручную или автоматически (отчёт за смену / 3 часа бездействия, `last_activity` обновляется при любом API-запросе с `shift_id`), уведомления директору/администратору, фоновый воркер каждые 5 минут + ручной запуск;
- **POS-продажи:** поиск по SKU, взаимный пересчёт цены/скидки, согласование скидок >10% / лимита категории / min_margin (`PENDING_APPROVAL` → `approve` / `reject` / `set-discount`, продавец не может сам подтвердить), `TransactWriteItems` для атомарного списания остатка и создания продажи, защита от двойной продажи, денормализация ФИО продавцов;
- **Оплаты:** `CASH`, `CARD`, `MIXED` (массив `[{"type":"cash","amount":700},{"type":"card","amount":300}]`, сумма = итогу), `BARTER`, `PARTIAL`, `HONEST_WORD` (обязательный комментарий, `actual_received_amount` отдельно от `total_amount`);
- **Возвраты:** поиск по номеру чека/артикулу, новый SKU не создаётся (старый → `RETURNED`/`REQUIRES_REPRICING`, `was_returned=true`, метка «БЫЛ В ВОЗВРАТЕ», `return_comment`), новая продажа с отрицательной суммой и `is_return=true`, отдельный способ возврата денег, дефект → `REQUIRES_REPRICING` и скрытие с витрины до переоценки руководителем (`POST /api/v1/products/{sku}/reprice`);
- **Отчёты:** `GET /api/v1/reports/sales`, `GET /api/v1/reports/employees`, `GET /api/v1/users/{id}/stats` — только по полям продажи, без JOIN; исторические ФИО уволенных сохраняются;
- **Безопасность:** RBAC проверяется только на сервере, списание (`write-off`) — только `ADMIN`, согласование скидок — только `MANAGER`/`ADMIN`; PIN только bcrypt; health-check `/health` проверяет доступность DynamoDB/LocalStack.

### Быстрый старт Stage 03

```powershell
docker compose up --build
```

LocalStack поднимается на `http://localhost:4566`, API — на `http://localhost:8000`, Swagger — `/docs`, health — `/health`. Скрипт `scripts/create_tables.py` создаёт все таблицы (включая TTL для `login_attempts`), `scripts/seed_data.py --if-empty` пишет демо-смены. Фоновый воркер автозакрытия запускается вместе с API (`AUTO_CLOSE_INTERVAL_SECONDS=300`).

### Основные эндпоинты Stage 03

| Назначение | Метод и путь |
|---|---|
| Создать сотрудника (первый — bootstrap без авторизации) | `POST /api/v1/users` |
| Список / карточка / уволить | `GET /api/v1/users`, `GET /api/v1/users/{id}`, `POST /api/v1/users/{id}/fire` |
| Вход по PIN / текущий сотрудник | `POST /api/v1/auth/login`, `GET /api/v1/auth/me` |
| Открыть/закрыть смену, отчёт, автозакрытие | `POST /api/v1/shifts/open`, `POST /api/v1/shifts/{id}/close`, `POST /api/v1/shifts/{id}/report`, `POST /api/v1/shifts/auto-close/run` |
| Продажа (201/202 PENDING_APPROVAL) | `POST /api/v1/sales` |
| Поиск чека/по SKU, список, чек | `GET /api/v1/sales/search?query=...`, `GET /api/v1/sales`, `GET /api/v1/sales/{sale_id}` |
| Возврат | `POST /api/v1/sales/{sale_id}/return` или `POST /api/v1/returns` |
| Заявки на скидку | `GET /api/v1/discount-approvals`, `POST /api/v1/discount-approvals/{id}/approve`, `.../reject`, `.../set-discount` |
| Переоценка дефекта | `POST /api/v1/products/{sku}/reprice` |
| Отчёты / уведомления / правила категорий | `GET /api/v1/reports/sales`, `GET /api/v1/reports/employees`, `GET /api/v1/notifications`, `PUT /api/v1/category-rules/{category}` |
| Health-check DynamoDB/LocalStack | `GET /health` |

Пример продажи со смешанной оплатой:

```json
POST /api/v1/sales
{
  "sku": "2612-BRD-0001",
  "shift_id": "<uuid>",
  "payment_type": "MIXED",
  "payments": [{"type": "cash", "amount": 700}, {"type": "card", "amount": 300}]
}
```

Пример бартера: `{"sku": "...", "shift_id": "...", "payment_type": "BARTER", "comment": "Обмен на товар"}` → `total_amount=5000`, `actual_received_amount=0`, `payment_type="BARTER"`.

### Таблицы DynamoDB Stage 03

`colibri_products`, `colibri_shifts`, `colibri_users` (PK `user_id`), `colibri_sales` (PK `sale_id`, SK `timestamp`), `colibri_discount_approvals` (PK `approval_id`), `colibri_sale_drafts`, `colibri_login_attempts` (PK `attempt_key`, TTL `ttl` = 300 c), `colibri_notifications`, `colibri_category_rules`.

> Samosale-лояльность и расчёт зарплаты намеренно не реализованы (заглушка/только `sales_sum` за период). Внешние photo-API не используются.

---

# Ниже — исходная документация Этапа 1 (актуальна для каталога, фото, витрины)

Бэкенд на **FastAPI + AWS DynamoDB (boto3)** для первого этапа проекта COLIBRI:

- каталог товаров: создание, полная замена карточки, подтверждение ИИ-черновиков, публичная витрина и админский список;
- полный жизненный цикл фотографий товара: загрузка, список, удаление, смена главного фото/порядка, очистка при удалении и списании (`WRITTEN_OFF`), раздача `/media`, скрипт очистки сирот;
- рабочие смены продавцов: открытие (соло или 50/50 с напарником), закрытие со снимком суммы продаж, активная смена магазина, история с фильтрами и пагинацией;
- обновлённая витрина `index.html`, которая берёт товары из API, а не из захардкоженных массивов, показывает фото и галерею, а в карточке/приёмке позволяет управлять фотографиями, удалять товар и списывать его.

---

## 1. Быстрый старт: от нуля до работающей витрины

### Что понадобится

1. **Docker Desktop** — скачайте и установите с официального сайта, запустите. На Windows убедитесь, что используется WSL 2 (Docker Desktop предложит настроить это при первом запуске).
2. Папка с проектом (там, где лежит этот `README.md`).

### Шаг 1. Откройте терминал в папке проекта

- **Windows:** откройте папку в Проводнике, кликните в адресную строку, введите `powershell` и нажмите Enter.
- **macOS / Linux:** откройте Terminal и перейдите в папку командой `cd путь/к/папке`.

### Шаг 2. Запустите проект

Выполните одну команду:

```powershell
docker compose up --build
```

При первом запуске Docker скачает образы и установит зависимости — это может занять несколько минут. Дождитесь в логе строк примерно такого вида:

```text
colibri-api  | Созданы таблицы: colibri_products, colibri_shifts
colibri-api  | Записано товаров: 3 (в colibri_products)
colibri-api  | Записано смен: 3 (в colibri_shifts)
colibri-api  | Uvicorn running on http://0.0.0.0:8000
```

Что произошло автоматически:

- поднялась локальная DynamoDB (`amazon/dynamodb-local`) на порту `8001`;
- API создал таблицы `colibri_products` и `colibri_shifts` с индексами;
- сид записал **3 демо-товара** (платье, сумка, пальто) со статусом `AVAILABLE` и сгенерированными через Pillow JPEG-фотографиями в `media/products/{sku}/` — галерея на витрине видна сразу;
- в таблице смен появились три тестовые смены (две закрытые + одна открытая `SPLIT_50_50` в `STORE_1`);
- запустился сам API на порту `8000`, фотографии раздаются по `/media/...` из тома `media_data`.

### Шаг 3. Откройте витрину

В браузере перейдите по адресу:

- **Витрина:** <http://localhost:8000/>
- **Swagger (документация API):** <http://localhost:8000/docs>

Витрина загрузит товары из `GET /api/v1/catalog`. Пока данные идут, показываются карточки-скелетоны; если API недоступен — появится сообщение об ошибке с кнопкой «Повторить» и всплывающее уведомление.

Можно открыть и сам файл `index.html` двойным кликом (через `file://`) — витрина обратится к `http://localhost:8000`, CORS для этого уже настроен.

### Шаг 4. Остановить или сбросить

- Остановить: `Ctrl + C` в терминале (или `docker compose down`).
- **Полностью сбросить базу** (удалить данные DynamoDB) и заново получить тестовые смены:

  ```powershell
  docker compose down -v
  docker compose up --build
  ```

  Без `-v` данные сохраняются между перезапусками (и таблицы DynamoDB, и фотографии в папке `uploads/ рядом с index.html`), а повторный сид не перезаписывает смены, если таблица смен уже содержит данные. `-v` удаляет базу, но папку `uploads/` не трогает — используйте `scripts/cleanup_photos.py --dry-run` для очистки старых фото вручную.

> Если команда `docker compose` не найдена, установите/обновите Docker Desktop. В старых версиях может работать `docker-compose` (с дефисом) — тогда используйте его.

---

## 2. Что смотреть в Swagger и как проверить критерии приёмки

Swagger: <http://localhost:8000/docs>. Почти все ручки можно вызывать прямо оттуда кнопкой **Try it out**.

| Проверка | Как убедиться |
|---|---|
| API и DynamoDB Local поднимаются одной командой | `docker compose up --build` → логи без ошибок, `/docs` открывается |
| Витрина отдаёт только подтверждённые товары и не раскрывает закупочную цену | `GET /api/v1/catalog` → у всех элементов `status: "AVAILABLE"`, `is_ai_draft: false`, поля `price_in` **нет** |
| В админке видны все статусы и `price_in` | `GET /api/v1/admin/products` (с заголовком `X-Seller-ID: u_elena`) |
| Смена с напарником делится 50/50 | `POST /api/v1/shifts/open` с `partner_seller_id` → `distribution_mode: "SPLIT_50_50"` |
| Нельзя открыть вторую активную смену тому же продавцу | Повторный `POST /api/v1/shifts/open` для продавца с уже открытой сменой → `409 Conflict` (RFC 7807) |
| Витрина `index.html` показывает товары из БД и фильтры работают | Откройте <http://localhost:8000/>, выберите бренд/размер/магазин/цену — список меняется, запросы уходят на `/api/v1/catalog?...` |
| Фото товара загружаются и видны на витрине | `POST /api/v1/products/{sku}/photos` (multipart, поле `files`) → в `media/products/{sku}/` появились файлы, URL есть в `images`, карточка и галерея показывают фото |
| Повторная загрузка не затирает старые фото | Загрузите ещё фото в тот же SKU → старые файлы на месте, новые добавились с именами `02-…`, `03-…` |
| Удаление товара и списание очищают фото | `DELETE /api/v1/products/{sku}` (200) или `POST /api/v1/products/{sku}/write-off` → записи/фото нет, папка `media/products/{sku}/` существует и пуста |
| Фото переживают перезапуск | `docker compose down && docker compose up` (без `-v`) → ранее загруженные `/media/...` по-прежнему отдаются с кодом 200 |
| Swagger работает | Открывается <http://localhost:8000/docs>, в нём есть раздел `photos` и `/api/v1/products/{sku}/write-off` |

---

## 3. Как устроен проект

```text
.
├── app/
│   ├── main.py            # FastAPI, CORS, подключение роутеров, /health, отдача index.html на /
│   ├── config.py          # настройки из переменных окружения / .env
│   ├── db.py              # boto3-подключение к DynamoDB
│   ├── deps.py            # mock-auth X-Seller-ID
│   ├── errors.py          # ошибки в формате RFC 7807 (application/problem+json)
│   ├── serialization.py   # кастомный JSON-энкодер для Decimal
│   ├── converters.py      # Pydantic <-> DynamoDB, ISO 8601 timestamps
│   ├── schemas.py         # Pydantic-схемы, валидация SKU, перечисления
│   ├── services/
│   │   └── photo_storage.py # вся работа с диском: пути, Pillow-проверка, EXIF, удаление файлов
│   └── routers/
│       ├── catalog.py     # GET /api/v1/catalog, GET /api/v1/admin/products
│       ├── products.py    # POST/PUT/DELETE /products, PATCH /products/{sku}/confirm
│       ├── photos.py      # /products/{sku}/photos*, POST /products/{sku}/write-off
│       └── shifts.py      # /api/v1/shifts/*
├── scripts/
│   ├── create_tables.py   # создание таблиц и GSI (идемпотентно, ждёт DynamoDB Local)
│   ├── seed_data.py       # 3 демо-товара с JPEG-фото + тестовые смены (--if-empty для Docker)
│   └── cleanup_photos.py  # удаление файлов-сирот в media/products (--dry-run)
├── media/products/        # фотографии товаров (в .gitignore; в Docker — том media_data)
├── tests/                 # pytest + moto (mock AWS): 30 тестов
├── index.html             # витрина + служебные демо-разделы
├── requirements.txt
├── Dockerfile
├── docker-compose.yml
├── .env.example
└── README.md
```

---

## 4. Модель данных DynamoDB

Никаких JOIN и реляционных связей: только точечные операции, `Query` по GSI, `Scan` для админских выборок и атомарные `ConditionExpression`.

### Таблица `colibri_products`

| Атрибут | Тип | Описание |
|---|---|---|
| `sku` (PK) | S | Артикул формата `YYMM-BRAND-XXXX`, например `2612-PNK-0001` |
| `name`, `brand`, `size` | S | Название, бренд, размер |
| `condition` | S | `NEW` \| `USED` \| `DEFECT` |
| `price_in` | N | Входная цена. **Никогда не возвращается** в `/api/v1/catalog` |
| `price_out` | N | Цена продажи |
| `max_discount_pct` | N | Максимальная скидка, % (0–100) |
| `location` | S | `STORE_1` \| `STORE_2` \| `WAREHOUSE` |
| `status` | S | `DRAFT` \| `AVAILABLE` \| `RESERVED` \| `IN_TRANSIT` \| `SOLD` \| `WRITTEN_OFF` |
| `is_ai_draft` | BOOL | `true` — карточка создана ИИ и ждёт подтверждения |
| `images` | L | Список относительных URL фото `/media/products/{sku}/{filename}`; порядок = порядок показа, `images[0]` — главное фото. Управляется только фото-эндпоинтами |
| `write_off_reason`, `write_off_at`, `updated_at` | S | Причина и время списания (ISO 8601 UTC) для `WRITTEN_OFF`; `updated_at` обновляется при любых операциях с фото |
| `created_at`, `updated_at` | S | ISO 8601 UTC |
| необязательные поля витрины | | `old_price`, `product_type`, `hue`, `pattern`, `categories`, `description` — нужны, чтобы сохранить текущий вид карточек в `index.html` |

**GSI `status_location_index`:** PK `status`, SK `location` — используется публичной витриной (`status = AVAILABLE`, при необходимости + `location`).

Правила SKU (`YYMM-BRAND-XXXX`):

- `YYMM` — четыре цифры: две цифры года и месяц `01..12`;
- `BRAND` — код бренда заглавными латинскими буквами/цифрами, начинается с буквы, 2–10 символов;
- `XXXX` — четыре цифры;
- месяц в SKU **не может быть позже текущего** (проверяется по UTC). Пример корректного: `2612-PNK-0001`.

Если `is_ai_draft = true` при создании или замене товара, сервер принудительно ставит `status = DRAFT`.

### Таблица `colibri_shifts`

| Атрибут | Тип | Описание |
|---|---|---|
| `shift_id` (PK) | S | UUID v4 |
| `store_id` | S | `STORE_1` \| `STORE_2` (склад смену не открывает) |
| `primary_seller_id` | S | Основной продавец |
| `partner_seller_id` | S? | Напарник (если есть) |
| `distribution_mode` | S | `SOLO` (без напарника) \| `SPLIT_50_50` (с напарником) |
| `opened_at` | S | ISO 8601 UTC |
| `closed_at` | S? | ISO 8601 UTC, `null` пока смена открыта |
| `status` | S | `OPEN` \| `CLOSED` |
| `snapshot_sales_total` | N | Сумма продаж на момент закрытия (в этапе 1 передаётся при закрытии, по умолчанию `0`) |

**GSI `active_shifts_index`:** PK `store_id`, SK `status` — используется `GET /api/v1/shifts/active/{store_id}`.

---

## 5. API: эндпоинты и примеры

Базовый адрес локально: `http://localhost:8000`.

### Товары

| Метод | Путь | Назначение |
|---|---|---|
| `POST` | `/api/v1/products` | Создать товар (201). Если `is_ai_draft=true` → `status=DRAFT`. Поле `images` игнорируется (фото добавляются только через `/photos`) |
| `PUT` | `/api/v1/products/{sku}` | Полная замена карточки (кроме `sku`, `created_at` и `images` — список фото сохраняется как есть; `images` из тела игнорируется) |
| `PATCH` | `/api/v1/products/{sku}/confirm` | Подтвердить ИИ-черновик: `is_ai_draft=false`, `status=AVAILABLE` через `ConditionExpression` |
| `DELETE` | `/api/v1/products/{sku}` | Удалить товар: запись из DynamoDB, затем все файлы из `media/products/{sku}/` (папка остаётся пустой). Ответ `200 {"sku": "...", "deleted": true}`; нет SKU — `404` |
| `POST` | `/api/v1/products/{sku}/write-off` | Списать товар: тело `{"reason": "..."}` → `status=WRITTEN_OFF`, `write_off_reason`, `write_off_at`; фото удаляются, папка остаётся пустой. `200`; `404` — нет SKU; `409` — уже списан или продан |
| `POST` | `/api/v1/products/{sku}/photos` | Загрузить 1–10 фото (multipart, поле `files`): `201`; `404` — нет SKU; `409` — превышен лимит; `413` — файл > 10 МБ; `415` — не JPEG/PNG/WebP; `422` — битый SKU |
| `GET` | `/api/v1/products/{sku}/photos` | Список фото товара: `filename`, `url`, `size`, `is_main` (`images[0]`); `200`/`404` |
| `DELETE` | `/api/v1/products/{sku}/photos/{filename}` | Удалить одно фото: атомарно убрать из `images`, затем удалить файл; `200` (если файла на диске уже нет — warning в лог, всё равно `200`); `404` — нет товара/фото |
| `PATCH` | `/api/v1/products/{sku}/photos/order` | Порядок фото: `{"filenames": [...]}` — ровно текущий состав; первое имя становится главным. `200`; `422` — состав не совпадает с БД |
| `GET` | `/api/v1/catalog` | Публичная витрина: только `AVAILABLE` и `is_ai_draft=false`, без `price_in` (списанные `WRITTEN_OFF` не видны) |
| `GET` | `/api/v1/admin/products` | Все товары всех статусов, включая `WRITTEN_OFF` и `price_in` |
| `GET` | `/media/products/{sku}/{filename}` | Статическая read-only раздача фотографий из `MEDIA_ROOT` |

Фильтры `GET /api/v1/catalog`:

- `brand` — без учёта регистра;
- `size` — точное совпадение (например, `S / 42`);
- `location` — `STORE_1` / `STORE_2` / `WAREHOUSE` (идёт по GSI);
- `price_range` — `MIN-MAX`, можно открытые края: `1000-5000`, `1000-`, `-5000`;
- дополнительно `price_min` и `price_max` (числа).

Ответ: `{"items": [...], "total": N}`. Деньги и `Decimal` сериализуются кастомным энкодером как JSON-числа (`8900`, `1500.5`), а не строки.

Примеры (PowerShell):

```powershell
# Публичная витрина с фильтрами
Invoke-RestMethod "http://localhost:8000/api/v1/catalog?brand=Pinko&price_range=5000-10000"

# Создать ИИ-черновик (месяц в SKU — не позже текущего)
$body = @{
  sku = "2612-ART-0001"; name = "Платье-черновик"; brand = "Pinko"; size = "S / 42"
  condition = "NEW"; price_in = 3000; price_out = 6500; max_discount_pct = 10
  location = "STORE_1"; is_ai_draft = $true
} | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri "http://localhost:8000/api/v1/products" `
  -ContentType "application/json; charset=utf-8" -Body ([Text.Encoding]::UTF8.GetBytes($body)) `
  -Headers @{ "X-Seller-ID" = "u_elena" }

# Подтвердить черновик (теперь товар появится в /api/v1/catalog)
Invoke-RestMethod -Method Patch "http://localhost:8000/api/v1/products/2612-ART-0001/confirm"

# Админский список с закупочными ценами
Invoke-RestMethod "http://localhost:8000/api/v1/admin/products" -Headers @{ "X-Seller-ID" = "u_elena" }
```

Пример с `curl` (bash / Git Bash):

```bash
curl "http://localhost:8000/api/v1/catalog?location=STORE_1&price_range=1000-9000"

curl -X POST "http://localhost:8000/api/v1/products" \
  -H "Content-Type: application/json" -H "X-Seller-ID: u_elena" \
  -d '{"sku":"2612-ART-0001","name":"Платье-черновик","brand":"Pinko","size":"S / 42","condition":"NEW","price_in":3000,"price_out":6500,"max_discount_pct":10,"location":"STORE_1","is_ai_draft":true}'

curl -X PATCH "http://localhost:8000/api/v1/products/2612-ART-0001/confirm" -H "X-Seller-ID: u_anna"

# Фото: загрузка (multipart, поле files), список, порядок, удаление
curl -X POST "http://localhost:8000/api/v1/products/2612-ART-0001/photos" \
  -H "X-Seller-ID: u_anna" -F "files=@photo1.jpg" -F "files=@photo2.png"
curl "http://localhost:8000/api/v1/products/2612-ART-0001/photos"
curl -X PATCH "http://localhost:8000/api/v1/products/2612-ART-0001/photos/order" \
  -H "Content-Type: application/json" -H "X-Seller-ID: u_anna" \
  -d '{"filenames":["02-abcd1234.png","01-deadbeef.jpg"]}'
curl -X DELETE "http://localhost:8000/api/v1/products/2612-ART-0001/photos/02-abcd1234.png" -H "X-Seller-ID: u_anna"

# Списание (фото и папка очищаются, товар исчезает с витрины) и удаление товара
curl -X POST "http://localhost:8000/api/v1/products/2612-ART-0001/write-off" \
  -H "Content-Type: application/json" -H "X-Seller-ID: u_elena" -d '{"reason":"Брак / дефект"}'
curl -X DELETE "http://localhost:8000/api/v1/products/2612-ART-0001" -H "X-Seller-ID: u_elena"
```

Ответы с ошибками:

- `409` при повторном `POST` с тем же SKU, при подтверждении не-ИИ-товара или уже подтверждённого черновика, при попытке открыть вторую смену, при превышении лимита фото (больше 10) и при повторном списании/списании проданного товара;
- `404` для несуществующего SKU/смены/фото или если активной смены в магазине нет;
- `413` — файл фото больше `MAX_PHOTO_SIZE_MB` (по умолчанию 10 МБ);
- `415` — файл не является настоящим JPEG/PNG/WebP (проверяется Pillow, а не расширение или `Content-Type`);
- `422` при неверном SKU (формат, `../etc`, будущий месяц), неверном диапазоне цен, неверных датах/курсоре, несовпадающем составе `filenames` в порядке фото и т.п.

### Смены

| Метод | Путь | Назначение |
|---|---|---|
| `POST` | `/api/v1/shifts/open` | Открыть смену: с напарником → `SPLIT_50_50`, без → `SOLO` |
| `POST` | `/api/v1/shifts/{shift_id}/close` | Закрыть смену: `closed_at`, `status=CLOSED`, `snapshot_sales_total` |
| `GET` | `/api/v1/shifts/active/{store_id}` | Текущая открытая смена магазина (или 404) |
| `GET` | `/api/v1/shifts/history` | История: `limit`, `cursor`, `seller_id`, `date_from`, `date_to` |

Особенности:

- **Идемпотентность открытия.** Повторный `POST /api/v1/shifts/open` с теми же `store_id`, `primary_seller_id`, `partner_seller_id`, пока смена открыта, возвращает **тот же** объект с кодом `200` и заголовком `Idempotent-Replayed: true` (первый вызов — `201`). Дубликат не создаётся.
- **Запрет второй активной смены.** Если у продавца (как основного или напарника) уже есть `OPEN`-смена в другом магазине, либо в магазине уже открыта смена с другим составом — `409 Conflict`. Закрытая смена не мешает открыть новую.
- **Закрытие.** Тело необязательно: `{"snapshot_sales_total": 12345.50}`; без тела сумма `0`. Повторное закрытие — `409`.
- **История.** Сортировка от новых к старым, пагинация через `limit` (1–100, по умолчанию 20) и `cursor` → `next_cursor` из ответа. `seller_id` ищет и среди основных, и среди напарников. `date_from`/`date_to` — дата `YYYY-MM-DD` (дата без времени трактуется как начало/конец дня UTC) или полный ISO 8601.

Примеры:

```powershell
# Открыть смену с напарником → SPLIT_50_50
$shift = @{ store_id = "STORE_2"; primary_seller_id = "u_igor"; partner_seller_id = "u_anna" } | ConvertTo-Json
$opened = Invoke-RestMethod -Method Post -Uri "http://localhost:8000/api/v1/shifts/open" -ContentType "application/json" -Body $shift
$opened | Format-List

# Повтор того же запроса → 200 и тот же shift_id (дубликат не создаётся)
Invoke-RestMethod -Method Post -Uri "http://localhost:8000/api/v1/shifts/open" -ContentType "application/json" -Body $shift | Select-Object shift_id, distribution_mode

# Активная смена магазина
Invoke-RestMethod "http://localhost:8000/api/v1/shifts/active/STORE_1"

# Закрыть смену со снимком суммы
Invoke-RestMethod -Method Post -Uri "http://localhost:8000/api/v1/shifts/$($opened.shift_id)/close" -ContentType "application/json" -Body '{"snapshot_sales_total": 15400}'

# История: фильтр по продавцу и пагинация
Invoke-RestMethod "http://localhost:8000/api/v1/shifts/history?seller_id=u_marta&limit=2"
Invoke-RestMethod "http://localhost:8000/api/v1/shifts/history?date_from=2026-01-01&date_to=2026-12-31"
```

### Служебное

- `GET /health` — `{"status":"ok","version":"2.0.0"}`.
- `GET /` — отдаёт `index.html` (витрину).

---

## 6. Ошибки: формат RFC 7807

Все ошибки (включая ошибки валидации FastAPI, 404 на несуществующий маршрут и конфликты) возвращаются с `Content-Type: application/problem+json`:

```json
{
  "type": "https://httpstatuses.io/409",
  "title": "Product already exists",
  "status": 409,
  "detail": "Product with SKU 2612-PNK-0001 already exists",
  "instance": "/api/v1/products"
}
```

Для ошибок валидации (`422`) добавляется массив `errors` с полями `loc`, `msg`, `type`.

---

## 7. Mock-аутентификация (`X-Seller-ID`)

На этапе 1 настоящей авторизации (JWT/PIN) нет. Вместо неё используется необязательный заголовок:

```http
X-Seller-ID: u_elena
```

- Заголовок задокументирован в OpenAPI (виден в Swagger у `GET /api/v1/admin/products` и у ручек смен) и читается единой зависимостью `app/deps.py`.
- Для удобства ручной проверки и Swagger запросы **без заголовка не блокируются** (подставляется `anonymous`). В продакшене на этом месте должна появиться реальная проверка токена/прав.
- Витрина `index.html` передаёт `X-Seller-ID` при запросе админского списка (для служебных демо-разделов), используя id вошедшего сотрудника или `u_elena` по умолчанию.

---

## 8. Фото товаров

Фотографии хранятся **на локальном диске**, без S3/CDN/внешних сервисов. Вся работа с файловой системой собрана в `app/services/photo_storage.py`.

- **Где лежат:** `MEDIA_ROOT/products/{sku}/` (по умолчанию `media/products/{sku}/`, в Docker — том `media_data`, смонтированный в `/app/media`). Папка называется точно по SKU.
- **Имена файлов:** генерирует только сервер — `{NN}-{uuid4.hex[:8]}.{ext}`, например `01-ab12cd34.jpg`, `02-9f8e7d6c.png`. Оригинальное имя и `Content-Type` клиента не используются; добавить/перезаписать существующий файл через загрузку нельзя.
- **Форматы и обработка:** только настоящие JPEG, PNG и WebP (проверка Pillow `Image.open` + `verify`). EXIF-ориентация применяется (фото с телефона не поворачиваются набок), после чего EXIF/GPS/комментарии полностью вырезаются пересозданием чистого изображения.
- **Лимиты:** 1–10 файлов за запрос; всего до 10 фото на товар (`MAX_PHOTOS_PER_PRODUCT`); файл до 10 МБ (`MAX_PHOTO_SIZE_MB`). Превышение — `409`/`413`/`415` в формате RFC 7807.
- **Порядок и главное фото:** список `images` в DynamoDB хранит относительные URL `/media/products/{sku}/{filename}` в порядке показа; `images[0]` — главное фото (показывается на карточке витрины). Порядок меняется `PATCH .../photos/order` — первое имя становится главным.
- **Атомарность:** все изменения `images` — это `UpdateItem` с `ConditionExpression` (лимит, наличие элемента, совпадение состава), без read-modify-write всей карточки. Если запись в БД не удалась после сохранения файлов, только что созданные файлы удаляются (сирот не остаётся).
- **Удаление и списание:** `DELETE /api/v1/products/{sku}` и `POST /api/v1/products/{sku}/write-off` сначала меняют DynamoDB, затем удаляют только файлы внутри `media/products/{sku}/` (без `shutil.rmtree`). **Папка SKU остаётся на диске пустой** — при повторном создании товара с тем же SKU она переиспользуется. Ошибки удаления отдельных файлов логируются и не роняют запрос.
- **Списание:** статус `WRITTEN_OFF` (+ `write_off_reason`, `write_off_at` в ISO 8601 UTC). Списанный товар не попадает в `/api/v1/catalog`, но виден в `/api/v1/admin/products` (в том числе с фильтром `?status=WRITTEN_OFF`). Повторное списание или списание проданного товара — `409`.
- **Отдача файлов:** `StaticFiles` на `/media` (read-only), URL фото — `/media/products/{sku}/{filename}`. Без листинга каталогов.
- **`PUT` и фото:** `PUT /api/v1/products/{sku}` игнорирует поле `images` из тела и сохраняет текущий список; фото меняются только через `/photos` (так же `POST /api/v1/products` создаёт товар с пустым `images`).

Посмотреть файлы в работающем контейнере:

```powershell
docker compose exec api ls -la media/products
docker compose exec api ls -la media/products/2612-CLB-0001
```

Проверить любой файл в браузере или curl: `http://localhost:8000/media/products/2612-CLB-0001/<filename>`.

### Очистка файлов-сирот

Если файл на диске не упоминается ни в одном `images` товара (например, после ручных экспериментов), его можно найти и удалить скриптом:

```powershell
docker compose exec api python scripts/cleanup_photos.py --dry-run   # только показать
docker compose exec api python scripts/cleanup_photos.py             # удалить сирот
```

Скрипт не трогает пустые папки и не меняет записи в DynamoDB; ссылки в БД без файла на диске только выводятся в отчёт (количество `missing_files`). `--dry-run` ничего не удаляет.

### Резервное копирование

Фото лежат в именованном томе `media_data` (`/app/media` в контейнере `api`). Том переживает `docker compose down` / `docker compose up` **без `-v`**. Полный сброс с `docker compose down -v` удаляет и базу, и фото. Для резервной копии можно скопировать файлы из контейнера:

```powershell
docker compose cp api:/app/media ./media-backup
```

### Переменные окружения для фото

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `MEDIA_ROOT` | `media` | Корень медиафайлов; фото — в `{MEDIA_ROOT}/products/{sku}/` (в compose: `/app/media`) |
| `MAX_PHOTOS_PER_PRODUCT` | `10` | Максимум фото на товар |
| `MAX_PHOTO_SIZE_MB` | `10` | Максимальный размер одного файла, МБ |

---

## 9. Переменные окружения

Файл `.env.example` можно скопировать в `.env` для локального запуска без Docker. В `docker-compose.yml` нужные значения уже прописаны.

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `DYNAMODB_ENDPOINT_URL` | пусто | URL DynamoDB Local (в compose: `http://dynamodb:8000`, локально: `http://localhost:8001`). Пусто → реальный AWS |
| `AWS_REGION` | `us-east-1` | Регион |
| `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` | `local` / `local` | Для DynamoDB Local — любые непустые строки; для AWS — настоящие ключи |
| `PRODUCTS_TABLE` | `colibri_products` | Имя таблицы товаров |
| `SHIFTS_TABLE` | `colibri_shifts` | Имя таблицы смен |
| `MEDIA_ROOT` | `media` | Корень фото (в compose: `/app/media`) |
| `MAX_PHOTOS_PER_PRODUCT` | `10` | Лимит фото на товар |
| `MAX_PHOTO_SIZE_MB` | `10` | Лимит размера файла, МБ |

В `docker-compose.yml`:

- DynamoDB Local доступна с хоста на <http://localhost:8001>;
- API — на <http://localhost:8000>, внутри сети Docker ходит в DynamoDB по `http://dynamodb:8000`;
- том `dynamodb_data` хранит данные между перезапусками;
- том `media_data` (`/app/media`) хранит загруженные фотографии товаров.

---

## 10. Запуск без Docker (для разработки)

Понадобится Python 3.11+.

```powershell
# 1. Виртуальное окружение и зависимости
python -m venv .venv
.\.venv\Scripts\Activate.ps1        # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt

# 2. Настройки
Copy-Item .env.example .env         # macOS/Linux: cp .env.example .env

# 3. Запустить DynamoDB Local (нужен Java) — например, в отдельном терминале:
docker run -d --name colibri-dynamodb -p 8001:8000 amazon/dynamodb-local:latest -jar DynamoDBLocal.jar -sharedDb -inMemory

# 4. Создать таблицы и демо-смены (демо-товары создаются через POST /api/v1/products или интерфейс приёма)
python scripts/create_tables.py
python scripts/seed_data.py

# 5. Запустить API
uvicorn app.main:app --reload --port 8000
```

После этого откройте <http://localhost:8000/docs> или <http://localhost:8000/>.

Скрипты можно запускать повторно: `create_tables.py` не пересоздаёт существующие таблицы, `seed_data.py` удаляет старые демо-товары и создаёт демо-смены (если таблица пуста через `--if-empty`). Запись `python scripts/seed_data.py --if-empty` не трогает непустые таблицы (именно этот режим используется при старте контейнера). Для очистки старых фото используйте `python scripts/cleanup_photos.py [--dry-run]`, который работает с файлами в папке `uploads/` и оставляет пустые папки SKU.

Для работы с **реальным AWS** уберите `DYNAMODB_ENDPOINT_URL` из `.env`, укажите настоящие `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_REGION` и права на `dynamodb:CreateTable/DescribeTable/PutItem/GetItem/UpdateItem/Query/Scan`. Таблицы создаются тем же `scripts/create_tables.py`.

---

## 11. Витрина `index.html`: что изменилось

- Удалены захардкоженные массивы товаров и продаж (`seed()` больше не создаёт товары; ключ локального хранилища поднят до `colibri_demo_v4`, чтобы старые кеши не мешали).
- Добавлена функция `fetchCatalog(filters)` → `GET {API_BASE}/api/v1/catalog` с параметрами `brand`, `size`, `location`, `price_range`.
- `loadCatalog()` загружает полную витрину (для фасетов, счётчика, hero-блоков) и выборку с серверными фильтрами при изменении бренда/размера/магазина/цены. Поиск, категории и сортировка применяются на клиенте.
- Состояния витрины: **skeleton** при первой загрузке, **пусто** («Витрина пока пуста» или «Ничего не нашлось» + сброс фильтров), **ошибка** (сообщение + кнопка «Повторить» + всплывающий тост).
- Карточки, CSS и SVG-иллюстрации сохранены; товары из API маппятся в прежнюю структуру (`old_price` → старая цена и бейдж скидки, `hue`/`pattern`/`product_type` → иллюстрация, `condition: USED/DEFECT` → «Есть нюансы», `categories` → чипы категорий, `created_at` → сортировка «новинки»).
- `API_BASE` по умолчанию: `http://localhost:8000`, если страница открыта не с порта `8000`; если `index.html` отдаётся самим API (`http://localhost:8000/`), запросы идут на тот же origin. Можно переопределить вручную, добавив до основного скрипта:
  ```html
  <script>window.COLIBRI_API_BASE = 'https://ваш-домен-api';</script>
  ```
- Служебные демо-разделы (PIN-вход, касса, брони, перемещения, отчёты, смены) оставлены для демонстрации интерфейса. При загрузке страница дополнительно запрашивает `GET /api/v1/admin/products` с `X-Seller-ID`, чтобы в них отображались товары из DynamoDB (включая черновики и закупочные цены для роли собственника).

---

### Фото товаров

Фотографии хранятся в папке `uploads/` рядом с `index.html`. Структура:
- `uploads/{sku}/{filename}` — файлы лежат локально, видны в Проводнике
- Лимит: по 10 фото на товар (MAX_PHOTOS_PER_PRODUCT=10)
- Максимальный размер: 10 МБ (MAX_PHOTO_SIZE_MB=10)
- При удалении/списании товара **папка SKU остаётся пустой** (не используется shutil.rmtree)
- Docker `compose down -v` не удаляет папку uploads/ — для очистки используйте скрипт `scripts/cleanup_photos.py --dry-run` или ручное удаление в Проводнике
- Старые фото из `media/products/` можно перенести через `python scripts/migrate_media_to_uploads.py`

Загрузка фото:
- URL отображаются как `/uploads/{sku}/{filename}` (StaticFiles раздача, read-only)
- При загрузке через API файлы сохраняются с серверными именами `{NN}-{uuid4.hex[:8]}.{ext}`, оригинальное имя клиента не используется
- EXIF-ориентация применяется, все метаданные EXIF/GPS вырезаются для безопасности
- Приёмка, редактирование карточки и публикация сохраняются в API: «Принять и создать карточку» отправляет `POST /api/v1/products` (у собственника товар сразу получает `AVAILABLE` и появляется на витрине, у продавца — `DRAFT` и ждёт одобрения), «Одобрить и опубликовать» / «Опубликовать» / «Не публиковать» / «Вернуть на сайт» и групповые операции отправляют `PUT /api/v1/products/{sku}`, «Удалить черновик» — `DELETE /api/v1/products/{sku}`. После каждого изменения витрина и админский список перечитываются из API.
- Приёмка партии из нескольких одинаковых вещей создаёт экземпляры с последовательными номерами `YYMM-BRAND-XXXX` (без суффиксов), чтобы SKU соответствовал формату API.
- **Фотографии на витрине:** карточка показывает `images[0]` (относительный `/uploads/{sku}/{filename}` подставляется с `API_BASE`), а если фото нет — прежнюю SVG-иллюстрацию. Клик по карточке открывает карточку товара с галереей всех фото: большое изображение, стрелки ‹ ›, счётчик и миниатюры.
- **Фото в приёмке:** можно выбрать несколько файлов сразу или перетащить их в зону загрузки (drag-and-drop), увидеть превью, убрать лишние и выбрать главное (первое). Файлы проверяются на тип/размер на клиенте и загружаются на сервер через `POST /api/v1/products/{sku}/photos` (multipart, поле `files`) сразу после создания карточки; во время загрузки кнопка показывает индикатор. Ошибки API показываются тостом.
- **Фото в карточке товара (drawer):** блок фото с главным снимком, сеткой миниатюр, кнопками «Главная» (`PATCH .../photos/order`, первое фото становится главным) и удаления фото (`DELETE .../photos/{filename}`), а также зона drag-and-drop/выбора нескольких файлов с превью и кнопкой «Загрузить выбранные». После операций карточка и витрина перечитываются из API.
- **Удаление и списание из карточки:** кнопка «Удалить товар» (подтверждение → `DELETE /api/v1/products/{sku}`, ответ 200) и «Списать» (подтверждение + выбор причины и комментарий → `POST /api/v1/products/{sku}/write-off`); после успеха карточка закрывается/обновляется, витрина и админский список перечитываются. Списанный товар помечается статусом «Списан» и скрыт с витрины.
- `POST`/`PUT` карточки больше не передают `images` в JSON-теле: фото управляются только фото-эндпоинтами (сервер игнорирует `images` в `PUT`).
- Демо-PIN сотрудников видны в окне входа («Демо-доступы стенда»). В сиде смены используют продавцов `u_anna`, `u_marta`, `u_igor`.

CORS на бэкенде разрешает `file://` (Origin `null`), `localhost`/`127.0.0.1` на любом порту и любые источники для MVP; `allow_credentials=False`.

---

## 12. Тесты

Тесты используют `pytest`, `httpx`/`TestClient`, `moto` (полная эмуляция DynamoDB в памяти) и `Pillow`; реальный AWS и Docker для них не нужны. Фото пишутся в изолированный `tmp_path` (`MEDIA_ROOT` подменяется фикстурой `media_root`).

```powershell
pip install -r requirements.txt
pytest
```

30 тестов покрывают:

- создание товара, сериализацию `Decimal` числами, `Location`-заголовок;
- удаление товара через `DELETE` (200, исчезновение из витрины и админки, 404/422);
- принудительный `DRAFT` для ИИ-черновиков и их отсутствие в публичной витрине;
- валидацию SKU (формат, месяц, будущий месяц) и RFC 7807 для `422`/`409`/`404`/`413`/`415`;
- полную замену карточки через `PUT` (с сохранением `created_at`; `images` из тела игнорируется);
- подтверждение через `ConditionExpression` и конфликты при повторном/некорректном подтверждении;
- публичную витрину: только `AVAILABLE` + не ИИ, без `price_in`, все фильтры и комбинации, ошибки диапазона/локации;
- админский список: все статусы и `price_in`;
- **фото товаров:** загрузка создаёт папку `media/products/{sku}/` и файлы `{NN}-{uuid}.{ext}`; повторная загрузка докладывает в ту же папку, не затирая старые; 11-е фото → `409`; файл > 10 МБ → `413`; `.exe`/`.txt`/GIF под видом изображения → `415`; `../etc` и битый SKU → `422`; EXIF-ориентация применяется, EXIF/GPS вырезаются (проверка Pillow); удаление одного фото синхронизирует `images` и идемпотентно при пропавшем файле; `PATCH .../order` меняет порядок/главное фото и отклоняет несовпадающий состав; `PUT` не перезаписывает `images`; `/media/...` отдаёт файл с кодом 200; при ошибке записи в БД новые файлы удаляются (компенсация, сирот нет);
- **удаление товара:** запись исчезает, файлы удалены, папка SKU существует и пуста;
- **списание:** статус `WRITTEN_OFF` + причина/время, товар не в каталоге, но в админке, файлы удалены, папка пуста, повторное списание и списание проданного → `409`;
- **очистка сирот:** `cleanup_photos(dry_run=True/False)` находит/удаляет лишние файлы, не трогая валидные и пустые папки, и сообщает о ссылках в БД без файла;
- открытие смены (соло/с напарником), идемпотентность, запрет второй активной смены, повторное открытие после закрытия;
- закрытие смены, снимок суммы, повторное закрытие, 404 при отсутствии активной смены;
- историю: фильтр по продавцу, диапазон дат, пагинацию и некорректные параметры;
- сид-данные: 3 тестовые смены (включая открытую `SPLIT_50_50`), зачистка старых демо-товаров, `--if-empty`;
- наличие `/docs` и `/openapi.json`, корневую отдачу `index.html`. Демо-товары нужно создавать вручную через API или интерфейс приёмки.

---

## 13. Частые проблемы

| Симптом | Решение |
|---|---|
| `docker: command not found` / `не является внутренней или внешней командой` | Установите и запустите Docker Desktop, перезапустите терминал |
| Порт `8000` или `8001` занят | Закройте программу на этом порту или измените левую часть в `ports:` в `docker-compose.yml` (например, `"8010:8000"`); тогда для `index.html` через `file://` задайте `window.COLIBRI_API_BASE='http://localhost:8010'` |
| Витрина пишет «Не удалось загрузить витрину» | Проверьте, что контейнеры запущены (`docker compose ps`) и <http://localhost:8000/health> отвечает; нажмите «Повторить» |
| Витрина пуста | Это нормальное поведение для чистого проекта — демо-товаров больше не создаются автоматически. Запустите контейнеры: `docker compose up --build`, затем вручную добавьте товар через **Swagger** (`POST /api/v1/products`) или через интерфейс «Приёмка» в витрине (`index.html`). После этого товар сразу появится на витрине (собственник) или в черновике (продавец). |
| Фото не отображаются (битая картинка) | Проверьте, что товар не списан и файл существует: `docker compose exec api ls -la uploads/<SKU>`; URL фото должен начинаться с `/uploads/<SKU>/`. Если `index.html` открыт не с порта 8000, `API_BASE` должен указывать на API (см. `window.COLIBRI_API_BASE`); при очистке базы используйте cleanup_photos.py для удаления старых фото |
| `413` при загрузке фото | Файл больше `MAX_PHOTO_SIZE_MB` (10 МБ) — сожмите изображение |
| `415` при загрузке фото | Файл не является настоящим JPEG/PNG/WebP (расширение и `Content-Type` не важны, проверка идёт через Pillow) |
| `409` при загрузке фото | У товара уже 10 фото (`MAX_PHOTOS_PER_PRODUCT`) — удалите лишние |
| `409` при списании | Товар уже в статусе `WRITTEN_OFF` или `SOLD` — повторное списание запрещено |
| Нужно пересоздать тестовые смены | `docker compose down -v` (удалит и базу), затем `docker compose up --build`. Демо-смены создаются автоматически при запуске контейнера. Для создания товаров используйте Swagger (`POST /api/v1/products`) или интерфейс «Приёмка» в витрине
| Изменили код, а контейнер работает по-старому | Пересоберите: `docker compose up --build` |
| `422` при создании товара с SKU | Проверьте шаблон `YYMM-BRAND-XXXX`, заглавные буквы бренда и что месяц не в будущем (по UTC) |
