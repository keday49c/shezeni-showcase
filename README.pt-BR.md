# Shezeni — Pipelines Locais de Mídia

[English](README.md) · [Português (Brasil)](README.pt-BR.md)

**Transforme vídeos longos em cortes verticais legendados — tudo na sua própria máquina.** Sem upload para nuvem, sem chave de API, sem cobrança por minuto: o FFmpeg renderiza, modelos locais escutam e acompanham o rosto, e uma fila pequena em SQLite mantém cada job honesto (concluído, adiado ou descartado com motivo — nunca um "pronto" falso).

![Demo do smart clips: entrada sintética 16:9 renderizada para corte 9:16 com legenda karaokê palavra a palavra pelo caminho real de código `render_clip()`. Fallback de crop central, pois a entrada sintética não tem rosto.](docs/demo-smart-clips.png)

> Nota de honestidade da demo: a imagem acima foi gerada pelo código deste repositório (`workers/smart_clips.py::render_clip`) a partir de uma entrada sintética `testsrc2` do FFmpeg, com tempos de palavra sintéticos. Ela prova o caminho de renderização (crop 9:16 + legenda karaokê ASS queimada via libass), não o face tracking — não há rosto num padrão de teste, então entrou o fallback documentado de crop central.

## O que faz

- **Smart clips / corte inteligente** (`pipelines/workers/smart_clips.py`) — o carro-chefe. Transcrição palavra a palavra com faster-whisper, pontuação heurística de momentos (densidade de fala, energia de áudio, palavras de gancho, perguntas/exclamações, pausas), crop 9:16 com face tracking (MediaPipe BlazeFace, fallback Haar do OpenCV, pan suavizado com limite de velocidade, crop central como último recurso) e legenda animada estilo viral palavra a palavra (ASS `\kf`) queimada com FFmpeg/libass.
- **Cortes de vídeo + legendas** (`video_worker.py`) — cortes validados renderizados em 720×1280, legendas SRT deslocadas/recortadas por corte, legenda queimada + arquivo WebVTT, frame pôster, relatório ffprobe e manifesto SHA-256 por job.
- **Dublagem / tradução de voz** (`dubbing_worker.py`) — legendas → legendas traduzidas (SRT fornecido ou Argos Translate local; sem isso, recusa em vez de fingir tradução) → TTS local por segmento (Piper / espeak-ng / SAPI do Windows / flite) → ajuste de tempo (`atempo`) → mixagem com original abaixado opcional → mux 9:16 com legenda soft + queimada opcional. Só voz sintética; clonagem de voz não é implementada nem prometida.
- **OCR** (`ocr_worker.py`) — Tesseract CLI quando instalado, com validação de formato por magic bytes, allowlist de idiomas, checagem de faixa de PSM e confiança média por palavra via TSV. Sem motor → `engine_unavailable`, nunca texto fabricado.
- **Fila de renderização + pool adaptativo** (`common/queue.py`, `workers/render_queue_worker.py`, `workers/pool.py`) — fila de jobs em SQLite com prioridades, chaves de idempotência, leases, heartbeat, recuperação de lease vencido, retry com backoff e dead-letter; pool multiprocessos que escala workers conforme o backlog e limita o crescimento sob saturação de CPU.
- **Portão de direitos** (`common/policy.py`) — fail-closed: todo job de mídia precisa atestar que o material é próprio / licenciado / domínio público / gerado sinteticamente. Só arquivos locais; download remoto é rejeitado.

## Onde roda

Numa estação de trabalho ou num servidor único (Linux ou Windows) com Python 3.11+ e FFmpeg. Tudo é local-first: seu material nunca sai da máquina, e não há conta, token ou serviço externo para configurar.

### Pré-requisitos de sistema

| Ferramenta | Necessária para | Observações |
|---|---|---|
| **FFmpeg + ffprobe** (com libass) | toda renderização | `ffmpeg -filters \| grep ass` deve listar o filtro `ass` |
| Tesseract OCR | jobs `ocr` (opcional) | sem ele, jobs de OCR são adiados honestamente |
| Piper / espeak-ng / flite (ou SAPI do Windows) | voz da dublagem (opcional) | sem motor TTS, a dublagem retorna só legendas / `engine_unavailable` |
| Modelo MediaPipe BlazeFace `.tflite` | face tracking (opcional) | aponte `SHEZENI_FACE_MODEL` para o arquivo do modelo |

## Como rodar

```bash
git clone <este-repo> && cd shezeni-showcase
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# Demo sintética ponta a ponta pela fila (corte de vídeo + OCR):
python3 pipelines/run_demo.py

# Suíte de testes (só fixtures sintéticas):
cd pipelines && python3 -m unittest discover -s tests -v
```

Smart clips (motores de IA opcionais):

```bash
pip install -r requirements-optional.txt
cd pipelines
python3 -m workers.smart_clips /caminho/video-longo.mp4 ./clips-out 30 3
# args: fonte, pasta de saída, duração do corte (s), nº de cortes
```

A configuração é opcional e sem segredos — veja [`.env.example`](.env.example) (`SHEZENI_FFMPEG`, `SHEZENI_FFPROBE`, `SHEZENI_FACE_MODEL`, `PIPER_MODEL`).

## Executável / instalador

Não há executável nem instalador para baixar. A Shezeni é um projeto de código-fonte para rodar local: clone o repositório, instale Python 3.11+ e FFmpeg (veja os pré-requisitos acima) e siga o Como rodar.

## Arquitetura

```
pipelines/
├── common/
│   ├── queue.py          # fila SQLite: prioridade, lease, retry, dead-letter, auditoria
│   └── policy.py         # portão de direitos fail-closed p/ jobs de mídia
├── workers/
│   ├── smart_clips.py    # score de momentos + crop 9:16 face-track + legenda karaokê
│   ├── video_worker.py   # cortes, shift/burn de legenda, VTT, pôster, manifesto
│   ├── dubbing_worker.py # tradução de legenda + TTS local + time-fit + mux
│   ├── ocr_worker.py     # OCR Tesseract com validação + confiança
│   ├── compute_worker.py # job sintético de carga de CPU (benchmark do pool)
│   ├── render_queue_worker.py  # reivindica jobs, roteia p/ workers, status honestos
│   └── pool.py           # pool adaptativo de workers multiprocessos
├── schemas/              # JSON Schemas dos payloads de job
├── samples/              # geradores de amostras sintéticas (FFmpeg/Pillow)
├── tests/                # suíte unittest, só fixtures sintéticas
└── run_demo.py           # demo da fila: enqueue → processa → stats
```

Fluxo do job: `enqueue(kind, payload)` → workers do pool reivindicam atomicamente → portão de direitos → worker renderiza com FFmpeg → resultado + manifesto gravados → `done`, ou `deferred` (motor ausente, backoff longo), ou dead-letter com o motivo exato (política, entrada faltante, precisa de texto fornecido por humano).

## Stack

Python 3.11+ (núcleo só com biblioteca padrão) · FFmpeg/libass · SQLite · faster-whisper · MediaPipe BlazeFace · OpenCV · Argos Translate · Tesseract · Piper/espeak-ng — tudo local, e todo motor opcional degrada honestamente em vez de fingir.

## Autor

**David Ferreira Magalhães** — programador, desenvolvedor e idealizador do Shezeni. Este repositório é o núcleo limpo e reutilizável do motor de mídia, extraído do sistema Shezeni original para fins de portfólio.

## Licença

[MIT](LICENSE) © 2026 David Ferreira Magalhães
