# T-066: WSL host-captured smoke и остановка перед длинными сериями

BASE: `68c502c6ffd5e40c38dd550581924a3766bead0b`. Общий каталог: `/mnt/c/Users/valer/AppData/Local/Temp/skull-wasapi-long-20261225`.

**Итог: последовательность остановлена, длинные `wsl_none` и `wsl_50ms` не выполнялись.** Первый host-captured smoke прошёл, но второй capture-агент, запущенный на тот же уже обработанный request, увидел готовые start/done, записал ноль кадров и перезаписал success-артефакты своим failed-результатом. Это вызвало остановку `run_series` на ожидании `host_ready_wsl_none.json`.

## Источник и принятый direct

- PCM: `/mnt/c/Users/valer/AppData/Local/Temp/skull-wasapi-long-20261225/source.wav`, SHA256 `a76d7e6db871da5115be011b7335c9524fb9a1b3139fb2191ad283065da2eb1b`, 22050 Гц mono s16, 619.202177 с. Файл скопирован из прежнего источника; синтез и brain не вызывались.
- Direct evidence скопировано из `/mnt/c/Users/valer/AppData/Local/Temp/skull-wasapi/host_direct_done.json` и **не повторялось**: 600.35 с, маркеры 24, missing=0, duplicates=0, median send→loopback=0.271867 с.

## Хронология и два разных capture-результата

| UTC | Событие |
|---|---|
| 2026-12-25T14:16:44.584743+00:00 | WSL request smoke, run_id `wsl_smoke-6c04741a47e5` |
| 2026-12-25T14:16:44.6080380Z | Первый host agent начал loopback до playback |
| 2026-12-25T14:16:44.705259+00:00 | WSL playback_start |
| 2026-12-25T14:16:55.860429+00:00 | WSL playback_done: completed=True, error=None, chunks=51 |
| 2026-12-25T14:16:57.8996264Z | Первый capture остановлен: 598560 frames, 12.47 с |
| 2026-12-25T14:16:59.281762+00:00 | После `status=done` WSL создал request `wsl_none` |
| 2026-12-25T14:17:02.2532511Z | Второй capture-агент начал новый WAV на старом smoke request |
| 2026-12-25T14:17:02.2746448Z / 2026-12-25T14:17:02.2766835Z | Второй агент сразу увидел уже существующие start/done |
| 2026-12-25T14:17:04.2853706Z | Второй capture: 0 frames, 0 packets |
| 2026-12-25T14:17:05.5400307Z | `Offline marker analysis failed with exit code 3`; shared failed.json остановил серию |

### Первый smoke: принятый host mix

- Playback: 10.0 с запрошено, wall=11.051018 с, blocksize=None, 51 chunk по 200 мс, `completed=True`, `error=None`.
- Capture: 598560 frames, 12.47 с, 1247 packets, discontinuities=1, timestamp errors=0.
- Маркеры: count=1, missing=0, duplicates=0; onset=1.02 с.
- PulseAudio/RDP: три metrics samples, `pactl_timed_out=False`, q overrun=0, q underrun=0.
- Полный analysis восстановлен из `runs.wsl_smoke.capture_result` в `/mnt/c/Users/valer/AppData/Local/Temp/skull-wasapi-long-20261225/capture_ok_wsl_smoke_initial_recovered.json`. Первичный WAV был перезаписан вторым агентом и не сохранился.

### Второй smoke capture: причина остановки

- Invocation: `powershell.exe -NoProfile -ExecutionPolicy Bypass -File C:/Users/valer/git/skull-assistant/research/bench/wasapi_loopback.ps1 -Mode Capture -Variant wsl_smoke -WorkDir C:/Users/valer/AppData/Local/Temp/skull-wasapi-long-20261225 -ReadyTimeoutSec 30 -RequestTimeoutSec 30 -PlaybackTimeoutSec 180`.
- Он начал захват после завершения playback, поэтому start/done наблюдались практически одновременно; capture frames=0, markers=0.
- Точная ошибка: `Offline marker analysis failed with exit code 3; see C:\Users\valer\AppData\Local\Temp\skull-wasapi-long-20261225\capture_ok_wsl_smoke.json and failed_wsl_smoke.json`.
- Текущие `host_ready_wsl_smoke.json`, `capture_ok_wsl_smoke.json`, `wsl_smoke_run.json` и 58-байтовый `wsl_smoke_capture.wav` относятся именно к этому второму захвату. Они сохранены как failure evidence.

## Длинные варианты

| Вариант | Статус | Доказательства |
|---|---|---|
| `wsl_none` | **not_run** | request с run_id `wsl_none-60b70b53b5d5` создан автоматически после первого smoke; ready/start/done/capture отсутствуют, playback не начинался |
| `wsl_50ms` | **not_run** | request не создан, playback и capture не начинались |

Новых 600-с прогонов не было. Физическая слышимость и состояние физического Bluetooth link не проверялись; первый smoke наблюдает только Windows mix.

## Проверки и сервисы

- Focused: **16 passed in 0.18s**.
- Full offline: **627 passed in 1.72s**.
- `py_compile` и `git diff --check`: rc=0.
- `skull-capture` и `skull-tts` исходно были `active/running`, остановлены только они; оба start вернули 0 в `finally`. Финальное состояние: оба `active/running`.
- Перед серией `host_capture_ok` приведён к реальному контракту анализатора: `status=done` принимается только при count>0 и missing=duplicates=0; добавлен regression-тест.

Полные per-chunk timestamps, `player.latency` и PulseAudio/RDP metrics: `/mnt/c/Users/valer/AppData/Local/Temp/skull-wasapi-long-20261225/wsl_playback_full.json` и `/mnt/c/Users/valer/AppData/Local/Temp/skull-wasapi-long-20261225/wsl_playback_full.csv`. Компактная сводка: `research/bench/results/i15_wasapi_wsl_long_2026-12-25.json` и `research/bench/results/i15_wasapi_wsl_long_2026-12-25.csv`.
