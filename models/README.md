# models/

Веса не хранятся в git. Ожидаемая раскладка и источники:

| Путь | Что | Источник | Лицензия |
|---|---|---|---|
| `wakeword/hey_jarvis_v0.1.onnx` | openWakeWord, стоковое слово | github.com/dscripka/openWakeWord (models) | Apache-2.0 |
| `wakeword/melspectrogram.onnx`, `wakeword/embedding_model.onnx` | openWakeWord feature-модели | там же | Apache-2.0 |
| `tts/ru_RU-dmitri-medium.onnx(.json)` | Piper, русский голос | huggingface.co/rhasspy/piper-voices | см. MODEL_CARD голоса |
| `tts/ru_RU-ruslan-medium.onnx(.json)` | Piper, русский голос | там же | см. MODEL_CARD голоса |
| faster-whisper `base` int8 | STT до T-041 (снят из прода, пакет оставлен до T-010 как fallback для Jetson) | скачивается библиотекой в кэш HF при первом запуске | MIT |
| faster-whisper `small` int8 | STT, кандидат T-040 | кэш HF, как `base` | MIT |
| `stt/sherpa-onnx-nemo-ctc-giga-am-v2-russian-2025-04-19/` | STT, кандидат T-040: GigaAM v2 CTC int8 | github.com/k2-fsa/sherpa-onnx/releases, тег `asr-models` | MIT (GigaAM; LICENSE в архиве пустой) |
| `stt/sherpa-onnx-nemo-ctc-punct-giga-am-v3-russian-2025-12-16/` | **STT прод (T-041, D-004)**: GigaAM v3 CTC int8 с пунктуацией и числами цифрами | github.com/k2-fsa/sherpa-onnx/releases, тег `asr-models` | MIT (GigaAM) |
| `stt/sherpa-onnx-nemo-ctc-giga-am-v3-russian-2025-12-16/` | STT, кандидат T-040: GigaAM v3 CTC int8 (официальная сборка sherpa-onnx) | там же | MIT (GigaAM) |
| `stt/GigaAM-v4-rnnt/` | STT, проверенный кандидат T-065: GigaAM-v4 RNN-T full-context, revision `9fe3ebf50c9e0cce5eed60d546938632238b6a96`; официальный ONNX export в research-venv | huggingface.co/ai-sage/GigaAM-v4, github.com/salute-developers/GigaAM | MIT; гейт не пройден, в прод не включать |
| `stt/sherpa-onnx-streaming-t-one-russian-2025-09-08/` | STT потоковый, кандидат T-040: T-one CTC | там же (из github.com/voicekit-team/T-one) | Apache-2.0 |
| `stt/sherpa-onnx-streaming-zipformer-small-ru-vosk-2025-08-16/` | STT потоковый, только нижняя граница T-040: Vosk small ru zipformer | там же (из huggingface.co/alphacep/vosk-model-small-streaming-ru) | не объявлена — не в прод |
| `voice/3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx` | voice id (T-039, прод): 3D-Speaker CAM++, эмбеддинг говорящего 192 | github.com/k2-fsa/sherpa-onnx/releases, тег `speaker-recongition-models` (опечатка в теге — так у них) | Apache-2.0 (3D-Speaker) |
| `vad/silero_vad.onnx` | VAD, триггер `speech` фонового режима (T-038 эт. 2б): Silero VAD v5 через `sherpa_onnx.VoiceActivityDetector`, 629 КБ, sha256 `9e2449e1…` | github.com/k2-fsa/sherpa-onnx/releases, тег `asr-models` (из github.com/snakers4/silero-vad) | MIT |
| `vision/face_detection_yunet_2023mar.onnx` | детектор лица + 5 точек для взгляда-триггера (T-031): YuNet через OpenCV `FaceDetectorYN`, 227 КБ, sha256 `8f2383e4…` | github.com/opencv/opencv_zoo, `models/face_detection_yunet` | MIT |
| `vision/face_landmarks_478.onnx` | точки лица с радужками для взгляда-триггера (T-031 шаг 1б): MediaPipe Face Landmarker, `face_landmarks_detector.tflite` (float16) → ONNX через tf2onnx, 4.9 МБ, sha256 `84ba234c…` | `research/vision/export_face_mesh.sh` из storage.googleapis.com/mediapipe-models (`face_landmarker.task`) | Apache-2.0 |
| `voice/wespeaker_en_voxceleb_resnet34.onnx` | voice id, кандидат (не выбран: EER 0.18) | там же | см. репозиторий WeSpeaker |
| `voice/owner.npy`, `voice/data/` | вектор владельца и записи для замера — **приватно**, голос владельца | `research/voice/enroll.py` | — |
| `quant/kostyan-e4b-iq4xs-imx.gguf` | VLM прод (режим A): Gemma 4 E4B, своя квантизация IQ4_XS + imatrix | `research/quant/quant_e4b.sh` из `hf/gemma-4-E4B-it` (D-023) | Gemma Terms of Use |
| `hf/gemma-4-E4B-it-GGUF/mmproj-gemma-4-E4B-it-Q8_0.gguf` | проектор зрения для VLM | huggingface.co/ggml-org (см. `deploy/fetch_models.sh`) | Gemma Terms of Use |
| `hf/embeddinggemma-300M-GGUF/embeddinggemma-300M-Q8_0.gguf` | эмбеддер памяти (CPU) | huggingface.co/ggml-org/embeddinggemma-300M-GGUF | Gemma Terms of Use |
| `hf/USER2-small/` | эмбеддер, проверенный кандидат T-067: USER2-small 34M, revision `23f65b34cf7632032061f5cc66c14714e6d4cee4`; ONNX export в research-venv | huggingface.co/deepvk/USER2-small | Apache-2.0; гейт не пройден по recall и HWM, в прод не включать |
| `hf/gemma-4-26B-A4B-it-GGUF/gemma-4-26B-A4B-it-mtp-Q4_K_M.gguf` | **brain, режим B** (T-044): Gemma 4 26B-A4B Q4_K_M, основная модель mtp-варианта ollama (без драфта), 17.1 ГБ, sha256 `a8bdd07a49b895083bb1420bb895ad9ab3e3b8f7d5cc42c7582ca0fa765eede2` | копия блоба `gemma4:26b-a4b-it-mtp-q4_K_M` (`ollama show --modelfile`, первый `FROM`); жёсткая ссылка запрещена `fs.protected_hardlinks` (блоб принадлежит `ollama`) — копия; обычный блоб `gemma4:26b-a4b-it-q4_K_M` в llama-server не грузится (I-18) | Gemma Terms of Use |
| `hf/gemma-4-26B-A4B-it-GGUF/mtp-gemma-4-26B-A4B-it-Q8_0.gguf` | **MTP-голова для режима B** (T-052, замер; в прод-манифест не включена): архитектура `gemma4-assistant`, 0.46 ГБ, драфт через `--spec-type draft-mtp -md …` — нужен llama.cpp master (≥ dde879b, сборка T-052 — `~/llama.cpp-master/build-cuda`); второй блоб ollama-варианта `mtp` (1.2 ГБ) — не голова, а mmproj | `hf download ggml-org/gemma-4-26B-A4B-it-GGUF mtp-gemma-4-26B-A4B-it-Q8_0.gguf`; sha256 `ea4f772ffb70e02127c5f142f9ed9af97add7ca0f2bcc7b277244a9771b436bd` |
| `hf/nemotron-bolt-e4b/Nemotron-3.5-Bolt-E4B-Q4_K_M.gguf` | **кандидат режима A** (T-055, P-049): NVIDIA Nemotron 3.5 Bolt E4B — Gemma 4 E4B-it + RL под голосовых агентов, их Q4_K_M, 6.18 ГБ; лицензия **OpenMDW-1.1** | `aria2c` с `nvidia/NVIDIA-Nemotron-3.5-Bolt-E4B-4GB`; sha256 `c8af2b8aea10a690a1d9491db744a9446660173cb38fc489612b556615a69612` |
| `hf/nemotron-bolt-e4b/Nemotron-3.5-Bolt-E4B-DFlash-BF16.gguf` | драфтер DFlash для Bolt (T-055), 0.74 ГБ, OpenMDW-1.1 | `aria2c` с `nvidia/NVIDIA-Nemotron-3.5-Bolt-E4B-4GB-DFlash` (в репо `-4GB` его нет); sha256 `8103aa42fd31fb661c3fbe8701d04d698ea2c5d09351dc3e8c9da639958de989` |
| `hf/nemotron-bolt-e4b/NVIDIA-Nemotron-3.5-Bolt-E4B-BF16.gguf` | вход квантизации (T-055), 15.05 ГБ, OpenMDW-1.1; после квантизации можно удалить | `aria2c` с `ggml-org/NVIDIA-Nemotron-3.5-Bolt-E4B-GGUF` (те же веса, что `nvidia/…-BF16` safetensors, уже в GGUF); sha256 `feb0bd02c4c1a937160dbf3ae59f1797582e35529f55ddc5ef8195e2ab1b81e8` |
| `quant/bolt-e4b-iq4xs-imx.gguf` (+ `quant/imatrix-bolt-e4b-ru.gguf`) | **своя IQ4_XS Bolt** (T-055) с imatrix по `research/quant/calib_ru.txt` — тот же путь, что `kostyan-e4b-iq4xs-imx` (D-023), 5.07 ГБ | `BF16=… IMX=… PREFIX=bolt-e4b QUANTS=iq4xs-imx OLLAMA=0 bash research/quant/quant_e4b.sh` |
| ollama: `gemma4:e4b-it-qat`, `gemma4:e2b-it-qat`, `gemma4:26b-a4b-it-mtp`, кандидаты CTX-1 | замеры и запасные варианты (не прод) | `ollama pull <model>` | по модели |
| Qwen3-TTS 0.6B (qwentts.cpp) | кандидат TTS на GPU (T-013) | см. `research/tts/bench_qwentts.sh` | Apache-2.0 |

Загрузка кандидатов — `deploy/fetch_models.sh` (файлы больше 1 ГБ — через aria2c, см. `docs/agents/EXECUTOR.md`).
