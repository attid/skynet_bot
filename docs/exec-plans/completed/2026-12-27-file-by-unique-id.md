# 2026-12-27-file-by-unique-id: файл агенту по file_unique_id

## Контекст
- На проде агент не получил вложение: владелец ответил агенту реплаем на своё фото, и реплай принёс медиа заново, с другой строкой `file_id`. `build_task` положил эту строку в `context.attachments`, архив остался со старой строкой (`register_replied` делает только «вставить, если нет»), а файл ищется в архиве по точному `file_id` → `403 file_forbidden`. По архивному id тот же файл отдаётся.
- Один файл может приходить под несколькими строками `file_id` (реплай, edit, другой размер фото), но `file_unique_id` у них общий и архив его уже хранит.
- Решение владельца — вариант А (тред `thr_q3gq6pxg83`, 101.1): искать файл в архиве по `file_unique_id`. Задача передана из треда навеса `thr_xqz2bmq2ex`.

## Область изменений
- `services/agent_file_service.py` — `open_file`: точное совпадение по `file_id`, при промахе один `get_file` в Telegram и поиск в архиве чата по `file_unique_id`.
- `db/repositories/agent_messages.py`, `services/repositories/agent_messages.py` — запрос «найти по file_unique_id» рядом с `async_find_file`.
- `tests/conftest.py` — дубль репозитория (`find_file_by_unique_id`) и необязательный `file_unique_id` у файла мок-Telegram.
- Тесты — `tests/services/test_agent_file_service.py`, `tests/services/test_agent_service.py`, `tests/db/test_agent_messages.py`.
- `docs/contracts/skynet-agent-api.md` — правило выдачи файла.
- Не менять: `build_task` и регистрацию реплая (вариант Б отклонён), навес, локальный Bot API, `services/interfaces/repositories.py` (Protocol без использований; файл не был назван — вынесен в вопрос владельцу).

## План изменений
1. [x] Шаг 1 — `db/repositories/agent_messages.py`: общий поиск вложения по полю (`file_id` или `file_unique_id`), `async_find_file` и новый `async_find_file_by_unique_id`; `services/repositories/agent_messages.py` — обёртка `find_file_by_unique_id`.
2. [x] Шаг 2 — `services/agent_file_service.py`: `open_file` сначала ищет точный `file_id`; если его нет — `get_file(file_id)` (отказ Telegram → `403 file_forbidden`: связать не с чем), затем поиск по `file_unique_id` в этом чате; найден — отдача, иначе `403`. Точный путь без изменений (`404 file_unavailable`, когда Telegram не отдаёт зарегистрированный файл).
3. [x] Шаг 3 — `tests/conftest.py`: `MemoryAgentMessagesRepository.find_file_by_unique_id` (с той же записью в `calls`), `add_file(..., file_unique_id=...)` и ответ `getFile` с этим unique id.
4. [x] Шаг 4 — Тесты: репозиторий находит по unique id в своём чате и не находит в чужом; сервис отдаёт файл по другой строке id того же файла, отказывает чужому по unique id и неизвестному Telegram id (не 500); эндпоинт: реплай с новым id → 200, чужой и неизвестный → 403 без скачивания (только `getFile`).
5. [x] Шаг 5 — Контракт: описание `GET /agent/v1/files/{file_id}` — поиск по `file_unique_id` при промахе, один запрос к Telegram, чужой и неизвестный файл неотличимы.
6. [x] Шаг 6 — Проверка: `just lint`, `just types`, `just test`, `uv run ruff format --check .`
7. [x] Шаг 7 — Все пункты `[x]`, «Верификация» зелёная локально → перенести план в `docs/exec-plans/completed/` тем же коммитом, что и код (AGENTS.md «Commit Gate»). Push не делать — запушит владелец.

## Риски и открытые вопросы
- Для id, которого нет в архиве разрешённого чата, теперь уходит один вызов `getFile` в Telegram (раньше — ни одного): авторизованный агент может заставить Скайнет спрашивать Telegram о произвольных id, по одному вызову на запрос. Байты чужого файла не отдаются: ответ тот же `403 file_forbidden`.
- Просроченный id файла, которого нет в архиве, даёт `403`, а не `404`: Telegram по нему отказывает, и связать его с архивом не с чем. Зарегистрированный id, который Telegram перестал отдавать, как и раньше даёт `404 file_unavailable`.
- В запасном пути заявленный размер в архиве относится к другой строке того же файла, поэтому лимит проверяется по размеру, который ответил Telegram, и по фактическим байтам.

## Верификация
- `uv run pytest -q tests/services/test_agent_file_service.py tests/services/test_agent_service.py tests/db/test_agent_messages.py` — зелёные, включая новые тесты.
- `uv run ruff format --check .` — «N files already formatted», без изменённых.
- `just lint` — ruff без замечаний.
- `just types` — pyright, 0 errors.
- `just test` — полный набор зелёный (не меньше прошедших до правки).

## Результат
- 2026-12-27: без правки сервиса падают 4 новых теста (тест «Telegram не знает id» проходит в обе стороны — тот путь не менялся), с правкой целевой набор `tests/services/test_agent_file_service.py` + `tests/services/test_agent_service.py` + `tests/db/test_agent_messages.py` — 119 passed; `ruff format --check` — 244 файла; `just lint` — чисто; `just types` — 0 errors; `just test` — 1506 passed, 1 skipped (до правки 1502 passed, 1 skipped).

## Послеплойная проверка (владелец)
- В «Тестовой группе» ответить агенту реплаем на своё фото: навес предзагружает вложение, `GET /agent/v1/files/<id из context.attachments>` отвечает 200, агент получает файл. Документ — так же.
- Запрос файла из чужой группы по-прежнему даёт `403 file_forbidden`.
