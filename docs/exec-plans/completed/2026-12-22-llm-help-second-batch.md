# 2026-12-22-llm-help-second-batch: развёрнутые описания (`llm_help`) для 31 команды

## Контекст
- Первая партия `llm_help` (14 команд) пришла вместе с инструментами `find_command` и
  `get_chat_settings`: дизайн `docs/plans/2026-12-22-llm-tools-design.md`,
  план `docs/exec-plans/completed/2026-12-22-llm-tools.md`.
- Владелец выбрал вторую партию: админские команды чата и частые команды участников, 31 команда.
  Без описаний остаются внутренние команды админов Скайнет, команды кошелька, `/get_users_csv`,
  `/resync` и старые тестовые команды — их никто не использует.

## План изменений
1. [x] `routers/admin_core.py` — `llm_help` для `/mute`, `/unmute`, `/show_mute`, `/del`, `/all`,
   `/alert_me`, `/calc`, `/web_pin`, `/check_entry_channel`, `/show_all_topic_admin`.
2. [x] `routers/welcome.py` — `llm_help` для `/set_welcome`, `/set_welcome_button`, `/delete_welcome`.
3. [x] `routers/multi_handler.py` — `llm_help` для `/add_topic_admin`, `/del_topic_admin`,
   `/show_topic_admin`, `/link_channel`.
4. [x] `routers/admin_system.py` — `llm_help` для `/sync`.
5. [x] `routers/triggers.py` — `llm_help` для `/triggers`.
6. [x] `routers/polls.py` — `llm_help` для `/poll`, `/poll_close`, `/poll_check`,
   `/poll_replace_text`, `/poll_recount`, `/poll_reload_vote`, `/apoll`, `/apoll_check`.
7. [x] `routers/rely_router.py` — `llm_help` для `/deal`, `/resolve`.
8. [x] `routers/start_router.py` — `llm_help` для `/show_id`; `routers/mic.py` — для `/mic`.
9. [x] Тексты составлены по коду хендлеров по шаблону первой партии: что делает, синтаксис,
   кому доступно, что нужно заранее, как отменить.
10. [x] Проверка: `just lint`, `just types`, `just test`, `uv run --group dev ruff format --check .`,
    разовый поиск по реестру с новыми описаниями.
11. [x] Все пункты `[x]`, «Верификация» зелёная локально → перенести план в
    `docs/exec-plans/completed/`.

## Риски и открытые вопросы
- Текст описывает поведение команды на момент написания: если хендлер меняется, описание правится
  вместе с ним.
- Часть команд работает только при включённой настройке чата (модерация — `/mute`, `/unmute`,
  `/show_mute`, `/del` только при включённом `/set_moderate`). Это написано в описании, но
  `find_command` состояние настройки не подставляет; состояние видно в `get_chat_settings`.
- Поиск `find_command` сравнивает стемы (первые 4 буквы) и при равенстве очков держит порядок
  реестра. Для запросов из общих слов («кто не голосовал») нужная команда попадает в тройку,
  но не первой. Возможное развитие — выше весить первую строку описания и редкие слова.

## Верификация
- Разовая проверка по исходникам роутеров (без импорта): `commands=81 with_llm_help=45`
  (14 первой партии + 31 второй); короткие `info`, `cmd_type` и `cmd_list` не изменились,
  описания первой партии не менялись, у каждого `llm_help` есть строка о доступе.
- `just lint` → `All checks passed!`
- `uv run --group dev ruff format --check .` → `225 files already formatted`
- `just types` → `0 errors, 0 warnings, 0 informations`
- `just test` → `1217 passed`
- Разовый `find_command` по реестру из декораторов, 12 запросов («как заглушить пользователя
  в топике», «закрыть голосование», «сделка rely добавить участника», «кто не голосовал»,
  «приветствие новым участникам», «удалить сообщение», «упомянуть всех», «проверить подписку
  на канал», «микрофон», «id чата», «синхронизировать пост из канала», «пересчитать веса
  голосов»): нужная команда в тройке в 12 из 12, первой — в 9 из 12.

## Послеплойная проверка (владелец)
- Спросить Скайнет про команду из второй партии, например «как заглушить пользователя в топике»
  или «как закрыть голосование»: в ответе синтаксис и условия применения.
