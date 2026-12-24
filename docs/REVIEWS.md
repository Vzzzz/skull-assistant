# Независимые ревью

## R-001 · 08c4f02..eb955b9 · 2026-12-24

**Приёмка ядра 2026-12-24: отчёт принят.** Диапазон `08c4f023b8f27986b0c33f6c19e2cb493a202c58..eb955b9efd5acbf021e1c6e45954ec4de56de542` охватывает рабочие коммиты T-044…T-050 без посторонних изменений. Ядро сверило findings с кодом на `eb955b9`: 12 findings, из них 10 важных и 2 мелких; блокеров нет. Это подтверждённые дефекты кода и пробелы тестов, а не доказанные причины слышимых аудиодефектов. Упомянутые ниже 535 passed получены ревьюером на дереве `28bcb62`, поэтому не являются результатом полного pytest на актуальном `main`.

**Ответ ядра на вопрос 1:** `never_evict` не означает «можно не поднимать остановленный wake word». Если юнит `enabled`, но `inactive`, reconcile обязан его поднять. Административно `disabled` юнит остаётся вне управления диспетчера. Оба случая нужно покрыть тестами; валидатор должен разрешать `never_evict: true` только wake word/KWS.

Исправления production-кода поставлены в **T-069**, новые длинные аудиозамеры — в **T-070**, измерение Windows/WASAPI — в автономный этап **T-066**. На момент приёмки production-код не изменялся.

### Отчёт ревьюера

Проверен указанный диапазон по `git show`/`git diff`; строки ниже относятся к `eb955b9`. Offline-проверка рабочего дерева `28bcb62`: **535 тестов passed** (`pytest -q -p no:cacheprovider`, без записи bytecode и pytest-cache). `python -m core.manifests --target stand`: режимы A/B/C в бюджете; сами манифесты между `eb955b9` и рабочим деревом не различаются. Сервисы, модели, аудиоустройства и GPU не запускались.

### Findings

