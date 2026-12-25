# T-066: active-capture WSL gate — остановка до playback

BASE: `d87e73889d326b6f51abc66a6c641a7e665ee82e`. Ветка: `feat/T-066-wasapi-wsl-active`.

**Итог: ни smoke playback, ни длинные варианты не выполнялись.** Host-агент завершился привязкой параметров до `host_ready`: snapshot `wasapi_loopback.ps1` не содержит параметр `CaptureServiceState`.

## Точный отказ

- Invocation: `powershell.exe -NoProfile -ExecutionPolicy Bypass -File C:/Users/valer/AppData/Local/Temp/skull-wasapi-active-20261225-r3/run/agent_snapshot/wasapi_loopback.ps1 -Mode Capture -Variant wsl_smoke -WorkDir C:/Users/valer/AppData/Local/Temp/skull-wasapi-active-20261225-r3/run -CaptureServiceState active -ReadyTimeoutSec 600 -RequestTimeoutSec 60 -PlaybackTimeoutSec 120 -DrainSec 2`.
- `FullyQualifiedErrorId`: `NamedParameterNotFound,wasapi_loopback.ps1`; процесс host rc=1.
- `request_wsl_smoke.json` создан с run_id `wsl_smoke-baa37aac45e2`.
- `host_ready_wsl_smoke.json`, `playback_start_wsl_smoke.json`, `playback_done_wsl_smoke.json`, `capture_ok_wsl_smoke.json` и `mic_done_wsl_smoke.json` отсутствуют.
- Внешнее ожидание capture ограничено 240 с и завершилось `TimeoutError`; WSL wait остановлен, после чего отдельная bounded команда `restore-active` восстановила стенд.
- Текущий failure сохранён в `/mnt/c/Users/valer/AppData/Local/Temp/skull-wasapi-active-20261225-r3/run/failed.json`. Более ранний root-preflight с отсутствующим `source_ready.json` сохранён отдельно в родительском каталоге; его файлы не изменялись.

| Вариант | Статус | Причина |
|---|---|---|
| `wsl_smoke` | **failed_before_playback** | `CaptureServiceState` не поддерживается snapshot host script |
| `wsl_50ms` | **not_run** | smoke не прошёл; request не создан |
| `wsl_none` | **not_run** | smoke не прошёл; request не создан |

Никаких 600-с запусков, playback/mic timestamps или capture-результатов нет. Live dialogue и физическая слышимость не заявляются.

## Источник и сервисный контракт

PCM скопирован без синтеза/brain, SHA256 `a76d7e6db871da5115be011b7335c9524fb9a1b3139fb2191ad283065da2eb1b`. Direct baseline сохранён только как metadata и не повторялся.

Исходно target и все основные юниты были active, `skull-vision=activating/auto-restart`, mode A, mute `no`. Target остановлен один раз; запущен только `skull-capture`. Перед host-вызовом подтверждены `skull-capture=active`, все остальные skull-юниты inactive и новый `audio:mic` ID `b'1798213368586-0'`.

После остановки ожидания `restore-active` выполнен успешно: target active, исходные unit active-intents совпадают, mode A, mute `no`, `redis_ping=true`, свежий capture ID `b'1798213716640-0'`. `states_match_initial_active_intent=true`, ошибок восстановления нет.

## Проверки

- Focused: **29 passed in 0.35s**.
- Full: **661 passed in 14.50s** из временной `/mnt/c` копии worktree, необходимой двум существующим native PowerShell guard-тестам. Временная копия удалена; unrelated tests не менялись.
- `py_compile` и `git diff --check`: rc=0.

Оставшиеся вопросы: active-capture playback, обратный порядок длинных серий, `audio:mic` continuity/marker visibility и сравнение blocksizes остаются непроверенными. Перед новой попыткой нужен snapshot Windows agent с подтверждённым `CaptureServiceState` и новый свободный run-каталог.
