# T-068: offline-дефекты TTS/capture

Дата: 2026-12-11. Работа только с кодом и mocks: аудиоустройства, сервисы, GPU, Jetson и участие владельца не использовались.

## Фиксация

- BASE / `origin/main`: `f5a6cd98c6aff6d5d6f82869ac498e51527c7718`.
- Ветка: `feat/T-068-offline-audio`, отдельный worktree `/home/valeriy/skull-assistant-t068`.
- Итоговый HEAD и `git show --stat` указываются в отчёте ядру после commit.
- Изменены только `services/tts/speaker.py`, `services/audio_capture/capture.py`, `tests/unit/test_tts_audio.py`, `tests/unit/test_capture_audio.py` и этот результат.

## Сначала failing, затем зелёный

На исходном BASE тесты дали **7 failed**: 5 TTS и 2 capture. Перед этим были исправлены только ошибки самих заглушек (`with`-контексты и fake WAV); финальный failing-прогон воспроизводит именно дефекты:

- `texts.maxsize=0` вместо 64;
- быстрый synth завершился при 50 уже заполненных PCM-слотах вместо блокировки;
- `tts:speaking` истёк во время блокирующего `play()`;
- SFX/речь дали гоночный порядок `rid → sfx` вместо `sfx → rid`;
- `mode done` остановил активный net SFX;
- capture не сообщил rolling/zero-метрики;
- Redis создавался без конечных connect/socket timeouts.

После правок и добавления параметра FX on/off: **8 новых tests passed**.

## Дефект → правка → тест → ограничение

| Дефект | Правка | Проверка | Ограничение доказательства |
|---|---|---|---|
| Неограниченные `texts`/`pcm`, нет backpressure | `texts=maxsize 64`, `pcm=maxsize 50`; блокирующий `put` сохранён | Очереди ограничены; synth с быстрым fake voice блокируется на полном PCM; после освобождения два chunks и sentinel сохраняют `reply_id/seq` и порядок; FX off/on | Не измеряет реальную память Piper/SoX или задержку живого диалога |
| TTL истекает внутри `play()` | Независимый daemon heartbeat продлевает существующий `tts:speaking` каждые `TTL/3`; при выходе heartbeat останавливается | Fake player заблокирован на 80 мс при TTL 40 мс: флаг остаётся установленным | Проверена логика Redis TTL, не слышимый звук |
| `first_audio` до записи, `end` по номинальной длительности | Публикация `first_audio` после возврата `play()`; `until = returned_at + player.latency`; sentinel использует этот остаток | Fake `latency=0.35 с`: `first_audio >= returned_at` с учётом формата 1 мс; `end = returned_at + 0.35 с` | Это оценка конца буфера PulseAudio, не акустическая метка; drain при закрытии не измерялся |
| SFX check-then-act конкурирует с synth | Общий `pcm_lock` на проверку/вставку; все PCM-куски речи проходят через тот же порядок | Детерминированная вставка synth между проверкой и `put`: исходный порядок `rid,sfx`; исправленный `sfx,rid` | Доказан порядок сообщений, не sample-level mixing |
| `mode done` может остановить net SFX | Общий `sfx_lock`; mode действует только на transition, net done — только на net; hold останавливает только transition | Последовательность `net begin → mode done`: net остаётся активным | Живой SFX-гейт не выполнялся |
| Средняя с самого старта скрывает деградацию | Скользящее окно 10 с по завершённым кадрам | Fake-серия: 50 кадров по 0,03 с, затем 50 по 0,23 с и `xadd +0,5 с`; lifetime 0,22x, rolling 0,13x | Синтетические часы, не запись микрофона |
| Нулевые куски и паузы не видны | `zero`, текущий/максимальный `zero_run`, `pauses`, `max_gap_s` | 5 нулевых кусков, максимум 3 подряд, текущий 0; `max_gap_s=0,73`; следующий `record` идёт после возврата blocking `xadd` | Ноль — только диагностический кандидат, не доказанная hole в PulseAudio |
| Неограниченное ожидание Redis | `socket_connect_timeout=2,0`, `socket_timeout=2,0` | Fake Redis фиксирует оба конечных значения | Не проверяет поведение systemd после реального network timeout |

Docstrings обновлены: возврат `play()` означает запись в PulseAudio; `first_audio/end` не являются независимыми акустическими метками. Имена событий, поля `audio:mic`, `BLOCK`, `blocksize`, манифесты и другие продовые файлы не изменялись.

## Команды и фактические результаты

Worktree не содержит игнорируемый `.venv`, поэтому использован существующий интерпретатор основной рабочей копии; ничего в него не устанавливалось.

```bash
/home/valeriy/skull-assistant/.venv/bin/python -m py_compile \
  services/tts/speaker.py services/audio_capture/capture.py \
  tests/unit/test_tts_audio.py tests/unit/test_capture_audio.py
# Успешно.

/home/valeriy/skull-assistant/.venv/bin/pytest -o addopts='' -q \
  tests/unit/test_tts_audio.py tests/unit/test_capture_audio.py
# До правок: 7 failed. После правок: 8 passed.

/home/valeriy/skull-assistant/.venv/bin/pytest -q
# Зелёный.

/home/valeriy/skull-assistant/.venv/bin/pytest -o addopts='' -q
# 543 passed, 1 warning in 1.40s.

git diff --check
# Чисто.
```

Единственное предупреждение при запуске с переопределённым `addopts` — deprecated API плагина `anyio`; штатный проектный запуск его отключает. Посторонние тесты и зависимости не менялись.

## Итог и следующий шаг

Все четыре группы аудита №7–10 покрыты mocks и минимальными правками. Это **не доказательство акустического исправления I-15**. Следующий шаг — отдельный живой гейт после приёмки кода: очереди/TTL/SFX и захват проверить на стенде без изменения blocksize, с сохранением прежней методики T-066.

Merge, rebase и изменения main не выполнялись. Разрешён только push `feat/T-068-offline-audio`.