| № | Файл:строка | Подтверждение и возможный механизм дефекта | Нарушенное правило / решение | Вес |
|---|---|---|---|---|
| 1 | `core/dispatcher.py:50-51`; `deploy/stand/skull-restart.sh:59,67,74,91` | `systemctl` вызывается через `subprocess.run()` без `timeout`; в restart также без тайм-аута выполняются `systemctl stop/kill/start` и `ollama stop`. Зависший вызов останавливает переход или restart до начала контрольных циклов 30/120 с; TTL `mode:transition` при этом может истечь. Дополнительно цикл `skull-restart.sh:77-79` делает 60 проверок `pactl`, каждая до 5 с плюс `sleep 1`, поэтому его комментарий «до 60 с» не является верхней границей. | REVIEWER §4: любой подпроцесс — с тайм-аутом; T-044 шаг 3 и T-047 шаг 1: ограниченные фазы перехода/restart. | важно |
| 2 | `core/dispatcher.py:256-270`, `core/dispatcher.py:231-251` | `mode:cmd_last` сохраняется **до** `switch()`. Если диспетчер умрёт после строки 262, при рестарте команда уже не читается; `reconcile()` удаляет `mode:transition` и создаёт события с новым `rc-*` ID. Для исходного запроса brain не получит `done`/`failed` и завершит ожидание по тайм-ауту, даже если reconcile позже поднимет целевой режим. Во время reconcile brain также может не увидеть защитный флаг перехода. | REVIEWER §3: рестарт диспетчера посреди операции; T-046 gate-fix: команда при рестарте не должна теряться; T-044 шаг 3: события по ID и откат. | важно |
| 3 | `services/brain/responder.py:67,194-200,305-308` | `pending` и текст отложенного вопроса существуют только в памяти brain; чтение `events:mode` начинается с `$`. При смерти brain после `ask_mode()` отложенный вопрос и ID запроса теряются, а уже записанное событие завершения не перечитывается. После рестарта вопрос не будет отправлен модели B. | T-046 шаг 1: после `done` задать отложенный вопрос; REVIEWER §3: рестарт brain посреди операции. | важно |
| 4 | `services/brain/responder.py:113-135,345-367,445` | Основной `chat_stream()` не обёрнут в обработку `requests.RequestException`, в отличие от router/duck/gaze/memory. Переход, начатый вручную после проверки `mode:transition`, либо смерть llama-server во время запроса приведут к необработанному исключению и завершению brain; текущий ответ и in-memory состояние теряются. | REVIEWER §4: смерть зависимости — деградация, `Restart=on-failure` не заменяет обработку; T-044: brain живёт при смене модели и не должен вызывать её в переходе. | важно |
| 5 | `core/dispatcher.py:266-268,273-295` | Stale-команда создаёт `failed` с обычным request ID. `ask()` немедленно завершает `failed` только с суффиксом `-rb`; для stale он печатает `rolling back...`, хотя rollback не запускался, и ждёт общий тайм-аут (по умолчанию 300 с). Подтверждено на fakeredis: после `failed` управление вернулось лишь через ветку `timeout`. | T-046 gate-fix: старая команда должна получить `failed`, а не выполняться позднее; CLI `skull-mode.sh` использует именно `ask()`. | мелочь |
| 6 | `core/manifests.py:100-106` | Валидатор проверяет количество `never_evict` и их резидентность, но не принадлежность к wake word/KWS. In-memory проверка: `wakeword.never_evict=false`, `audio_capture.never_evict=true` → `problems(...) == []`. В такой принятой конфигурации wakeword можно дополнительно перевести в `evacuated`, и инвариант будет защищать другой сервис. | ROADMAP §2: `never_evict: true` только у KWS; AGENTS: wake word/KWS не выгружается; T-044 шаги 1 и 3г. | важно |
| 7 | `core/manifests.py:23-24,91-94`; `core/dispatcher.py:132-145` | Контракт и валидатор принимают `serialize-kill` и `start-restore-queue`, а диспетчер для обоих выбрасывает `NotImplementedError`. Проверка на копии манифестов в памяти: STT с этой парой lifecycle проходит `problems()` без ошибок. Такой валидный манифест откажет на реальном переходе и вызовет rollback. | ROADMAP §2 и D-030: диспетчер применяет lifecycle из манифеста; T-044 шаг 3. | важно |
| 8 | `deploy/stand/skull-restart.sh:83-85`; `services/tts/speaker.py:47,179-185`; `services/brain/responder.py:194-200` | Restart удаляет `mode:transition`, `mode:llm`, `tts:speaking`, но не `tts:sfx_hold`. TTS при любом `done`/`failed`/`noop` удаляет существующий hold без сравнения значения ключа с ID перехода. Оставшийся после прерванного запроса ключ (TTL 300 с) может удержать щелчки после следующего, в том числе ручного, перехода до 30 с, хотя brain для него реплику не обещал. | T-046 хвост: hold относится к конкретному запросу brain и будущей реплике; REVIEWER §3: TTL и рестарт посреди операции. | важно |
| 9 | `services/tts/speaker.py:59-61,86-90` | `sox` запускается без `timeout`; `pending -= 1` выполняется только после возврата подпроцесса. Зависший `sox` остановит синтез всех последующих предложений и оставит очередь незавершённой, без нового PCM для плеера. | REVIEWER §4: тайм-аут любого подпроцесса и деградация при смерти зависимости. | важно |
| 10 | `services/tts/speaker.py:93-96,123,154-165` | `play()` работает в daemon-потоке без обработки исключений и пересоздания SoundCard/PulseAudio stream. При исключении в `default_speaker()`, `player()` или `player.play()` завершится только поток; основной процесс продолжит читать `events:reply` и ставить текст в очереди. Юнит останется живым, а ответы будут расходоваться без звука до внешнего перезапуска. | REVIEWER §4: отказ аудиозависимости должен быть обработан; T-047/I-15 фиксируют такой класс отказа WSLg. | важно |
| 11 | `tests/unit/test_dispatcher.py:9-18` | Для диспетчера есть только тест `socket_timeout is None` и тест функции возраста stream ID. Правила GPU-first, неприкосновенности KWS, hash-условия restore, фаз rollback, reconcile и смерти после `mode:cmd_last` тестами не покрыты; у responder/TTS нет тестов restart/hold и отказа зависимости. Живой гейт подтвердил конкретный прогон, но регрессионного барьера для этих правил нет. | REVIEWER §5: нужен тест правила карточки, а не только реализации; T-044 шаги 3/6 и T-046 gate-fix. | важно |
| 12 | `core/modes.py:48-50,80-86` | `_content()` требует минимум два содержательных слова. Прямой вызов для `Подумай как следует: почему?` дал `deferred_question(...) == ''`: односложный вопрос отбрасывается, и brain вместо ответа B произнесёт «Ну, думаю. Спрашивай.». Тестовые примеры содержат только многословные остатки. | T-046 шаг 1: остаток фразы после триггера — отложенный вопрос; минимум в два слова карточкой не введён. | мелочь |

