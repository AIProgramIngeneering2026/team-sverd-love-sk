# Практика 6 — внешняя интеграция BookScout

## 6.1–6.2. Адаптер и контракт

Операция `books.search` → `ResolveBookTool` → `OpenLibraryAdapter` → GET `/search.json?isbn=...`.
Адрес задаётся `BOOKSCOUT_CATALOG_URL`, по умолчанию `https://openlibrary.org`.
Ожидается HTTP 200 и Content-Type application/json (параметры допустимы).
Тело должно быть объектом с массивом docs, каждая запись — объект с непустым строковым title.
Первый результат поиска по ISBN используется для названия издания. Пустой список — BOOK_NOT_FOUND / HTTP 404.
Нарушение контракта — STORE_RESPONSE_INVALID / HTTP 502, Job FAILED.
Тесты проверяют читаемое JSON-тело при неправильном статусе или заголовке.

## 6.3. Регрессия

```gherkin
Feature: Проверка данных каталога
  Scenario: Пустое название книги
    Given fake возвращает HTTP 200 и Content-Type application/json
    And title в первой записи состоит из пробелов
    When клиент вызывает POST /jobs с операцией books.search
    Then API возвращает HTTP 502 и store_response_invalid
    And Job сохранена в состоянии FAILED
    And повторного запроса нет
```

Временно удалено только условие `or not doc['title'].strip()` в `_decode`.
Запущен `python -m pytest -q bookscout-core/tests/test_open_library_contract.py -k project_blank_title_regression`.
До исправления: 201 вместо 502, 1 failed. После восстановления: 1 passed.
Фактические логи: `regression-before.txt`, `regression-after.txt`.

## 6.4. Ограничение ожидания

Таймаут попытки 1 с, общий бюджет каталога 3 с, дополнительно ограниченный оставшимся deadline Job.
`asyncio.timeout` охватывает HTTP-запрос и общий цикл с задержками. Это кооперативный таймаут,
не жёсткий предел для синхронного разбора произвольно большого JSON или всей HTTP-операции BookScout.
При исчерпании бюджета — STORE_TIMEOUT / HTTP 504. Job FAILED, поскольку текущая диаграмма
не разрешает RESOLVING_BOOK → TIMED_OUT. Существующая машина состояний сохранена.

## 6.5. Повторы

До трёх попыток, задержка 100 мс; повторы при транспортных ошибках, таймаутах, HTTP 502/503/504.
При исчерпании попыток временного HTTP-сбоя — STORE_UNAVAILABLE / 503.
Другие статусы, нарушение заголовков и ошибочные данные не повторяются.
GET не имеет побочных эффектов. Тесты проверяют 503 → 200 и постоянный 400 без повтора.

## 6.6. Fake и CI

ThreadingHTTPServer на свободном локальном порту; управляемые ответы, задержки и журнал запросов.
Новые тесты используют настоящий HTTP, а проектные проверки — также FastAPI и SQLite.
Старые тесты явно выбирают демонстрационный каталог через fixture. Внешняя сеть и ключи не нужны.
Из корня: `python -m pytest -q bookscout-core/tests/test_open_library_contract.py`.
Существующий workflow tests.yml запускает все тесты с порогом 80%; менять его не нужно.

## Результаты и ограничения

До изменений 70 passed; после 89 passed, покрытие 82.38%, Python 3.13.5.
Полный лог `practice6-tests.txt`. CI на GitHub (Python 3.14) не запускался здесь.
При полном прогоне были два ResourceWarning о незакрытых SQLite-соединениях.
Реальный Open Library не проверялся; цены демонстрационные; операция проекта пока только ISBN.
Адаптер также поддерживает поиск по title, но публичный workflow не расширялся.
