"""Speech2Text Backend API.

Exposes /transcribe endpoint for the Rust proxy.
Uses whisper.cpp for transcription.
"""

import base64
import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Literal

import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Configuration
# Prefer explicit env; default to prebuilt /opt/whisper where we install the model.
WHISPER_DIR_PRIMARY = Path(os.getenv("WHISPER_DIR", "/opt/whisper"))
WHISPER_MODEL = os.getenv("WHISPER_MODEL", "ggml-large-v3.bin")
WHISPER_THREADS = int(os.getenv("WHISPER_THREADS", "32"))
WHISPER_DEFAULT_LANG = os.getenv("WHISPER_LANG", "en")


class TranscribeRequest(BaseModel):
    audio: str  # base64 encoded audio
    filename: str = "input.wav"
    response_format: Literal["text", "segments"] = "text"
    timestamps: bool = False


class TranscribeSegment(BaseModel):
    start_time: float
    end_time: float
    text: str


class TranscribeResponse(BaseModel):
    text: str
    segments: list[TranscribeSegment] | None = None


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/transcribe")
def transcribe(request: TranscribeRequest) -> TranscribeResponse:
    """Transcribe audio to text using whisper.cpp."""
    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)
        
        # Write input audio
        input_path = tmpdir / request.filename
        audio_bytes = base64.b64decode(request.audio)
        input_path.write_bytes(audio_bytes)
        
        # Convert to WAV if needed
        wav_path = tmpdir / "converted.wav"
        convert_cmd = [
            "ffmpeg", "-i", str(input_path),
            "-af", "pan=stereo|c0=c0|c1=c1",
            "-ar", "16000", "-ac", "2",
            "-acodec", "pcm_s16le",
            "-y", str(wav_path)
        ]
        subprocess.run(convert_cmd, check=True, capture_output=True, timeout=300)
        
        # Run whisper – require explicit whisper-cli in WHISPER_DIR_PRIMARY; no fallback
        main_binary = WHISPER_DIR_PRIMARY / "whisper-cli"
        if not main_binary.exists():
            return TranscribeResponse(text="[whisper error] whisper-cli not found in WHISPER_DIR")

        model_path = WHISPER_DIR_PRIMARY / WHISPER_MODEL
        if not model_path.exists():
            return TranscribeResponse(text=f"[whisper error] model not found: {model_path}")

        threads = min(WHISPER_THREADS, max(os.cpu_count() or 1, 1))

        include_segments = request.timestamps or request.response_format == "segments"
        whisper_cmd = [
            str(main_binary),
            "-m", str(model_path),
            "-f", str(wav_path),
            "-t", str(threads),
            "-oj" if include_segments else "-otxt",
            "-l", WHISPER_DEFAULT_LANG,
        ]
        try:
            subprocess.run(
                whisper_cmd,
                check=True,
                capture_output=True,
                cwd=str(tmpdir),
                timeout=600,
            )
        except subprocess.CalledProcessError as e:
            err = e.stderr.decode("utf-8", errors="ignore") if e.stderr else ""
            out = e.stdout.decode("utf-8", errors="ignore") if e.stdout else ""
            # Surface detailed error for debugging
            return TranscribeResponse(text=f"[whisper error] {e} stdout: {out[:500]} stderr: {err[:500]}")
        
        # Read output
        if include_segments:
            json_path = Path(str(wav_path) + ".json")
            if not json_path.exists():
                return TranscribeResponse(text="", segments=[])
            data = json.loads(json_path.read_text())
            segments = [
                TranscribeSegment(
                    start_time=parse_whisper_time(segment.get("timestamps", {}).get("from")),
                    end_time=parse_whisper_time(segment.get("timestamps", {}).get("to")),
                    text=str(segment.get("text", "")).strip(),
                )
                for segment in data.get("transcription", [])
                if str(segment.get("text", "")).strip()
            ]
            return TranscribeResponse(
                text=" ".join(segment.text for segment in segments).strip(),
                segments=segments,
            )

        txt_path = Path(str(wav_path) + ".txt")
        if txt_path.exists():
            text = txt_path.read_text().strip()
        else:
            text = ""
        
        return TranscribeResponse(text=text)


def parse_whisper_time(value: object) -> float:
    """Parse whisper.cpp JSON timestamps like ``00:01:23.450`` into seconds."""
    if not isinstance(value, str) or not value.strip():
        return 0.0
    parts = value.strip().replace(",", ".").split(":")
    try:
        if len(parts) == 3:
            hours, minutes, seconds = parts
            return int(hours) * 3600 + int(minutes) * 60 + float(seconds)
        if len(parts) == 2:
            minutes, seconds = parts
            return int(minutes) * 60 + float(seconds)
        return float(parts[0])
    except ValueError:
        return 0.0


if __name__ == "__main__":
    port = int(os.getenv("PORT", "7100"))
    uvicorn.run("api:app", host="0.0.0.0", port=port, reload=False)