**Итого: 12 findings — блокеров 0, важно 10, мелочей 2.**

### Что сделано хорошо

- Манифесты содержат измеренные пики и `measured_on`; голосовой стек и embedder имеют `cuda_context: false`, embedder оставлен resident в B, wakeword — единственный `never_evict` и resident во всех режимах. Суммы стенда проходят валидацию: A — 3804 МБ VRAM / 2217 МБ RAM, B — 6624 / 2016.
- Правила входа/выхода B, T-049 и T-050 вынесены в чистые функции и проверены примерами из решений ядра: повелительная форма, запрет одиночного «достаточно», пороги окна, prior по очерёдности и regression на короткий `other`, не включающий `bcast`.
- У HTTP-вызовов диспетчера и brain заданы тайм-ауты; у `mode:transition`, `tts:speaking`, `tts:end`, `tts:sfx_hold` есть TTL. Сохранение слота связано с хэшем истории, ошибки save/restore не мешают текстовому переносу истории, а отказ перехода имеет rollback и события фаз.
- В изменениях не найдено `eval`/`shell=True` на внешнем вводе; режимы restart ограничены списком A/B, аргументы подпроцессов передаются массивами.

### Вопросы ядру

1. Инвариант `never_evict` при reconcile означает только запрет остановки или также обязанность поднять wakeword, если юнит уже `inactive`? Сейчас `Dispatcher.managed()` и `reconcile()` полностью пропускают такой сервис (`core/dispatcher.py:111-112,238-242`), поэтому остановленный wakeword диспетчером не поднимается.

### WSL audio

#### Подтверждённая архитектура

Для прода в проверяемом диапазоне выход строится так: `services/brain/responder.py` публикует текст → `services/tts/speaker.py` синтезирует PCM и вызывает SoundCard (`speaker.py:93-123` на `eb955b9`) → Linux/PulseAudio-клиент подключается к PulseAudio **системного дистрибутива WSLg** через спроецированный socket/`PULSE_SERVER` → sink plugin передаёт сэмплы Weston RDP Server → RDP переносит поток на Windows → RDP client и Windows audio engine направляют его выбранному render endpoint → Realtek или Bluetooth-устройство.

Захват идёт в обратную сторону: выбранный Windows capture endpoint → Windows audio/RDP → source plugin WSLg/PulseAudio (`RDPSource`) → SoundCard recorder → `services/audio_capture/capture.py` (`rec.record(numframes=480)` на текущем дереве) → PCM в `audio:mic`.

WSLg подтверждает, что PulseAudio выполняется в отдельной system distro, а audio in/out проходят через sink/source plugins и Weston RDP. Обзор WSLg называет Windows-клиент `mstsc.exe`; проектная диагностика `deploy/stand/skull-stand.sh:25-52` проверяет `msrdc.exe`. Для экспериментов следует фиксировать фактически работающий executable, его endpoint/pinning и смену процесса/устройства, а не переносить имя из обзора без проверки.

