# Предварительное независимое ревью PR ggml-org/llama.cpp#31621

## 1. Проверенные версии и состав PR

Проверен [PR ggml-org/llama.cpp#31621](https://github.com/ggml-org/llama.cpp/pull/31621), состояние — открыт.

- **PR HEAD:** `ba407159aca170954aca7ca4c97a683918f64b14`
- **Родитель PR / merge-base:** `6b9c0cfcba5ef1e86c14f0d4925578e245274d95`
- **Актуальный `upstream/master` после fetch:** `a946eb541a6d3051496bdcc451a0fa85772b8dfd`
- Локальная ветка и HEAD совпадают с PR: `server-cache-reuse-mtmd`.
- GitHub API сообщал `mergeable: true`; локальный merge не выполнялся.
- Публичных review и inline-замечаний нет. В обсуждении один комментарий автора от 2026-11-07.

Изменённые файлы:

- `tools/server/README.md`
- `tools/server/server-common.cpp`
- `tools/server/server-common.h`
- `tools/server/server-context.cpp`
- `tools/server/tests/unit/test_cache_reuse_mtmd.py` — новый файл
- `tools/server/tests/utils.py`

Всего: 116 добавлений, 15 удалений.

## 2. Findings

### Блокеры

Не найдены.

### Важно — перенос на текущий master требует сохранить новый инвариант running hash

**Файлы:** `tools/server/server-common.cpp:772`, `tools/server/server-context.cpp:4122-4179`  
**Статус:** подтверждено чтением кода; это не дефект текущего PR HEAD, а риск при rebase.

После базы PR в upstream попал коммит [`429460dc0`](https://github.com/ggml-org/llama.cpp/commit/429460dc0e0c52fcf108cd72aadb10e308e4ffa9): у `server_tokens` появились chained prefix hashes. В актуальном master `set_token()` не только меняет токен, но и инвалидирует хеши:

- upstream `tools/server/server-common.cpp:799-803`: `hashes.resize(...)`;
- reuse loop по-прежнему вызывает `set_token()` для каждого сдвинутого токена.

Если при ручном переносе PR случайно потерять `hashes.resize()`, последующий `get_common_prefix()` сможет использовать устаревшие хеши и вернуть неправильную границу общего префикса. Сам PR эту строку не удаляет — его база просто старше появления hashes.

**Предлагаемое действие:** при rebase сохранить upstream-инвалидацию hashes и прогнать тесты именно на перенесённой версии. Текстовых конфликтов GitHub на момент проверки не сообщал.

Другого решения исходной проблемы в `a946eb541` нет: upstream по-прежнему использует `!slot.prompt.tokens.has_mtmd` и содержит abort при `mctx` в reuse loop.

### Мелочь — новый тест напрямую зависит от HTTP без timeout и проверки ответа

**Файл:** `tools/server/tests/unit/test_cache_reuse_mtmd.py:8,78`  
**Подтверждено чтением кода.**

```python
requests.get(IMG_URL).content
```

При недоступной сети запрос может зависнуть до сетевого timeout ОС; HTTP-ошибка будет превращена в base64 HTML/JSON и обнаружится позже как менее понятная ошибка сервера. `server.offline = True` не влияет на этот запрос из тестового процесса.

Также после [`664f031f4`](https://github.com/ggml-org/llama.cpp/commit/664f031f492f7c14a147cfe6372e3915abacf731) тестовые модели и изображения переехали из `ggml-org` в `ggml-org-dev`, а новый тест продолжает использовать старый URL.

**Исправление:** использовать уже кешированный/локальный image fixture; как минимум добавить `timeout` и `raise_for_status()`. При rebase обновить URL вместе с остальными vision-тестами.

## 3. Что реализация делает хорошо

- `server_tokens::has_media()` в `server-common.h:199-200` проверяет `map_idx_to_media` конкретной последовательности. Загруженный mmproj сам по себе не включает запрет.
- Проверяются **обе** стороны: cached prompt и входной prompt (`server-context.cpp:4124-4129`). Поэтому shifting отключён и для image→text, и для text→image.
- Обычный prefix reuse сохраняется. Это важно: при image→text текстовый префикс до изображения всё ещё можно использовать, но последующие chunks не сдвигаются.
- `get_common_prefix()` в `server-common.cpp:821-869` не считает два разных изображения одинаковыми по `NULL`: для media сравниваются chunk ID и число токенов. Placeholders сохраняют ID через сериализацию.
- Дополнительная проверка в matching loop (`server-context.cpp:4149-4153`) никогда не засчитывает `LLAMA_TOKEN_NULL` как совпадение. При действующем gate это defence-in-depth.
- Для pure-text prompt с mmproj индексы токенов и KV positions совпадают: media map пуст, `pos_next()` даёт один position на токен. Поэтому существующие `seq_rm`, `seq_add` и `set_token()` используются в их штатном text-only режиме.
- `llama_memory_can_shift()` сохранён в условии. Для iSWA дополнительно требуется равный размер base/SWA cache, поэтому использование `--swa-full` в тесте корректно. Без поддерживаемого shift reuse остаётся выключенным.
- Удаление `GGML_ABORT` безопасно по окружающим инвариантам: раньше туда нельзя было попасть из-за глобального `has_mtmd`; теперь туда можно попасть с mctx, но только при двух текстовых последовательностях и разрешённом shift.
- Пустой prompt обрабатывается раньше reuse loop (`server-context.cpp:4038-4047`), поэтому новых проблем с пустым вводом нет.
- Raw `LLAMA_TOKEN_NULL` без корректной media map отклоняется `server_tokens::validate()`.
- Изменения минимальны, новых зависимостей и внешних API нет. README и сообщения логов соответствуют реализации. Новых race condition или проблем lifetime не обнаружено: читаются только owned maps в single-threaded server context.

## 4. Покрытие тестами

### Покрыто

- **text→text с загруженным mmproj:** удаление середины, reuse suffix, сравнение с запуском без reuse и с text-only server.
- Сравнение с text-only server корректно выбрано: обе стороны используют shifted KV, поэтому тест не предполагает битовой идентичности shifted cache и fresh prefill.
- **image→text:** cached prompt содержит изображение, shifting отключён.
- После замены cached media prompt на текстовый reuse снова включается — то есть запрет не становится глобальным.
- Фиксированные tinygemma3, seed и greedy sampling; случайные веса во время теста не генерируются, смысловой ответ не проверяется.
- Сервер перезапускается между тремя прогонами `run_edit()`, а общий fixture останавливает оставшиеся процессы после каждого теста. Зависимости от порядка тестов или предыдущего серверного состояния по коду не видно.

### Оценка A/B без запуска

По чтению базового кода новый файл действительно должен падать без исправления:

- mmproj обнуляет `params_base.n_cache_reuse`;
- `test_cache_reuse_text_prompt_with_mmproj` должен остановиться на `test_cache_reuse_mtmd.py:66`;
- последнее ожидание reuse в `test_cache_reuse_mtmd.py:96` также не выполняется без патча.

**Фактические fail/pass не подтверждены запуском** — тесты были запрещены условиями этой задачи.

### Не покрыто

- **text→image:** отдельно проверка `input_tokens.has_media()` тестом не exercised.
- **image→image:** одинаковые и разные изображения, включая проверку media-ID в common prefix.
- Несколько изображений и audio chunks.
- Прямая проверка, что `NULL`-совпадения не дают reuse; сейчас gate делает эту ветку недостижимой.
- Изменение префикса/суффикса, отсутствие общего префикса, несколько удаляемых intervals.
- Точная граница `n_match == n_cache_reuse` и chunks меньше порога.
- Пустой prompt; его ранний выход подтверждён только чтением.
- mmproj с `can_shift == false`, например Gemma/iSWA без `--swa-full`.
- Перенос на текущий master с running hashes.

### Требуется проверка

1. A/B: новый `test_cache_reuse_mtmd.py` на базе PR и на PR HEAD.
2. После rebase на актуальный master: `test_cache_reuse_mtmd.py`, `test_vision_api.py`, `test_ctx_shift.py`, `test_slot_save.py`.
3. Желательно добавить минимум text→image и image→image с разными изображениями, чтобы динамически проверить обе стороны media gate.

## 5. Вывод

**Блокирующих проблем не найдено** — по независимому статическому чтению PR HEAD и окружающего кода.

Динамическое прохождение тестов и совместимость после переноса на `a946eb541` не подтверждены; необходимые запуски перечислены выше.

## 6. Выполненные команды и результат

- `git status`, `git rev-parse`, `git branch`, `git remote -v` — зафиксированы ветка, HEAD и remotes.
- `git show --stat --patch HEAD`, `git diff HEAD^..HEAD` — прочитан полный PR; 6 файлов.
- `git diff --check HEAD^..HEAD` — успешно, whitespace-ошибок нет.
- `git fetch upstream master` — обновлён только remote-tracking ref до `a946eb541`.
- `git merge-base`, `git log`, `git diff`, `git blame`, `git show` для upstream — найдены running-hash refactor и перенос тестовых ресурсов; старое отключение reuse в upstream сохраняется.
- HTTP GET к GitHub API — прочитаны описание PR, комментарии, reviews и связанный issue; внешних записей не выполнялось.
- `which gh` — `gh` отсутствует, поэтому использовались публичные HTTP GET.
- `AG.md` отсутствует; прочитаны `AGENTS.md`, `CONTRIBUTING.md`, server development и code-review правила.
- Финальный `git status` не изменился: только ранее существующий untracked `.venv-tests/`. Файлы, ветки, remotes и история мной не изменялись, кроме разрешённого fetch remote-tracking ref.

Сборки, тесты, модели, сервисы и внешние комментарии не запускались и не создавались.
