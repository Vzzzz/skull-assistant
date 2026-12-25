# I-15 / T-066: active skull-capture / Windows host loopback, 2026-12-25

Серия active skull-capture остановлена до начала host capture; сохранённый direct baseline приведён только как исторический reference. Новые WAV/CSV не создавались; сохранённые записи отказов и метаданные остались в `C:\Users\valer\AppData\Local\Temp\skull-wasapi-active-20261225-r3`.

Исходный PCM: 22050 Гц, 1 кан., PCM16, SHA256 `a76d7e6db871da5115be011b7335c9524fb9a1b3139fb2191ad283065da2eb1b`. Перед подачей: усреднение каналов, линейная интерполяция в частоту endpoint и копирование mono во все каналы float32.

| Вариант | Статус | skull-capture | Запрошено, с | PCM render, с | Capture, с | Обнаружено/ожидалось | Совпало | Пропуски | Дубли | Дрейф, мс | Queue violations |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| direct | done | — | 600 | 600.08 | 600.35 | 24/24 | 24 | 0 | 0 | -2.086 | 0 |

## Endpoint и фактические буферы

- `direct`: **Наушники (WH-CH520)**, ID `{0.0.0.00000000}.{1c1fe437-9d0a-4d1c-ad1d-3484af01eef4}`, состояние `ACTIVE`, 48000 Гц, 2 кан., IEEE_FLOAT. Render buffer: запрошено 100.0 мс, фактически **4800 frames (100.0 мс)**. Capture buffer: запрошено 200.0 мс, фактически **9600 frames (200.0 мс)**. `GetStreamLatency`: render=0 HNS, capture=0 HNS.

## Задержка отправка → host loopback и телеметрия

| Вариант | n | Медиана, с | p95, с | Минимум, с | Максимум, с | Render padding median/max, frames | Capture padding median/max, frames | Capture stream latency median/max, HNS | Остаток QPC-модели RMS/max, мс | Capture discontinuities | Timestamp errors |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| direct | 24 | 0.271867 | 0.279738 | 0.191985 | 0.284671 | 4320.0/4800 | —/— | —/— | 4.945/8.574 | 1 | 0 |

Задержка получена по QPC `send` и модели `qpcPosition` capture-пакетов; разрешение сетки onset — 10 мс, окно анализа — 40 мс. Остаток QPC-модели приведён отдельно и входит в ограничение точности оценки. Нулевой `GetStreamLatency` выше — сохранённый ответ драйвера, а не измеренная сквозная задержка.

## Фактические команды

```powershell
C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\research\bench\wasapi_loopback.ps1 -Mode Direct -Variant direct -DurationSec 600 -ReadyTimeoutSec 60
```

## Сохранённая история отказов

- `wsl_smoke`: `без HRESULT` — Timed out waiting for source_ready.json at C:\Users\valer\AppData\Local\Temp\skull-wasapi-active-20261225-r3\source_ready.json

## Не запущено

- `wsl_50ms`: не запускался после отказа предыдущего варианта; последовательность остановлена.
- `wsl_none`: не запускался после отказа предыдущего варианта; последовательность остановлена.

## Проверки

```text
powershell.exe -NoProfile -ExecutionPolicy Bypass -File wasapi_loopback.ps1 -Help  [exit=0] inline C# compiled under Windows PowerShell 5.1
pytest tests/unit/test_wasapi_metrics.py tests/unit/test_wasapi_guard.py tests/unit/test_wasapi_wsl_playback.py  [exit=0] 44 passed, including explicit active-readiness acceptance and inactive rejection
python -m pytest  [exit=0] 655 passed
r3 wsl_smoke -CaptureServiceState active  [exit=1] Timed out waiting for source_ready.json at C:\Users\valer\AppData\Local\Temp\skull-wasapi-active-20261225-r3\source_ready.json
```

## WSL internal audio:mic

Статус: `not_received`. No audio:mic dump or WSL playback report appeared in the r3 shared directory
Причина: Timed out waiting for source_ready.json at C:\Users\valer\AppData\Local\Temp\skull-wasapi-active-20261225-r3\source_ready.json

Запрошенное состояние skull-capture: `active`; подтверждение: `False`. services_ready.json and source_ready.json were absent

## Ограничения

Loopback фиксирует только Windows mix. Слышимость, акустический выход и физический Bluetooth link по этим данным не оценивались. Результат не является измерением акустической или Bluetooth-задержки.