Перезапуск юнитов пользовательского дистрибутива не перезапускает PulseAudio системного дистрибутива WSLg. Bluetooth находится после RDP/Windows-части цепочки и добавляет собственные буферы и состояния соединения.

#### Что ограничивает `blocksize`, и что он не гарантирует

- **Это запрос, не фактический размер.** SoundCard описывает `blocksize` как желаемую задержку, которую ОС пытается обеспечить; умолчания зависят от устройства и платформы и могут достигать секунд. В `speaker.py` на `eb955b9` `player()` вызван без `blocksize`, то есть выбрана конфигурация ОС. На Windows/WASAPI фактическую ёмкость endpoint buffer после `IAudioClient::Initialize` возвращает `GetBufferSize`; Microsoft прямо указывает, что она может отличаться от запрошенной.
- **Подача PCM не равна буферу SoundCard.** `BLOCK = RATE // 5` и `SFX_BLOCK = RATE // 10` в `speaker.py` — размеры внутренних порций приложения (200/100 мс), а не доказательство размера буфера ОС. В `research/bench/paired_audio.py:224-250` эти понятия уже разведены: варианты меняют только `blocksize`, а подача остаётся 200-мс порциями одного PCM.
- **`tlength`:** без `PA_STREAM_ADJUST_LATENCY` влияет только на server-side per-stream playback buffer PulseAudio. С флагом настраивается совокупная latency sink + playback buffer. Даже слово overall здесь относится к PulseAudio, а не к последующим RDP → Windows → Bluetooth.
- **`fragsize`:** параметр записи; сервер отправляет фрагменты такого размера. С `PA_STREAM_ADJUST_LATENCY` он влияет на source latency PulseAudio, но не задаёт end-to-end задержку микрофона Windows → WSL → приложение.
- **`maxlength`:** максимальная длина stream buffer в байтах. Меньший предел может увеличить число underruns; это не обещание определённой слышимой задержки. Значения `(uint32_t)-1` у `tlength`/`fragsize`/`maxlength` делегируют выбор серверу.
- **`play()` — не акустическая метка.** SoundCard документирует возврат до завершения прослушивания и очередь последующих порций. В текущем `speaker.py:126-136` `events:tts:first_audio` ставится непосредственно перед `player.play()`, а `events:tts:end`/`tts:end` вычисляются из длительности переданных порций (`speaker.py:118-122`). Это метки обработки/передачи PCM, не моменты звука из Realtek/Bluetooth.
- **Backpressure многоуровневый.** SoundCard может ставить порции в очередь; PulseAudio запрашивает данные с учётом `tlength`; далее есть RDP и Windows endpoint buffer. Время `play()` измеряет запись/постановку данных на своём участке, `player.latency` доступен только на Linux и относится к stream, а `GetCurrentPadding` на хосте показывает мгновенную занятость endpoint buffer. Ни один показатель не локализует всю цепочку и не доказывает, что ограничение доставлено производителю PCM без накопления в промежуточных очередях.

#### Допустимые метрики и best practice серии

