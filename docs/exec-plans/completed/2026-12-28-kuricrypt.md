# 2026-12-28-kuricrypt: криптобэкенд kurigram — kuricrypt вместо TgCrypto

## Контекст
- После обновления kurigram до 2.2.28 (предыдущий план) форк выбирает криптобэкенд в порядке `kuricrypt` → `tgcrypto` (`pyrogram/crypto/aes.py`); его «fast»-экстра теперь приносит именно `kuricrypt`. У нас стоял TgCrypto 1.2.5 (2022): при сборке образа компилируется из sdist C-компилятором. Владелец решил попробовать Rust-бэкенд.
- `kuricrypt` 0.1.2 (LGPLv3, как и TgCrypto): готовые wheel под cp310–cp315, в том числе `cp312 manylinux_2_28 x86_64` (образ — `python:3.12-slim`, glibc 2.36) и `cp314 manylinux` (локальный `.venv`), то есть Rust-тулчейн при сборке не нужен.

## Область изменений
- `pyproject.toml` — `tgcrypto>=1.2.5` → `kuricrypt>=0.1.2`.
- `uv.lock` — `uv lock`: добавлен `kuricrypt 0.1.2`, убран `tgcrypto 1.2.5`; `uv sync` локального `.venv` (не в репозитории).
- Не менять: код — библиотека сама выбирает бэкенд; Dockerfile — wheel ставится без сборки.

## План изменений
1. [x] Шаг 1 — `pyproject.toml`: замена строки зависимости; `uv lock`, `uv sync`; в локе меняются только `kuricrypt` и `tgcrypto`.
2. [x] Шаг 2 — проверки: бэкенд в работе — `kuricrypt`; `just lint`, `just types`, `just test`.
3. [x] Шаг 3 — живая проверка той же read-only сессией основного бота, что и в плане kurigram-upgrade (участники двух групп, чтение сообщения USDM по id, чтение по ссылке, несуществующий id, `is_running` до/после): вывод должен совпасть с прежним — подключение к DC идёт через AES-IGE бэкенда.
4. [x] Шаг 4 — сборка образа `docker build` локально: зависимость ставится wheel-ом под cp312 без компиляции, образ собирается.
5. [x] Шаг 5 — Все пункты `[x]`, «Верификация» зелёная локально → перенести план в `docs/exec-plans/completed/` тем же коммитом, что и зависимости (AGENTS.md «Commit Gate»). Push не делать — запушит владелец.

## Риски и открытые вопросы
- kuricrypt 0.1.x — молодой пакет (первый релиз 2026); при проблемах с MTProto-соединением возврат к TgCrypto — одна строка в `pyproject.toml` и `uv lock`.
- Для платформ без своего wheel (не многиеlinux/musllinux, macOS, Windows) sdist потребует Rust; для образов проекта (linux x86_64/aarch64, cp312) wheel есть.

## Заметки по реализации
- Зависимость названа явно (`kuricrypt>=0.1.2`), а не через `kurigram[fast]`: экстра дополнительно приносит `uvloop>=0.21.0`, который в проекте уже есть, а выбор бэкенда библиотека делает сама.
- Живая проверка — тот же read-only скрипт, что и в плане kurigram-upgrade (сессия основного бота `@myMTLbot`): вывод совпал с прежним, строка версии показывает `crypto: kuricrypt`; шифрование запросов MTProto (AES-IGE/CTR) идёт через новый бэкенд.
- Сборка образа локально (`docker build`, тег `skynet:kuricrypt-check`, удалён): `uv sync --frozen --no-dev` взял wheel `kuricrypt==0.1.2` без компиляции (85 пакетов за 85 мс); внутри образа python 3.12.15, kurigram 2.2.28, бэкенд `kuricrypt`, импорты проекта и создание клиента работают.

## Верификация
- `git diff --stat uv.lock pyproject.toml`: только `kuricrypt` добавлен, `tgcrypto` убран.
- `just lint` — ruff без замечаний; `just types` — pyright, 0 errors; `just test` — полный набор зелёный (не меньше 1553 passed, 1 skipped).
- Живое чтение (шаг 3): тот же вывод, что на TgCrypto.
- `docker build` (шаг 4): образ собирается, `uv sync` внутри берёт wheel `kuricrypt-0.1.2-cp312-cp312-manylinux_2_28_x86_64`.

## Результат
- 2026-12-28: `pyproject.toml` — одна строка; `uv.lock` — `kuricrypt 0.1.2` добавлен, `tgcrypto 1.2.5` убран. `ruff format --check` — 250 файлов; `just lint` — чисто; `just types` — 0 errors; `just test` — 1553 passed, 1 skipped (как прежде). Живое чтение идентично TgCrypto; образ собирается.

## Послеплойная проверка (владелец)
- После деплоя в логе старта нет ошибок `pyro_start`; `cmd_check_grist` (раз в 3,5 ч) и `time_clear` (раз в 10 ч) отрабатывают как прежде — оба ходят в Telegram через MTProto-сессию бота.
