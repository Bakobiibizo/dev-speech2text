import base64
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

import api


client = TestClient(api.app)


def test_health_is_liveness():
    assert client.get("/health").json() == {"status": "ok"}


def test_readiness_requires_binary_and_model(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "WHISPER_BINARY", tmp_path / "missing")
    monkeypatch.setattr(api, "WHISPER_MODEL", tmp_path / "model")
    response = client.get("/ready")
    assert response.status_code == 503
    assert response.json()["detail"]["ready"] is False


def test_invalid_base64_is_rejected(tmp_path, monkeypatch):
    binary = tmp_path / "whisper-cli"
    binary.write_text("#!/bin/sh")
    binary.chmod(0o755)
    model = tmp_path / "model.bin"
    model.write_bytes(b"model")
    monkeypatch.setattr(api, "WHISPER_BINARY", binary)
    monkeypatch.setattr(api, "WHISPER_MODEL", model)
    assert client.post("/transcribe", json={"audio": "%%%"}).status_code == 422


def test_transcription_contract(tmp_path, monkeypatch):
    binary = tmp_path / "whisper-cli"
    binary.write_text("#!/bin/sh")
    binary.chmod(0o755)
    model = tmp_path / "model.bin"
    model.write_bytes(b"model")
    monkeypatch.setattr(api, "WHISPER_BINARY", binary)
    monkeypatch.setattr(api, "WHISPER_MODEL", model)

    def run(command, **kwargs):
        if str(command[0]) == str(binary):
            Path(command[command.index("-f") + 1] + ".txt").write_text("hello world\n")
        return Mock(returncode=0)

    with patch("api.subprocess.run", side_effect=run):
        response = client.post("/transcribe", json={"audio": base64.b64encode(b"wav").decode()})
    assert response.status_code == 200
    assert response.json() == {"text": "hello world", "segments": None}