1. **Один источник PCM.** Для всех вариантов использовать один PCM/WAV, записывать SHA256 именно PCM, samplerate/channels/sample width, длительность и одинаковую схему подачи. Добавить воспроизводимые акустические маркеры начала/конца и периодические маркеры; новые реплики LLM в качестве сравниваемого сигнала не использовать. Существующий `paired_audio.py` уже хранит `pcm_sha256`, одинаковые 200-мс порции и двухтональные маркеры (`paired_audio.py:25-31,224-230,283-291`).
2. **Разделять времена и уровни.** Сохранять timestamp перед/после `play()`, длительность вызова, `player.latency`, фактические `sink-input` buffer/sink latency, RDPSink configured/current latency и состояние очередей. Это диагностические показатели соответствующих уровней, а не автоматическая end-to-end задержка.
3. **Измерять хост отдельно.** На выбранном Windows endpoint после инициализации WASAPI вызывать `GetBufferSize` (фактическая ёмкость в frames), периодически `GetCurrentPadding` (snapshot занятых/доступных frames) и `GetStreamLatency` (максимум для текущего stream; значение постоянно в течение жизни объекта). Указывать sample rate и переводить frames/100-ns единицы в секунды. Эти данные не включают предыдущие буферы WSLg/RDP.
4. **Независимый контроль звука.** Для полного пути использовать внешнюю акустическую запись с маркерами. Там, где применимо, добавить WASAPI loopback выбранного render endpoint: он поддерживается только для shared-mode и захватывает mix, проигрываемый endpoint-ом. Loopback независим от WSL-приложения, но не измеряет акустический выход, Bluetooth link после host mix или неисправный динамик; эти случаи требуют акустической записи.
5. **Не смешивать Realtek и Bluetooth.** Вести отдельные серии с отдельными состояниями pairing/profile/reconnect. В каждом прогоне записывать выбранные render/capture endpoint, фактический RDP client (`msrdc.exe`/`mstsc.exe`), per-app pinning, default endpoint до/после, подключения/отключения устройств, mute/volume, версии WSL/WSLg/Windows/SoundCard и состояние capture.
6. **Сохранять условия серии.** Посреди серии не обновлять WSL, драйверы и не менять глобальные настройки звука. Не менять одновременно `blocksize`, endpoint и способ подачи. Зафиксировать фактические буферы по `player.latency`/PulseAudio/WASAPI, а не только запрошенное значение.
7. **Различать телеметрию и разрыв.** `q overrun`, `q underrun` и `pactl` timeout — отдельные признаки проблемы очереди/сервера или control plane. Их наличие ещё не доказывает слышимый разрыв, а отсутствие не доказывает чистый звук; классификация делается по независимой записи. Ошибка открытия потока и полное невоспроизведение также записываются как результат.
8. **Сохранять отрицательный результат.** Отсутствие эффекта, невоспроизведение дефекта и неоднозначная запись не заменяются новыми репликами или подбором условий до желаемого ответа; для невоспроизведения сохраняются условия и число попыток.

#### Что нельзя утверждать без измерений

- Выбранный `blocksize` оптимален по задержке или качеству.
- WSLg/RDP либо Bluetooth обеспечивает фиксированную задержку.
- Отсутствие `q overrun`/`q underrun` доказывает отсутствие щелчков, пауз и пропусков.
- `play()`, `tts:speaking`, `tts:end` или `events:tts` являются акустическими метками.
- Рост одного `player.latency`, sink-input или endpoint padding объясняет всю end-to-end задержку.

### Официальные источники

- [Microsoft WSLg — архитектура, system distro, PulseAudio, Weston/RDP](https://github.com/microsoft/wslg).
- [PulseAudio `pa_buffer_attr` — `maxlength`, `tlength`, `fragsize`, `PA_STREAM_ADJUST_LATENCY`](https://freedesktop.org/software/pulseaudio/doxygen/structpa__buffer__attr.html).
- [SoundCard — `blocksize`, очередь `play()`, `player.latency`, platform limitations](https://soundcard.readthedocs.io/).
- [Microsoft WASAPI — Loopback Recording](https://learn.microsoft.com/en-us/windows/win32/coreaudio/loopback-recording).
- [Microsoft `IAudioClient::GetBufferSize`](https://learn.microsoft.com/en-us/windows/win32/api/audioclient/nf-audioclient-iaudioclient-getbuffersize).
- [Microsoft `IAudioClient::GetCurrentPadding`](https://learn.microsoft.com/en-us/windows/win32/api/audioclient/nf-audioclient-iaudioclient-getcurrentpadding).
- [Microsoft `IAudioClient::GetStreamLatency`](https://learn.microsoft.com/en-us/windows/win32/api/audioclient/nf-audioclient-iaudioclient-getstreamlatency).
