# Исправление maintenance-флага в `skull-stand.sh status`

## Scope и причина

- BASE: `d6b23b097b6653460b828c1d6cf430ee7dfb9821`.
- Ветка: `fix/T-066-maintenance-status`.
- Канонический путь юнитов: `/mnt/c/Users/valer/.skull-maintenance`; он отсутствует.
- WSL-local `/home/valeriy/.skull-maintenance` существует, но не является условием установленных юнитов.

`status` теперь получает canonical path через `deploy/systemd/maint_flag.sh` и проверяет именно его. Ошибка или пустой ответ resolver дают понятную диагностическую ошибку с кодом 2 вместо ложного «флага нет». `service` и `normal` не изменены и продолжают использовать `$HOME/.skull-maintenance` на стороне Windows.

## Offline-тесты

До исправления: **2 failed, 2 passed** — canonical absent + WSL-local present и resolver failure воспроизведены. После исправления:

```text
tests/unit/test_stand_status.py: 4 passed, 1 warning in 0.11s
```

Покрыты:

1. Canonical absent + WSL-local present → `флаг сервисного режима: нет`.
2. Canonical present + WSL-local present → `ЕСТЬ`.
3. Resolver failure → ошибка, нет ложного `нет`, WSL stub не вызывается.
4. `service`/`normal` создают/удаляют только временный `$HOME/.skull-maintenance`; canonical fixture сохраняется.

Все команды в тестах — stubs во временных каталогах. Реальные systemd, WSL, PowerShell, модели и аудиоустройства из тестов не вызываются.

## Проверки

```text
bash -n deploy/stand/skull-stand.sh: exit 0
.venv/bin/pytest -q: exit 0
.venv/bin/python -m pytest -o addopts= -q tests/unit: 610 passed, 1 warning in 1.73s
git diff --check: чисто
```

## Реальный read-only вызов изнутри WSL

Команда: `deploy/stand/skull-stand.sh status`.

Фактический код: **3**. Первая строка теперь верна: `флаг сервисного режима: нет`. Код 3 вызван текущим состоянием WH-CH520/PulseAudio и не связан с исправлением resolver.

Фактический вывод:

```text
флаг сервисного режима: нет
  NAME            STATE           VERSION
* Ubuntu-22.04    Running         2
  Ubuntu-24.04    Stopped         2
  UNIT                     LOAD   ACTIVE     SUB          DESCRIPTION
  skull-brain.service      loaded active     running      Skull: brain (llama-server)
  skull-dispatcher.service loaded active     running      Skull: mode dispatcher (D-030): residents of mode:current by the manifests, cmd:mode -> switch A/B
  skull-embed.service      loaded active     running      Skull: llama-server embedder for brain memory (CPU build)
  skull-llm.service        loaded active     running      Skull: llama-server for brain (VLM + mmproj, GPU)
  skull-stt.service        loaded active     running      Skull: speech-to-text (GigaAM v3 CTC, sherpa-onnx) + voice id
  skull-vision.service     loaded activating auto-restart Skull: vision (gaze trigger, camera)
  skull-wakeword.service   loaded active     running      Skull: wake word detector
  skull.target             loaded active     active       Skull: all stand services (capture, wakeword, stt, brain, tts, vision) + the mode dispatcher

LOAD   = Reflects whether the unit definition was properly loaded.
ACTIVE = The high-level unit activation state, e.g. generalization of SUB.
SUB    = The low-level unit activation state, values depend on unit type.
8 loaded units listed. Pass --all to see loaded but inactive units, too.
To show all installed unit files use 'systemctl list-unit-files'.
ollama: active
NAME    ID    SIZE    PROCESSOR    CONTEXT    UNTIL
Windows: вывод по умолчанию — Наушники (WH-CH520); ввод — Набор микрофонов (Realtek(R) Audio)
Windows: закрепление msrdc.exe (DefaultEndpoint) — 94a322bb_0: ключ есть, устройств в нём нет
ЗВУК WSLg уходит в Наушники (WH-CH520) (I-15): закрепи msrdc.exe за динамиками или отключи устройство
звук WSLg завис (I-15): нужен wsl --shutdown
```

WSL-local файл не изменился:

```text
before/after: size=0, mtime=1795006203
SHA256 before/after: e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855
```

Никакие юниты не запускались и не останавливались, режим и оборудование не менялись. Полный restart, merge и push не выполнялись.

## Повторная приёмка: resolver и test -e через WSL

После замечания ядра `status` больше не вызывает resolver и `test -e` на стороне Git Bash. Обе операции идут через `wslq`:

1. `wslq "cd $PROJECT && deploy/systemd/maint_flag.sh"` получает canonical path;
2. `wslq "test -e $STATUS_FLAG_Q"` проверяет его внутри WSL;
3. ошибка или пустой ответ resolver по-прежнему дают диагностическую ошибку, а не «флага нет».

`service`/`normal` не изменены.

### Обновлённые offline-проверки

Host resolver в stub всегда возвращает 99 и создаёт marker при вызове. WSL stub независимо возвращает canonical path и выполняет existence check. Marker host resolver остаётся отсутствующим во всех сценариях status.

```text
Focused tests/unit/test_stand_status.py: 5 passed, 1 warning in 0.14s
.venv/bin/pytest -q: exit 0
Visible full counter: 611 passed, 1 warning in 1.58s
bash -n deploy/stand/skull-stand.sh: exit 0
git diff --check: чисто
```

### Реальный вызов изнутри WSL

