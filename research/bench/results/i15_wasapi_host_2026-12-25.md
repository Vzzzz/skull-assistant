# I-15 / T-066: нативный Windows WASAPI host, 2026-12-25

Замер выполнен через shared-mode render и shared-mode loopback на фактическом default render endpoint. Отчёт построен offline-разбором сохранённых WAV/CSV; PCM/WAV и покадровая телеметрия остались в `%TEMP%\skull-wasapi`.

Исходный PCM: 22050 Гц, 1 кан., PCM16, SHA256 `a76d7e6db871da5115be011b7335c9524fb9a1b3139fb2191ad283065da2eb1b`. Перед подачей: усреднение каналов, линейная интерполяция в частоту endpoint и копирование mono во все каналы float32.

| Вариант | Статус | Запрошено, с | PCM render, с | Capture, с | Обнаружено/ожидалось | Совпало | Пропуски | Дубли | Дрейф, мс | Queue violations |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| direct_smoke | done | 10 | 10.08 | 10.41 | 1/1 | 1 | 0 | 0 | 0.000 | 0 |
| direct | done | 600 | 600.08 | 600.35 | 24/24 | 24 | 0 | 0 | -2.086 | 0 |

## Endpoint и фактические буферы

- `direct_smoke`: **Наушники (WH-CH520)**, ID `{0.0.0.00000000}.{1c1fe437-9d0a-4d1c-ad1d-3484af01eef4}`, состояние `ACTIVE`, 48000 Гц, 2 кан., IEEE_FLOAT. Render buffer: запрошено 100.0 мс, фактически **4800 frames (100.0 мс)**. Capture buffer: запрошено 200.0 мс, фактически **9600 frames (200.0 мс)**. `GetStreamLatency`: render=0 HNS, capture=0 HNS.
- `direct`: **Наушники (WH-CH520)**, ID `{0.0.0.00000000}.{1c1fe437-9d0a-4d1c-ad1d-3484af01eef4}`, состояние `ACTIVE`, 48000 Гц, 2 кан., IEEE_FLOAT. Render buffer: запрошено 100.0 мс, фактически **4800 frames (100.0 мс)**. Capture buffer: запрошено 200.0 мс, фактически **9600 frames (200.0 мс)**. `GetStreamLatency`: render=0 HNS, capture=0 HNS.

## Задержка отправка → host loopback и телеметрия

| Вариант | n | Медиана, с | p95, с | Минимум, с | Максимум, с | Padding median/max, frames | Остаток QPC-модели RMS/max, мс | Capture discontinuities | Timestamp errors |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| direct_smoke | 1 | 0.158710 | 0.158710 | 0.158710 | 0.158710 | 4320.0/4320 | 26.459/45.890 | 1 | 0 |
| direct | 24 | 0.271867 | 0.279738 | 0.191985 | 0.284671 | 4320.0/4800 | 4.945/8.574 | 1 | 0 |

Задержка получена по QPC `send` и модели `qpcPosition` capture-пакетов; разрешение сетки onset — 10 мс, окно анализа — 40 мс. Остаток QPC-модели приведён отдельно и входит в ограничение точности оценки. Нулевой `GetStreamLatency` выше — сохранённый ответ драйвера, а не измеренная сквозная задержка.

В обеих принятых сериях единственный `AUDCAP_BUFFERFLAGS_DATA_DISCONTINUITY` записан в первом capture-пакете (`flags=3`: discontinuity + silent); последующих discontinuity и timestamp errors нет. Счётчик сохранён без обнуления.

Для smoke с одним маркером дрейф не определён; его p95 описывает одну наблюдаемую задержку, а не распределение длительной серии.

## Фактические команды

```powershell
C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\research\bench\wasapi_loopback.ps1 -Mode Direct -Variant direct_smoke -DurationSec 10 -ReadyTimeoutSec 1800
C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\research\bench\wasapi_loopback.ps1 -Mode Direct -Variant direct -DurationSec 600 -ReadyTimeoutSec 60
C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\research\bench\wasapi_loopback.ps1 -Mode Direct -Variant direct_smoke -DurationSec 10 -ReadyTimeoutSec 1800
C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\research\bench\wasapi_loopback.ps1 -Mode Capture -Variant wsl_smoke -ReadyTimeoutSec 60 -PlaybackTimeoutSec 1200
```

## Сохранённая история отказов

- `direct_smoke`: попытка отклонена offline-анализом — обнаружено 2 маркеров при ожидаемых 1, пропуски=0, дубли=1.
  Первая попытка обрезала источник на 10.000042 с и завернулась в неполный маркер (start=10.1, duration=0.14 с). После исправления загрузки `duration + 1 s` выполнена отдельная принятая smoke-серия. Исходники отклонённой попытки сохранены вне git в `attempts/direct_smoke_wrap`.
- `wsl_smoke`: `без HRESULT` — wait playback_start_wsl_smoke.json; timeout 1200 s

## Не запущено

- `wsl_none`: не запускался после отказа предыдущего варианта; последовательность остановлена.
- `wsl_50ms`: не запускался после отказа предыдущего варианта; последовательность остановлена.

## Проверки

```text
powershell -NoProfile -ExecutionPolicy Bypass -File .\research\bench\wasapi_loopback.ps1 -Help  [exit=0] inline C# compiled under Windows PowerShell 5.1
powershell -NoProfile -ExecutionPolicy Bypass -File .\research\bench\wasapi_loopback.ps1 -Mode Probe  [exit=0] WH-CH520 ACTIVE; shared render and loopback initialized; no playback
python -m py_compile research/bench/wasapi_metrics.py  [exit=0] ok
python -m pytest -q tests/unit/test_wasapi_metrics.py  [exit=0] 18 passed
wsl.exe -- bash -lc 'cd /mnt/c/Users/valer/git/skull-assistant && $HOME/skull-assistant/.venv/bin/python -m pytest -q'  [exit=0] 629 passed
git diff --check  [exit=0] clean
```

## Ограничения

Loopback фиксирует только Windows mix. Слышимость, акустический выход и физический Bluetooth link по этим данным не оценивались. Результат не является измерением акустической или Bluetooth-задержки.
