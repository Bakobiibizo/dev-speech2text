# dev-speech2text

A production-oriented HTTP service around [whisper.cpp](https://github.com/ggerganov/whisper.cpp). A small Rust proxy owns the public port and supervises a private FastAPI backend.

## Runtime contract

- Public proxy: `0.0.0.0:7100`
- Private backend: `127.0.0.1:8100`
- `GET /health`: process liveness
- `GET /ready`: `200` only after the whisper executable and model are available
- `POST /transcribe`: base64 audio input; JSON text/segment output
- Maximum decoded audio: 25 MiB by default

If `API_KEY` is set, send either `Authorization: Bearer <key>` or `X-API-Key: <key>`. Liveness remains unauthenticated. CORS is disabled unless `CORS_ORIGINS` is set to a comma-separated allowlist.

## Run with Docker

The portable root image compiles whisper.cpp for the build platform, including native ARM64 builds. Models are intentionally not baked into the image.

```bash
docker build -t dev-speech2text .
docker run --rm -p 7100:7100 \
  -v "$PWD/models:/models:ro" \
  -e WHISPER_MODEL=/models/ggml-base.en.bin \
  -e API_KEY=change-me \
  dev-speech2text
```

Download a compatible GGML model from whisper.cpp into `models/` before starting. NVIDIA users can use `docker compose up --build`; the CUDA development image still builds whisper.cpp for the current architecture. The service itself does not require a GPU.

## API

```bash
curl -H 'X-API-Key: change-me' http://localhost:7100/ready
curl -X POST -H 'Content-Type: application/json' -H 'X-API-Key: change-me' \
  -d '{"audio":"<base64>","filename":"audio.wav","response_format":"text"}' \
  http://localhost:7100/transcribe
```

Set `response_format` to `segments` or `timestamps` to `true` for timestamped segments.

## Development

```bash
cargo fmt --check
cargo test --locked
python -m pip install -r backend/requirements-dev.txt
cd backend && pytest -q
```

Important configuration: `API_PORT`, `BACKEND_PORT`, `BACKEND_URL`, `WHISPER_BINARY`, `WHISPER_MODEL`, `WHISPER_THREADS`, `WHISPER_LANG`, `MAX_AUDIO_BYTES`, `API_KEY`, and `CORS_ORIGINS`.
