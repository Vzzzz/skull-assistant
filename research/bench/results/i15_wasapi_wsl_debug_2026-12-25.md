# T-066: диагностика отказа WSL SoundCard smoke

BASE: `875ad35e024c8af5f2cbd2e13339f3a64470521a`. Сохраняющий WIP: `e4bce4d` (`T-066: preserve WSL handshake hardening and failed smoke`). Ветка: `feat/T-066-wasapi-wsl`.

Выполнены диагностика и короткие прогоны до 2.0 с. Новые 600-с серии не запускались. Существующий Windows direct baseline 600.35 с только прочитан из `host_direct_done.json`, повторно не выполнялся.

## Подтверждённая стадия отказа

- Исходный `request_wsl_smoke.json`: `2026-12-25T13:31:27.546525+00:00`; host ответил `host_ready_wsl_smoke.json`: `2026-12-25T13:32:05.2199192Z`.
- `playback_start_wsl_smoke.json` и `playback_done_wsl_smoke.json` отсутствуют. Следовательно, сохранённый запуск не дошёл до `play_source`, `default_speaker()`, создания player или `play()`.
- В host ready отсутствует `run_id`. Версия на BASE требовала `item.get("run_id") == rid`, поэтому predicate давал `False` и ожидание не завершалось.
- mtime скрипта `2026-12-25T13:38:37.772272+00:00` позже записанного отказа `2026-12-25T13:34:12.852605+00:00`: handshake-hardening появился после этого прогона.
- Поздняя host-запись `2026-12-25T13:52:05.2692671Z` подтверждает `wait playback_start_wsl_smoke.json; timeout 1200 s`: `playback_start_present=false`, `playback_done_present=false`, detected markers 0. Она заменила shared `failed.json` после исходного watchdog; исходная запись сохранена в `i15_wasapi_wsl_2026-12-25.json`.
- Текущий `response_matches` принимает сохранённый ready (`True`); `wait_json(..., not_before=request_mtime)` также немедленно принимает его. Вариант, SHA256 и `status=ready` проверяются; присутствующий неверный `run_id` отклоняется.

**Вывод:** подтверждён дефект research-harness handshake. Для сохранённого failed smoke отказ SoundCard/PulseAudio не установлен, поскольку SoundCard не вызывался.

## Короткие разделяющие пробы

Источник: `/mnt/c/Users/valer/AppData/Local/Temp/skull-wasapi/source.wav`, PCM SHA256 `a76d7e6db871da5115be011b7335c9524fb9a1b3139fb2191ad283065da2eb1b`, 22050 Гц, mono s16, 619.202177 с. Для проб взят только первый 1-с фрагмент существующего PCM, SHA256 `1149858b652c52aa0a21f596c347b71f38f86ecedd8fb3694d40e2680a6a1a96`; синтез и brain не вызывались.

`default_speaker()` / player create / enter / exit отдельно прошли для обоих blocksize: `create_none` rc=0, 0.501977 с; `create_50ms` rc=0, 0.331607 с. Endpoint SoundCard: `<Speaker RDP Sink (2 channels)>`.

| Проба | blocksize | Monitor | play_source wall, с | Chunks | Max play(), с | Completed | rc | Ошибка |
|---|---:|---|---:|---:|---:|---|---:|---|
| play_none_monitor_off | None | off | 2.313073 | 11 | 0.780782 | True | 0 | — |
| play_50ms_monitor_off | 1102 | off | 1.089362 | 1 | 0.914444 | True | 0 | — |
| play_none_monitor_on | None | on | 2.103380 | 6 | 0.988652 | True | 0 | — |
| play_50ms_monitor_on | 1102 | on | 1.073116 | 1 | 0.926659 | True | 0 | — |

Все процессы имели внешний timeout 20 с для playback (12 с для creation), таймаутов не было. Мониторные samples содержат `pactl_timed_out=False`, q overrun/underrun 0.

`paplay` на том же 1-с WAV: rc=0, wall=0.016382 с, внешний timeout=8 с, `timed_out=False`, stderr пуст.

## Финальный короткий smoke gate

Здесь использован штатный `play_source` без instrumenting proxy, `MetricsMonitor=on`, отдельный свежий процесс и kill-on-timeout 20 с для каждого варианта.

| Вариант | blocksize | Запрошено, с | wall, с | Chunks | Max play(), с | Completed | pactl timeout / q overrun / q underrun | Ошибка |
|---|---:|---:|---:|---:|---:|---|---|---|
| none | None | 2.0 | 3.101584 | 16 | 0.984298 | True | False / 0 / 0 | — |
| 50ms | 1102 | 2.0 | 2.244179 | 7 | 0.957515 | True | False / 0 / 0 | — |

Оба варианта прошли короткий gate: subprocess rc=0, `timed_out=False`, `completed=True`, `error=None`. Максимум фактически запрошенного воспроизведения на пробу — 2.0 с.

## Сервисы и проверки

Перед пробами `skull-capture` и `skull-tts` были `active/running`. В каждой из двух сессий остановлены только эти юниты (stop rc=0), затем запущены по исходному состоянию (start rc=0 для каждого). Финальное состояние после всех проб: `skull-capture=active/running`, `skull-tts=active/running`. Режим, maintenance-флаг, default endpoint, pairing и mute не менялись.

- Focused: `.venv/bin/pytest tests/unit/test_wasapi_wsl_playback.py` — **15 passed in 0.19s**.
- Full offline: `.venv/bin/pytest` — **626 passed in 1.71s**.
- `.venv/bin/python -m py_compile research/bench/wasapi_wsl_playback.py` — rc=0.
- `.venv/bin/python research/bench/wasapi_wsl_playback.py --help` — rc=0.
- `git diff --check` перед записью результатов и после финальной сборки — чисто.

## Оставшиеся гипотезы

- Длительное WSL-воспроизведение этим этапом не проверялось: большой буфер, WSLg/RDP и одновременный захват остаются нерешёнными для длинных серий.
- `MetricsMonitor`/`pactl` не воспроизвели отказ на коротких пробах; перенос вывода на длинные серии не делается.
- Медленные отдельные `play()` до 0.957515 с при 50 мс зафиксированы как timing observation, но короткий gate завершился без ошибки.

Сырые диагностические JSON: `/mnt/c/Users/valer/AppData/Local/Temp/skull-wasapi/debug_20261225T135402Z/diagnostics.json` и `/mnt/c/Users/valer/AppData/Local/Temp/skull-wasapi/debug_20261225T135402Z/final_gate.json`. Машинная сводка: `research/bench/results/i15_wasapi_wsl_debug_2026-12-25.json`.
