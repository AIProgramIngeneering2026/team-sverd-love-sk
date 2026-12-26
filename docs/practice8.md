# Практика 8 — анализ Job с решением оператора

## Реализация

| Пункт | Артефакты и проверка |
|---|---|
| 8.1 План | [practice8-plan.md](practice8-plan.md) — отдельный коммит до изменений кода |
| 8.2 Контракт | [analysis-contract.md](analysis-contract.md), [OpenAPI](../bookscout-core/api/openapi.json) |
| 8.3 Mock и валидация | [mock_analysis.py](../bookscout-core/bookscout/tools/mock_analysis.py), [analysis.py](../bookscout-core/bookscout/core/analysis.py) |
| 8.4 Хранение | [proposal_repository.py](../bookscout-core/bookscout/proposal_repository.py), [PostgreSQL 0002](../bookscout-core/bookscout/postgres_migrations/0002_job_proposals.sql), [SQLite 0002](../bookscout-core/bookscout/migrations/0002_job_proposals.sql), [tests](../bookscout-core/tests/test_analysis.py) |
| 8.5 Повторы, конкуренция и отказы | [test_analysis.py](../bookscout-core/tests/test_analysis.py) — SQLite, PostgreSQL и in-memory |
| 8.6 Журнал и запуск | [observability.py](../bookscout-core/bookscout/core/observability.py), [README](../README.md), [демо](../scripts/verify-analysis.sh), [CI](../.github/workflows/tests.yml) |

## Автотесты

| Сценарий | Проверка |
|---|---|
| Успех и отказ каталога | test_analysis_terminal_job_preserves_outcome: accept/reject, прежние статус, результат, ошибка и история; каталог вызван один раз |
| Незавершённый или неизвестный Job | test_analysis_unknown_or_running_job_rejected_before_agent: 409/404, mock не вызван |
| Доступ | test_analysis_access_without_token_rejected: 401 на новые операции |
| Две одновременные попытки анализа | test_analysis_concurrent_requests_return_same_proposal: барьер, разные кандидаты, один ID и одинаковый сохранённый ответ |
| Потеря ответа PUT | test_decision_identical_replay_returns_original_and_changes_conflict: повтор возвращает то же время и комментарий; изменение любого поля — 409 |
| Противоположные решения | test_decision_concurrent_opposites_only_one_wins: 200 и 409, при чтении виден победитель |
| Отказ Tool или некорректный ответ | test_analysis_invalid_response_rejected_and_retry_allowed: 15 вариантов, нет записи, корректный повтор возможен |
| Попытка auto-confirm | тот же параметризованный тест с auto_confirm; также job_state; 502 schema |
| Миграция и перезапуск | test_migration_previous_schema_preserves_old_client_and_decision, test_postgres_migration_over_http_survives_process_restart; test_transfer_and_postgres проверяет также перенос предложения SQLite → PG |
| Журнал | test_analysis_logs_correlate_and_redact: разные correlation ID, общие идентификаторы, отказ, искусственные секреты отсутствуют |

Команда из корня с отдельной PostgreSQL:
```bash
python -m pytest -q --cov=bookscout --cov-branch --cov-report=term-missing --cov-fail-under=80
```

Фактический локальный прогон выполнен на Python 3.12.16 и PostgreSQL 16.2
(встроенные серверные бинарники pgserver, TCP loopback, временная БД).
pgserver не нужен проекту: в CI и README используется PostgreSQL 17.
Без LLM и персональных ключей. С включённым выводом `-s`:

```text
Required test coverage of 80% reached. Total coverage: 86.03%
128 passed, 2 warnings in 13.25s
```

Две предупреждения зависимостей pytest/Starlette не являются падением.
GitHub Actions в командном репозитории после публикации PR необходимо
проверить отдельно; локальный прогон не выдаётся за результат CI.

## Миграция

Тесты применили только миграцию 0001, создали завершённый Job с
демонстрационным каталогом, записали прежние HTTP-ответы GET state и result,
применили 0002, убедились в отсутствии совета, создали предложение,
приняли его и вновь создали приложение. Проверено на SQLite и PostgreSQL.
Дополнительно тест `test_postgres_migration_over_http_survives_process_restart`
запустил три отдельных HTTP-процесса: до миграции, после миграции и после
перезапуска; старый клиент использовал неизменные GET endpoints.
До обновления использована прежняя схема БД, не отдельный checkout старого
сервера; структура прежних OpenAPI paths и schemas дополнительно сравнена
с исходным файлом практики 7 — совпадает.

```bash
python -m pytest -q -s bookscout-core/tests/test_analysis.py -k migration
```

