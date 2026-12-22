# 2026-07-28-mtl-dividends-liquidity-pools: Учёт MTL/MTLRECT в пулах при выплате EURMTL

## Контекст
- `cmd_calc_divs` распределяет EURMTL между держателями MTL/MTLRECT, но сейчас учитывает только прямые trustline-балансы.
- Нужно добавить доли MTL/MTLRECT в liquidity pools по той же формуле, что используется для USDM: `account_pool_shares / pool_total_shares * asset_pool_reserve`.
- Пуловые токены должны входить и в эффективный баланс каждого аккаунта, и в общий знаменатель распределения.

## План изменений
1. [x] В `other/stellar/dividend_commands.py` получить пулы для MTL и MTLRECT, объединить их по `pool_id` и добавить расчёт эффективных балансов MTL/MTLRECT с учётом долей в пулах.
2. [x] Использовать эффективные балансы в `cmd_calc_divs` при подсчёте общей суммы и индивидуальных выплат, сохранив фильтр EURMTL, исключения адресов и правила донатов.
3. [x] Добавить `tests/other/stellar/test_dividend_commands.py` с проверками прямых балансов, долей в отдельных и общих пулах, игнорирования чужих активов, отсутствующих пулов и нулевых `total_shares`.
4. [x] Документацию не менять: публичный интерфейс команды не меняется, меняется только ожидаемый состав баланса распределения.
5. [x] Запустить целевые тесты, полный `pytest`, `ruff check`, `ruff format --check` и `pyright`.
6. [x] После зелёной верификации отметить все пункты и перенести план в `docs/exec-plans/completed/` тем же коммитом, что и код.

## Риски и открытые вопросы
- Пул MTL/MTLRECT возвращается запросами для обоих активов; без дедупликации по `pool_id` его резервы могли бы быть учтены дважды.
- Как и в текущей реализации USDM, источником аккаунтов остаётся `stellar_get_all_mtl_holders`; отдельное расширение выборки аккаунтов, имеющих только LP-shares без trustline MTL/MTLRECT, в задачу не входит.
- Округление итоговой выплаты остаётся прежним; промежуточные пуловые доли не округляются.

## Верификация
- `uv run pytest -q tests/other/stellar/test_dividend_commands.py` — новые сценарии расчёта проходят.
- `uv run pytest -q` — полный набор тестов проходит.
- `uv run ruff check other/stellar/dividend_commands.py tests/other/stellar/test_dividend_commands.py` — ошибок линтера нет.
- `uv run ruff format --check other/stellar/dividend_commands.py tests/other/stellar/test_dividend_commands.py` — форматирование соответствует проекту.
- `uv run pyright` — ошибок типизации нет.

## Послеплойная проверка (владелец)
- Выполнить тестовый расчёт дивидендов с фиксированной суммой и сверить долю адреса, владеющего LP-shares, с резервами и `total_shares` соответствующего пула.
