# I-15 / T-066: Windows host loopback для WSL playback, 2026-12-25

Сохранённый direct baseline объединён с независимым shared-mode loopback capture WSL playback на фактическом default render endpoint. Отчёт построен offline-разбором сохранённых WAV/CSV; PCM/WAV и покадровая телеметрия остались в `C:\Users\valer\AppData\Local\Temp\skull-wasapi-long-20261225-r2`.

Исходный PCM: 22050 Гц, 1 кан., PCM16, SHA256 `a76d7e6db871da5115be011b7335c9524fb9a1b3139fb2191ad283065da2eb1b`. Перед подачей: усреднение каналов, линейная интерполяция в частоту endpoint и копирование mono во все каналы float32.

| Вариант | Статус | Запрошено, с | PCM render, с | Capture, с | Обнаружено/ожидалось | Совпало | Пропуски | Дубли | Дрейф, мс | Queue violations |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| direct | done | 600 | 600.08 | 600.35 | 24/24 | 24 | 0 | 0 | -2.086 | 0 |
| wsl_smoke | done | 10 | — | 13.31 | 1/— | 0 | 0 | 0 | — | — |
| wsl_none | done | 600 | — | 602.47 | 24/— | 0 | 0 | 0 | -2.086 | — |
| wsl_50ms | done | 600 | — | 600.62 | 24/— | 0 | 0 | 0 | -2.086 | — |

## Endpoint и фактические буферы

- `direct`: **Наушники (WH-CH520)**, ID `{0.0.0.00000000}.{1c1fe437-9d0a-4d1c-ad1d-3484af01eef4}`, состояние `ACTIVE`, 48000 Гц, 2 кан., IEEE_FLOAT. Render buffer: запрошено 100.0 мс, фактически **4800 frames (100.0 мс)**. Capture buffer: запрошено 200.0 мс, фактически **9600 frames (200.0 мс)**. `GetStreamLatency`: render=0 HNS, capture=0 HNS.
- `wsl_smoke`: **Наушники (WH-CH520)**, ID `{0.0.0.00000000}.{1c1fe437-9d0a-4d1c-ad1d-3484af01eef4}`, состояние `ACTIVE`, 48000 Гц, 2 кан., IEEE_FLOAT. Render buffer: запрошено 100.0 мс, фактически **4800 frames (100.0 мс)**. Capture buffer: запрошено 200.0 мс, фактически **9600 frames (200.0 мс)**. `GetStreamLatency`: render=0 HNS, capture=0 HNS.
- `wsl_none`: **Наушники (WH-CH520)**, ID `{0.0.0.00000000}.{1c1fe437-9d0a-4d1c-ad1d-3484af01eef4}`, состояние `ACTIVE`, 48000 Гц, 2 кан., IEEE_FLOAT. Render buffer: запрошено 100.0 мс, фактически **4800 frames (100.0 мс)**. Capture buffer: запрошено 200.0 мс, фактически **9600 frames (200.0 мс)**. `GetStreamLatency`: render=0 HNS, capture=0 HNS.
- `wsl_50ms`: **Наушники (WH-CH520)**, ID `{0.0.0.00000000}.{1c1fe437-9d0a-4d1c-ad1d-3484af01eef4}`, состояние `ACTIVE`, 48000 Гц, 2 кан., IEEE_FLOAT. Render buffer: запрошено 100.0 мс, фактически **4800 frames (100.0 мс)**. Capture buffer: запрошено 200.0 мс, фактически **9600 frames (200.0 мс)**. `GetStreamLatency`: render=0 HNS, capture=0 HNS.

Для WSL-вариантов render buffer относится только к инициализированному host client и не является внутренним буфером WSL/SoundCard/msrdc.

## Задержка отправка → host loopback и телеметрия

| Вариант | n | Медиана, с | p95, с | Минимум, с | Максимум, с | Render padding median/max, frames | Capture padding median/max, frames | Capture stream latency median/max, HNS | Остаток QPC-модели RMS/max, мс | Capture discontinuities | Timestamp errors |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| direct | 24 | 0.271867 | 0.279738 | 0.191985 | 0.284671 | 4320.0/4800 | —/— | —/— | 4.945/8.574 | 1 | 0 |
| wsl_smoke | 0 | — | — | — | — | —/— | 0.0/0.0 | 0.0/0.0 | 0.007/0.017 | 1 | 0 |
| wsl_none | 0 | — | — | — | — | —/— | 0.0/0.0 | 0.0/0.0 | 9.243/16.021 | 1 | 0 |
| wsl_50ms | 0 | — | — | — | — | —/— | 0.0/0.0 | 0.0/0.0 | 6.608/11.456 | 1 | 0 |