Фрагменты фактических результатов (тестовые UUID, UTC):
```json
{"backend": "sqlite", "job_id": "1e8c3bf8-17b3-41b0-a478-5f328147f740", "proposal_id": "1243a66b-5a75-4dff-be7d-f54d2508b04f", "before_state": "SUCCEEDED", "old_response_unchanged": true, "before_analysis": null, "after_restart": "accepted", "decided_at": "2026-12-26T07:18:32.447244+00:00", "catalog_calls": 1}
{"backend": "postgres", "job_id": "1beafd9f-bd24-41b2-9d46-3fa4c229f2bc", "proposal_id": "80c3734a-5620-4318-b41c-25fc86d04600", "before_state": "SUCCEEDED", "old_response_unchanged": true, "before_analysis": null, "after_restart": "accepted", "decided_at": "2026-12-26T07:18:32.953001+00:00", "catalog_calls": 1}
{"check": "postgres_real_http_restart", "job_id": "b5779393-0afd-4237-8c9c-6b6ebefa0775", "proposal_id": "d07da435-f70d-4477-92ad-b7b97af30f68", "before_analysis": null, "old_response_unchanged": true, "decision": "accept", "same_decision_time": true, "decided_at": "2026-12-26T07:18:35.121134+00:00"}
```

Дополнительная локальная проверка использовала именно исходный код практики 7
(архив базового коммита до плана) и реальный PostgreSQL: миграция старым
модулем, POST и GET через старый HTTP-процесс, остановка, миграция новым
модулем, запуск и перезапуск нового процесса. Воспроизвести эквивалент
на новой схеме тестов можно командой выше. Результат фактического обновления:

```json
{"check": "actual_practice7_to_practice8", "job_id": "43485601-acac-4da4-8edb-0f0be834df44", "proposal_id": "dc6a9d83-824c-4a8d-bd16-01904a79d9ea", "old_result_unchanged": true, "analysis_before": null, "decision_after_restart": "accept", "decided_at": "2026-12-26T07:21:32.200077+00:00", "same_decision_on_replay": true}
```

Также запущен `bash scripts/verify-analysis.sh` на новом реальном HTTP API:
```text
{"status":"ready"}
OK: decision replay and original Job unchanged
```

Состояния, результат и ошибка Job не изменились; отдельная проверка счётчика
каталога показывает один исходный вызов. Сохранены комментарий и первое время,
повтор идентичного PUT после перезапуска не меняет их.

## Наблюдаемость

```bash
python -m pytest -q -s bookscout-core/tests/test_analysis.py -k logs_correlate
```

Безопасный фрагмент фактического журнала:
```json
{"time": "2026-12-26T07:18:33.162750+00:00", "level": "WARNING", "event": "analysis.rejected", "correlation_id": "705c0a6f-b92e-4e04-a467-e60266ed3fe4", "job_id": "52c33fc8-c982-41fd-ab29-ce4aa684c186", "proposal_id": null, "rule": "schema", "operation": "books.search", "outcome": null, "error_code": "agent_response_invalid", "status": null}
{"time": "2026-12-26T07:18:33.168846+00:00", "level": "INFO", "event": "analysis.completed", "correlation_id": "fc83a4e1-75ea-4a6d-9687-7c4ff8fb2af7", "job_id": "52c33fc8-c982-41fd-ab29-ce4aa684c186", "proposal_id": "cdfcf0b3-4ee6-4d5e-9261-7e927038f7ed", "rule": null, "operation": "books.search", "outcome": "pending", "error_code": null, "status": null}
{"time": "2026-12-26T07:18:33.173847+00:00", "level": "INFO", "event": "decision.completed", "correlation_id": "06d58eb2-5da8-4e84-908d-4e5b84ca199f", "job_id": "52c33fc8-c982-41fd-ab29-ce4aa684c186", "proposal_id": "cdfcf0b3-4ee6-4d5e-9261-7e927038f7ed", "rule": null, "operation": "books.search", "outcome": "accepted", "error_code": null, "status": null}
```

Подтверждённые факты: первый запрос отклонён валидатором (schema), следующий
успешно сохранил pending, отдельный запрос зафиксировал accepted. Correlation ID
различны, job_id совпадает, у успешного анализа и решения одинаков proposal_id.
Искусственный секрет из токена, результата и комментария, ISBN, ответы Tool и
комментарии оператора в журнал не передаются.

Из журнала нельзя заключить, что оператор фактически выполнил рекомендацию,
или что рекомендация дала полезный результат. Для проверки нужны данные
ручной проверки. Код приложения не исполняет предложенные действия и не
повторяет Job. По сообщению schema нельзя восстановить отклонённое содержимое;
для диагностики следует воспроизвести ответ на синтетических данных.

## Решения и ограничения

- Один локальный операторский принципал (как в практике 7); отдельные аккаунты
  и разграничение ролей не реализованы.
- Mock — доверенный локальный код, не sandbox для произвольных плагинов.
  Проверяется смысл evidence в части фактического совпадения с контекстом;
  свободный текст reason не доказывает полезность совета.
- Потеря ответа моделируется повтором PUT; два конкурентных анализа могут
  вызвать mock дважды до фиксации единственной записи. Поисковая операция
  не запускается ни разу при анализе/решении.
- Для сохранения отдельного планового коммита примените два Git-патча по
  порядку или отдельно закоммитьте план перед переносом реализации.
  При squash merge в main промежуточный коммит будет виден в PR, но не
  в истории main; если требуется именно история main, согласуйте исключение
  из соглашения о squash merge.
