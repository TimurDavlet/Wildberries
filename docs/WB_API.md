# WB API: рабочий контракт и ограничения

Дата подготовки: 2026-12-09. Перед записью в учебную среду проверить фактические ответы; адреса учебной среды отличаются от production.

Официальные источники:

- [Item Management / Listings](https://dev.wildberries.ru/docs/openapi/item-management)
- [FBS / Seller warehouses and inventory](https://dev.wildberries.ru/docs/openapi/orders-fbs)

## Авторизация

Официальная схема — `HeaderApiKey`: токен передаётся в заголовке `Authorization` без помещения в query string. Не добавлять `Bearer`, если учебный WB этого не требует. Проверить read-only запросом. Любые логи заголовков проходят redaction.

## 1. Склады — read-only

```http
GET {WB_MARKETPLACE_API_URL}/api/v3/warehouses
Authorization: <token>
```

Ожидаемый ответ — массив складов, у каждого есть `id` и `name`. Ничего не создавать и не изменять. При нескольких складах автоматический выбор запрещён.

## 2. Карточки и баркоды — read-only

```http
POST {WB_CONTENT_API_URL}/content/v2/get/cards/list
Authorization: <token>
Content-Type: application/json

{
  "settings": {
    "sort": {"ascending": true},
    "filter": {"withPhoto": -1},
    "cursor": {"limit": 100}
  }
}
```

Пагинация:

1. Взять `cursor.updatedAt` и `cursor.nmID` из ответа.
2. Добавить их вместе с `limit` в следующий запрос.
3. Повторять, пока `cursor.total` не станет меньше `limit` либо страница не окажется пустой.
4. Защититься от повторяющегося cursor, чтобы ошибка API не вызвала бесконечный цикл.

Отображение строится из каждой карточки:

```text
cards[].sizes[].skus[]  -> barcode из CSV
cards[].sizes[].chrtID  -> chrtId для обновления остатка
```

Баркоды хранить строками, `chrtID` — целым. Не путать `nmID`, `imtID`, `chrtID` и SKU/barcode.

## 3. Обновление одного остатка — единственная write-операция

```http
PUT {WB_MARKETPLACE_API_URL}/api/v3/stocks/{warehouseId}
Authorization: <token>
Content-Type: application/json

{"stocks": [{"chrtId": 12345678, "amount": 11}]}
```

В массиве всегда ровно один элемент, хотя API допускает пакеты. Ожидаемый успех — 204 без тела. Не использовать `DELETE /api/v3/stocks/{warehouseId}`: удаление остатков необратимо и не требуется для обнуления.

## 4. Лимиты

В актуальной официальной документации для inventory указано:

- 300 запросов/минуту;
- минимальный интервал 200 мс;
- burst 20;
- один 4XX может учитываться как 10 запросов;
- в Sandbox — максимум 1 запрос/секунду на все Marketplace-методы.

Для Content listings отдельно указаны 80 запросов/минуту, интервал 750 мс и Sandbox-ограничение 1 запрос/секунду.

Следствие: 3000 отдельных PUT занимают не менее примерно 10 минут при production-лимите 300/мин и около 50 минут при 1 запросе/секунду, без учёта ошибок. Требование «3000 товаров каждую минуту с недопустимой задержкой» технически несовместимо с этими лимитами. Это надо показать заказчику и в статусе, не пытаться обойти лимиты параллельными соединениями.

Для учебной среды `essentq.ru` фактический лимит может отличаться. Начальный настраиваемый интервал — 1 секунда; менять только после подтверждения.

## 5. Ошибки

Обрабатывать и полностью логировать:

- 400/401/402/403/404/409/422/429;
- 5xx;
- network connect/read/write errors;
- timeout;
- невалидный JSON там, где JSON ожидается;
- HTTP 200 с `error=true`;
- неожиданный успех без требуемых полей в read-ответах.

`Retry-After` может быть числом секунд или HTTP-date. Учебный WB также возвращает `x-ratelimit-retry` при 429; используется максимальная из указанных задержек. HTTP 429 создаёт общую паузу для всех новых и уже ожидающих запросов, чтобы не продлевать `banned for repeated 429`. Для остальных ошибок — capped exponential backoff + jitter. Все повторы выполняются через общий rate limiter.

## 6. Пример sanitized лога

```json
{
  "event": "wb_http_response",
  "run_id": "01J...",
  "barcode": "TEST_BARCODE_1",
  "chrt_id": 1001,
  "attempt": 2,
  "request": {
    "method": "PUT",
    "url": "https://marketplace-api.essentq.ru/api/v3/stocks/123",
    "headers": {"Authorization": "<redacted>", "Content-Type": "application/json"},
    "body": {"stocks": [{"chrtId": 1001, "amount": 5}]}
  },
  "response": {
    "status": 204,
    "headers": {},
    "body": "<empty body>"
  },
  "duration_ms": 135
}
```

## Read-only проверка учебной среды 2026-12-09

Выполнены только `GET /api/v3/warehouses` и постраничный `POST /content/v2/get/cards/list`; PUT и другие write-методы не вызывались.

- Склады: `402043` («Основной склад»), `555644` («Склад Химки»). Заказчик выбрал `WB_WAREHOUSE_ID=402043`; это не является разрешением на PUT.
- Прочитано 602 карточки; построено 3034 однозначных отображения баркодов для 3004 уникальных `chrtID`.
- Структуры ответов, пагинация и связь `skus`/`chrtID` соответствуют этому документу. Противоречивых баркодов в каталоге не найдено.