Задержка получена по QPC `send` и модели `qpcPosition` capture-пакетов; разрешение сетки onset — 10 мс, окно анализа — 40 мс. Остаток QPC-модели приведён отдельно и входит в ограничение точности оценки. Нулевой `GetStreamLatency` выше — сохранённый ответ драйвера, а не измеренная сквозная задержка.

Для серий с одним маркером дрейф не определён.

Для `wsl_smoke` handshake WSL не содержит помаркерных send-событий с QPC: expected_count, отправка → loopback и clock sync не вычисляются. Пропуски и дубли описывают только обнаруженную сетку capture.

Для `wsl_none` handshake WSL не содержит помаркерных send-событий с QPC: expected_count, отправка → loopback и clock sync не вычисляются. Пропуски и дубли описывают только обнаруженную сетку capture.

Для `wsl_50ms` handshake WSL не содержит помаркерных send-событий с QPC: expected_count, отправка → loopback и clock sync не вычисляются. Пропуски и дубли описывают только обнаруженную сетку capture.

## Фактические команды

```powershell
C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\research\bench\wasapi_loopback.ps1 -Mode Direct -Variant direct -DurationSec 600 -ReadyTimeoutSec 60
powershell.exe -NoProfile -ExecutionPolicy Bypass -File C:/Users/valer/AppData/Local/Temp/skull-wasapi-long-20261225-r2/agent_snapshot/wasapi_loopback.ps1 -Mode Capture -Variant wsl_smoke -WorkDir C:/Users/valer/AppData/Local/Temp/skull-wasapi-long-20261225-r2 -ReadyTimeoutSec 600 -RequestTimeoutSec 60 -PlaybackTimeoutSec 120 -DrainSec 2
powershell.exe -NoProfile -ExecutionPolicy Bypass -File C:/Users/valer/AppData/Local/Temp/skull-wasapi-long-20261225-r2/agent_snapshot/wasapi_loopback.ps1 -Mode Capture -Variant wsl_none -WorkDir C:/Users/valer/AppData/Local/Temp/skull-wasapi-long-20261225-r2 -ReadyTimeoutSec 600 -RequestTimeoutSec 60 -PlaybackTimeoutSec 800 -DrainSec 2
powershell.exe -NoProfile -ExecutionPolicy Bypass -File C:/Users/valer/AppData/Local/Temp/skull-wasapi-long-20261225-r2/agent_snapshot/wasapi_loopback.ps1 -Mode Capture -Variant wsl_50ms -WorkDir C:/Users/valer/AppData/Local/Temp/skull-wasapi-long-20261225-r2 -ReadyTimeoutSec 600 -RequestTimeoutSec 60 -PlaybackTimeoutSec 800 -DrainSec 2
powershell.exe -NoProfile -ExecutionPolicy Bypass -File C:/Users/valer/git/skull-assistant/research/bench/wasapi_loopback.ps1 -Mode Capture -Variant wsl_smoke -WorkDir C:/Users/valer/AppData/Local/Temp/skull-wasapi-long-20261225 -ReadyTimeoutSec 30 -RequestTimeoutSec 30 -PlaybackTimeoutSec 180
```

## Сохранённая история отказов

- `wsl_smoke`: попытка отклонена offline-анализом — обнаружено 0 маркеров при ожидаемых None, пропуски=0, дубли=0; Offline marker analysis failed with exit code 3; see C:\Users\valer\AppData\Local\Temp\skull-wasapi-long-20261225\capture_ok_wsl_smoke.json and failed_wsl_smoke.json.
  Повторный host capture использовал stale playback_start/playback_done и перезаписал WAV принятого smoke нулевыми frames. Исходный успешный JSON сохранён в wsl_playback_full.json и журнале задания; длинные варианты остановлены.

## Проверки

```text
powershell.exe -NoProfile -ExecutionPolicy Bypass -File wasapi_loopback.ps1 -Help  [exit=0] inline C# compiled under Windows PowerShell 5.1
pytest tests/unit/test_wasapi_guard.py -vv  [exit=0] 2 passed; competing Capture rc=4 duplicate_capture; first-owner metadata/WAV SHA256 and mtimes unchanged; completed-result idempotency and stale start/done rejection passed
pytest tests/unit/test_wasapi_metrics.py tests/unit/test_wasapi_guard.py  [exit=0] 21 passed
python -m pytest  [exit=0] 632 passed; earlier global subprocess mock interception was isolated with REAL_RUN/REAL_POPEN
r2 wsl_smoke repeated Capture invocation  [exit=0] existing accepted capture_ok returned idempotently; no recomputation or new capture
r2 wsl_50ms competing Capture invocation  [exit=4] duplicate_capture conflict; existing owner PID 25956 continued; no retry
```

## Ограничения

Loopback фиксирует только Windows mix. Слышимость, акустический выход и физический Bluetooth link по этим данным не оценивались. Результат не является измерением акустической или Bluetooth-задержки.
