"""Production HTTP adapter for a local whisper.cpp installation."""

import base64
import binascii
import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Literal

import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

WHISPER_DIR = Path(os.getenv("WHISPER_DIR", "/opt/whisper"))
WHISPER_BINARY = Path(os.getenv("WHISPER_BINARY", str(WHISPER_DIR / "whisper-cli")))
WHISPER_MODEL = Path(os.getenv("WHISPER_MODEL", str(WHISPER_DIR / "ggml-base.en.bin")))
WHISPER_THREADS = max(1, int(os.getenv("WHISPER_THREADS", str(os.cpu_count() or 1))))
WHISPER_LANGUAGE = os.getenv("WHISPER_LANG", "en")
MAX_AUDIO_BYTES = int(os.getenv("MAX_AUDIO_BYTES", str(25 * 1024 * 1024)))
API_KEY = os.getenv("API_KEY", "")

app = FastAPI(title="dev-speech2text", version="1.0.0")
origins = [item.strip() for item in os.getenv("CORS_ORIGINS", "").split(",") if item.strip()]
if origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=False,
        allow_methods=["GET", "POST"],
        allow_headers=["Authorization", "Content-Type", "X-API-Key"],
    )


class TranscribeRequest(BaseModel):
    audio: str = Field(min_length=1)
    filename: str = Field(default="input.wav", max_length=255, pattern=r"^[^/\\]+$")
    response_format: Literal["text", "segments"] = "text"
    timestamps: bool = False


class TranscribeSegment(BaseModel):
    start_time: float
    end_time: float
    text: str


class TranscribeResponse(BaseModel):
    text: str
    segments: list[TranscribeSegment] | None = None


def authorize(authorization: str | None = Header(default=None), x_api_key: str | None = Header(default=None)) -> None:
    if not API_KEY:
        return
    bearer = authorization[7:] if authorization and authorization.startswith("Bearer ") else None
    if x_api_key != API_KEY and bearer != API_KEY:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid API key")


def runtime_status() -> dict[str, object]:
    binary = WHISPER_BINARY.is_file() and os.access(WHISPER_BINARY, os.X_OK)
    model = WHISPER_MODEL.is_file()
    return {"ready": binary and model, "binary": binary, "model": model}


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/ready", dependencies=[Depends(authorize)])
def ready() -> dict[str, object]:
    result = runtime_status()
    if not result["ready"]:
        raise HTTPException(status_code=503, detail=result)
    return result


@app.post("/transcribe", response_model=TranscribeResponse, dependencies=[Depends(authorize)])
def transcribe(request: TranscribeRequest) -> TranscribeResponse:
    runtime = runtime_status()
    if not runtime["ready"]:
        raise HTTPException(status_code=503, detail=runtime)
    try:
        audio = base64.b64decode(request.audio, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(status_code=422, detail="audio must be valid base64") from exc
    if not audio:
        raise HTTPException(status_code=422, detail="audio is empty")
    if len(audio) > MAX_AUDIO_BYTES:
        raise HTTPException(status_code=413, detail=f"audio exceeds {MAX_AUDIO_BYTES} bytes")

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        source = root / request.filename
        wav = root / "audio.wav"
        source.write_bytes(audio)
        try:
            subprocess.run(
                ["ffmpeg", "-nostdin", "-v", "error", "-i", str(source), "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", "-y", str(wav)],
                check=True, capture_output=True, timeout=120,
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            raise HTTPException(status_code=422, detail="audio could not be decoded") from exc

        segments_requested = request.timestamps or request.response_format == "segments"
        command = [str(WHISPER_BINARY), "-m", str(WHISPER_MODEL), "-f", str(wav), "-t", str(min(WHISPER_THREADS, os.cpu_count() or 1)), "-l", WHISPER_LANGUAGE, "-oj" if segments_requested else "-otxt"]
        try:
            subprocess.run(command, check=True, capture_output=True, cwd=root, timeout=600)
        except subprocess.TimeoutExpired as exc:
            raise HTTPException(status_code=504, detail="transcription timed out") from exc
        except subprocess.CalledProcessError as exc:
            raise HTTPException(status_code=502, detail="whisper.cpp failed") from exc

        if segments_requested:
            output = Path(f"{wav}.json")
            data = json.loads(output.read_text()) if output.exists() else {}
            segments = [TranscribeSegment(start_time=parse_whisper_time(x.get("timestamps", {}).get("from")), end_time=parse_whisper_time(x.get("timestamps", {}).get("to")), text=str(x.get("text", "")).strip()) for x in data.get("transcription", []) if str(x.get("text", "")).strip()]
            return TranscribeResponse(text=" ".join(x.text for x in segments), segments=segments)
        output = Path(f"{wav}.txt")
        return TranscribeResponse(text=output.read_text().strip() if output.exists() else "")


def parse_whisper_time(value: object) -> float:
    if not isinstance(value, str) or not value.strip():
        return 0.0
    try:
        parts = value.strip().replace(",", ".").split(":")
        return sum(float(part) * (60 ** index) for index, part in enumerate(reversed(parts)))
    except ValueError:
        return 0.0


if __name__ == "__main__":
    uvicorn.run("api:app", host="0.0.0.0", port=int(os.getenv("PORT", "8100")))