Команда: `deploy/stand/skull-stand.sh status`. Фактический код: **0**. Во время этого вызова endpoint — Realtek, PulseAudio отвечает `звук ok`, поэтому прежний код 3 не возник.

```text
флаг сервисного режима: нет
  NAME            STATE           VERSION
* Ubuntu-22.04    Running         2
  Ubuntu-24.04    Stopped         2
  UNIT                     LOAD   ACTIVE     SUB          DESCRIPTION
  skull-brain.service      loaded active     running      Skull: brain (llama-server)
  skull-capture.service    loaded active     running      Skull: audio capture to Redis
  skull-dispatcher.service loaded active     running      Skull: mode dispatcher (D-030): residents of mode:current by the manifests, cmd:mode -> switch A/B
  skull-embed.service      loaded active     running      Skull: llama-server embedder for brain memory (CPU build)
  skull-llm.service        loaded active     running      Skull: llama-server for brain (VLM + mmproj, GPU)
  skull-stt.service        loaded active     running      Skull: speech-to-text (GigaAM v3 CTC, sherpa-onnx) + voice id
  skull-tts.service        loaded active     running      Skull: text-to-speech (piper + sox)
  skull-vision.service     loaded activating auto-restart Skull: vision (gaze trigger, camera)
  skull-wakeword.service   loaded active     running      Skull: wake word detector
  skull.target             loaded active     active       Skull: all stand services (capture, wakeword, stt, brain, tts, vision) + the mode dispatcher

LOAD   = Reflects whether the unit definition was properly loaded.
ACTIVE = The high-level unit activation state, i.e. generalization of SUB.
SUB    = The low-level unit activation state, values depend on unit type.
10 loaded units listed. Pass --all to see loaded but inactive units, too.
To show all installed unit files use 'systemctl list-unit-files'.
ollama: active
NAME    ID    SIZE    PROCESSOR    CONTEXT    UNTIL
Windows: вывод по умолчанию — Динамики (Realtek(R) Audio); ввод — Набор микрофонов (Realtek(R) Audio)
Windows: закрепление msrdc.exe (DefaultEndpoint) — 94a322bb_0: ключ есть, устройств в нём нет
звук ok
```

### Реальный вызов из Git Bash

Использован Git Bash `/mnt/c/Program Files/Git/bin/bash.exe` над текущей WSL-копией через UNC, без изменения Windows-зеркала:

```bash
/mnt/c/Program\ Files/Git/bin/bash.exe -lc 'cd "//wsl.localhost/Ubuntu-22.04/home/valeriy/skull-assistant" && deploy/stand/skull-stand.sh status'
```

Фактический код: **0**. Первая строка — `флаг сервисного режима: нет`.

```text
флаг сервисного режима: нет
  NAME            STATE           VERSION
* Ubuntu-22.04    Running         2
  Ubuntu-24.04    Stopped         2
  UNIT                     LOAD   ACTIVE     SUB          DESCRIPTION
  skull-brain.service      loaded active     running      Skull: brain (llama-server)
  skull-capture.service    loaded active     running      Skull: audio capture to Redis
  skull-dispatcher.service loaded active     running      Skull: mode dispatcher (D-030): residents of mode:current by the manifests, cmd:mode -> switch A/B
  skull-embed.service      loaded active     running      Skull: llama-server embedder for brain memory (CPU build)
  skull-llm.service        loaded active     running      Skull: llama-server for brain (VLM + mmproj, GPU)
  skull-stt.service        loaded active     running      Skull: speech-to-text (GigaAM v3 CTC, sherpa-onnx) + voice id
  skull-tts.service        loaded active     running      Skull: text-to-speech (piper + sox)
  skull-vision.service     loaded activating auto-restart Skull: vision (gaze trigger, camera)
  skull-wakeword.service   loaded active     running      Skull: wake word detector
  skull.target             loaded active     active       Skull: all stand services (capture, wakeword, stt, brain, tts, vision) + the mode dispatcher

LOAD   = Reflects whether the unit definition was properly loaded.
ACTIVE = The high-level unit activation state, i.e. generalization of SUB.
SUB    = The low-level unit activation state, values depend on unit type.
10 loaded units listed. Pass --all to see loaded but inactive units, too.
To show all installed unit files use 'systemctl list-unit-files'.
ollama: active
NAME    ID    SIZE    PROCESSOR    CONTEXT    UNTIL
Windows: вывод по умолчанию — Динамики (Realtek(R) Audio); ввод — Набор микрофонов (Realtek(R) Audio)
Windows: закрепление msrdc.exe (DefaultEndpoint) — 94a322bb_0: ключ есть, устройств в нём нет
звук ok
```

Ни один из вызовов не изменял юниты, флаги, режим или оборудование. Полный restart, merge и push не выполнялись.


## Независимая приёмка ядра, 2026-12-25

На точном `7cfad122e2b3445a14ccb017e9d81657f37447d2` независимо повторены:

- полный suite: **611 passed in 1.65s**;
- `bash -n deploy/stand/skull-stand.sh`: успешно;
- `git diff --check`: чисто, после проверок дерево чистое;
- реальный `deploy/stand/skull-stand.sh status` изнутри WSL: код 0, первая строка `флаг сервисного режима: нет`;
- тот же текст скрипта из Git Bash через `git show ... | bash -s -- status`: код 0, первая строка `флаг сервисного режима: нет`.

В обеих проверках WSL-local `/home/valeriy/.skull-maintenance` существует, canonical Windows-флаг отсутствует. Это подтверждает корректность резолвера и existence check через `wslq` в обеих средах. Исправление влито в `main` merge `4e25e42`.
