# 2026-11-09: Тестовый HTML-виджет (Bot API 10.4) — «Mountain game» без обратной связи

## Контекст
- Telegram выпустил **Bot API 10.4** (9 ноября 2026): HTML-виджеты внутри сообщений
  (`sendWidget`, тип `Widget`, апдейты `widget_query`/`shared_widget_query`).
- В aiogram **3.31.0** (последняя на PyPI) поддержки нет: `__meta__.__api_version__ == "10.3"`,
  нет ни `Widget`/`WidgetQuery`, ни методов `sendWidget`/`answerWidgetQuery`/`editMessageWidgetData`.
- Цель: пробный виджет из готового HTML — **без обратной связи** (без `allow_queries`, без состояния,
  без обработки `widget_query`). Бот живёт только на сервере, поэтому запуск — из чата, по deep link.
- Ограничения Bot API: в продакшне виджеты доставляются **только в приватный чат с ботом**
  (`/bots/widgets.md#availability`).

## Итоговые решения
- HTML лежит в репозитории: `assets/widgets/mtl_mountain.html` (не `data/` — тот в `.dockerignore`).
- Deep link: `https://t.me/<bot>?start=game_<slug>` → `assets/widgets/<slug>.html`
  (`start=game_mtl_mountain` → `mtl_mountain.html`).
- Префикс `game_` выбран потому, что существующие payload'ы (`eurmtl*`, `grist`, `admin_*`)
  матчатся «голой» регуляркой `^[a-z0-9_]{1,32}$` — без префикса роутер съел бы их.
- Обход отсутствия метода в aiogram: собственный `TelegramMethod` (`__api_method__ = "sendWidget"`).

## План изменений
1. [x] `assets/widgets/mtl_mountain.html` — HTML виджета (копия `~/test/mtl_mountain_game.html`,
   без `<meta charset>` — клиент его вырезает; `#status` учитывает `env(safe-area-inset-bottom)`).
   3972 байта raw / 1687 после zlib-9 — в лимитах 32768/4096.
2. [x] `other/widgets_tools.py` — `SendWidget(TelegramMethod[Message])`, `validate_widget_html()`
   (32768 / zlib-9 ≤ 4096 / NUL), `available_widgets()`, `has_widget()`, `load_widget_html()`,
   `send_widget()`, `send_widget_file()`; `allow_queries` не передаётся.
3. [x] `routers/widgets.py` — `CommandStart(deep_link=True, magic=^game_[a-z0-9_-]{1,32}$)`,
   только приватный чат; префикс `game_` — эксклюзивный namespace роутера, поэтому битая ссылка
   отвечает 「Виджет не найден. Проверьте ссылку.」 и **не** передаётся дальше (иначе апдейт уходит
   в `talk_handlers` и получает GPT-ответ); ошибка Telegram API/битый файл → «Не удалось отправить
   виджет». `register_handlers` с приоритетом 20.
4. [x] `tests/other/test_widgets_tools.py` — границы валидатора, каталог виджетов, форма запроса
   `sendWidget` на `mock_telegram` (`html`, `chat_id`, `caption`, `height`; без `allow_queries`).
5. [x] `tests/routers/test_widgets.py` — отправка по deep link, неизвестный slug (ответ
   「Виджет не найден」, в т.ч. проверка, что апдейт не доходит до chat-handler'а), группа,
   регрессия по чужим payload'ам (`grist`, `eurmtl_*`, `admin_*`, пустой `/start`), ошибка API.
6. [x] Проверка: `ruff format --check`, `ruff check`, `pyright`, `pytest` по затронутым тестам.
7. [x] Ревью внешним агентом (`agy`, 2 круга): отчёты `docs/drafts/agy_widget_game_round1_review.md`,
   `docs/drafts/agy_widget_game_round2_review.md`. Починено: каскадный 403 в fallback, `parse_mode`
   в хелперах, кеш `load_widget_html`, дефис в slug, чтение битого файла (`UnicodeDecodeError`),
   однократный warning про отсутствующий каталог, ложноположительные тесты. Отклонено:
   `meta viewport` (клиенты вырезают `<meta>`), удаление «неиспользуемых» полей `SendWidget`
   (зеркало подписи Bot API).

## Риски и открытые вопросы
- **Блокер живого запуска (2026-11-09)**: прод ходит в собственный Bot API сервер (`TELEGRAM_API_URL`),
  образ `aiogram/telegram-bot-api` — версии **10.3**, поэтому `sendWidget` возвращает
  `Not Found: method not found`, а обработчик отвечает «Не удалось отправить виджет».
  Код при этом работает: облачный `api.telegram.org` метод уже знает (на фейковый токен отвечает
  `401`, а не `404`), а поломка только в локальном сервере. Нужно дождаться тега
  `aiogram/telegram-bot-api:10.4` (апстрим `tdlib/telegram-bot-api` уже содержит
  «Update version to 10.4») и заменить `latest` на явный тег `10.4`.
  Проверка после обновления: `curl -s "$TELEGRAM_API_URL/bot$TOKEN/sendWidget" -d chat_id=<id> --data-urlencode 'html=<p>hi</p>'`
  (до: `error_code: 404, method not found`; после: `ok: true`).
- Метода нет в aiogram → типизированных `Message.widget` / `Update.widget_query` нет; ответ приходит
  как обычный `Message` (лишние поля сохраняются благодаря `extra="allow"`).
- Форвард и группы в продакшне недоступны — проверить можно только на тестовом сервере.
- Виджет не реагирует на светлую тему: палитра зашита в CSS (`#102637`). Для теста приемлемо,
  дальше — на `var(--tg-theme-*)` / `light-dark()`.
- HTML версионируется в репозитории: правка файла меняет виджет только в новых сообщениях,
  уже отправленные остаются на старом коде (так работает Bot API).

## Верификация
- На сервере после деплоя: открыть `https://t.me/<bot>?start=game_mtl_mountain` → в приватном чате
  появляется сообщение с виджетом, подпись «⛰ Monte Libero — тест виджета», кнопки M/T/L поднимаются,
  таймер спускает буквы. Запросов от виджета бот не получает (обратной связи нет).
- Локально: `uv run pytest -q tests/other/test_widgets_tools.py tests/routers/test_widgets.py` (38 тестов),
  регресс `/start`-ссылок: `uv run pytest -q tests/routers/test_start_router.py tests/routers/test_admin_system.py tests/routers/test_admin_panel.py`.
