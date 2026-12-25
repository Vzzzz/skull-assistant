# T-066: guarded WSL smoke и две длинные серии с host loopback

BASE: `688afa4bc54fe349ac8bc538d04ae2ea280c831d`. Общий каталог r2: `/mnt/c/Users/valer/AppData/Local/Temp/skull-wasapi-long-20261225-r2`. Прежняя остановленная попытка сохранена в коммите `688afa4` и старом каталоге; здесь использован новый каталог без старых handshake-файлов.

**Итог: `wsl_smoke`, `wsl_none` и `wsl_50ms` завершены успешно.** `validation.complete=true`, ошибок и duplicate/stale-конфликтов нет. Физическая слышимость не проверялась.

## Источник и direct evidence

- PCM: `/mnt/c/Users/valer/AppData/Local/Temp/skull-wasapi-long-20261225-r2/source.wav`, SHA256 `a76d7e6db871da5115be011b7335c9524fb9a1b3139fb2191ad283065da2eb1b`, 22050 Гц mono s16, 619.202177 с. Использована копия существующего WAV; синтез и brain не вызывались.
- Во всех вариантах одинаковый PCM и chunks по 4410 samples = 200 мс.
- Direct не повторялся. Скопированное accepted evidence: 600.35 с, маркеры 24, missing=0, duplicates=0, median send→loopback=0.271867 с.

## Результаты по вариантам

| Вариант | blocksize | Запрошено, с | Playback wall, с | Chunks | Capture, с | Frames | Маркеры | missing / duplicates | pactl timeout / q overrun / q underrun |
|---|---:|---:|---:|---:|---:|---:|---:|---|---|
| wsl_smoke | None | 10 | 11.044966 | 51 | 13.31 | 638880 | 1 | 0 / 0 | 0 / 0 / 0 |
| wsl_none | None | 600 | 601.027123 | 3001 | 602.47 | 28918560 | 24 | 0 / 0 | 0 / 0 / 0 |
| wsl_50ms | 1102 | 600 | 600.186510 | 3001 | 600.62 | 28829760 | 24 | 0 / 0 | 0 / 0 / 0 |

| Вариант | play() median, с | play() max, с | player.latency median, с | player.latency max, с | RDP latency median, мкс | Metrics samples |
|---|---:|---:|---:|---:|---:|---:|
| wsl_smoke | 0.000150 | 1.000984 | 1.115746 | 1.522814 | 481785.0 | 3 |
| wsl_none | 0.000103 | 1.008986 | 1.142032 | 2.010489 | 350148.5 | 120 |
| wsl_50ms | 0.197470 | 0.223392 | 0.320057 | 0.350047 | 287589.0 | 120 |

Для обеих длинных серий capture timestamp errors=0 и записана одна discontinuity. `None`: drift=-0.002086168 с (-3.515606 ppm), capture-clock residual RMS=0.009243478 с. `50 ms`: drift=-0.002086168 с (-3.515606 ppm), residual RMS=0.006608445 с.

По host mix оба варианта дали 24/24 маркера без пропусков и дублей. Преимущества 50 мс над `None` по целостности маркеров нет; основания менять продовый blocksize отсутствуют. WSL send-marker events отсутствуют, поэтому send→loopback latency distribution для WSL не вычислялась. `player.latency` и `play()` — программные метрики, не акустическое доказательство.

## Guard outcomes

- `atomic_json(replace=False)` использует complete temp JSON + `os.link`: duplicate start/done не перезаписываются; двухwriter race даёт один успешный writer и один `FileExistsError`.
- Перед playback проверяются start/done против текущих request/ready mtime и run_id; done повторно проверяется против текущего start. Foreign, stale и duplicate артефакты останавливают серию до `play()`.
- Host ready без `run_id` принимается через `response_matches`; variant, source SHA256, status и `not_before` сохранены.
- `host_capture_ok(status=done)` требует markers>0 и missing=duplicates=0; все три capture прошли проверку.
- Focused: **22 passed in 0.27s**, включая duplicate start/done (2), racing writer (1), stale ready (1), stale start/done (2). Full: **633 passed in 1.88s**. Отдельный `/mnt/c` self-test подтвердил atomic no-replace и сохранение исходного JSON.
- В реальном r2 `failed.json` отсутствует, duplicate/stale conflicts=0. Request/ready/start/done/capture_ok присутствуют для всех вариантов.
- Host ownership был последовательным: один snapshot-агент за раз, каждый завершился rc=0 до запуска следующего. `capture_<variant>.lock` и owner JSON сохранены.

## Сервисы и ограничения

Исходно `skull-capture` и `skull-tts` были `active/running`; остановлены только они. Оба `start` в `finally` вернули 0, финальное состояние снова `active/running`. Полный restart, продовые файлы, режим, maintenance-флаг, endpoint, pairing и mute не менялись.

Это одна output-only серия на вариант при остановленных capture/tts. Повторные серии, reverse order, активный `skull-capture`, акустический выход и физический Bluetooth link остаются отдельными вопросами. Host loopback наблюдает только Windows mix.

Полные per-chunk timestamps, play() durations, `player.latency` и PulseAudio/RDP samples: `/mnt/c/Users/valer/AppData/Local/Temp/skull-wasapi-long-20261225-r2/wsl_playback_full.json` и `/mnt/c/Users/valer/AppData/Local/Temp/skull-wasapi-long-20261225-r2/wsl_playback_full.csv`. Полные host analyses: `capture_ok_<variant>.json` в том же каталоге. Компактные git-результаты: `research/bench/results/i15_wasapi_wsl_long_2026-12-25.json` и `research/bench/results/i15_wasapi_wsl_long_2026-12-25.csv`.
