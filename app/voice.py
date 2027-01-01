"""Speech to text on this laptop. The browser reads answers aloud by itself."""
import asyncio
import io

from fastapi import APIRouter, HTTPException, UploadFile
from faster_whisper import WhisperModel

router = APIRouter()
MAX_BYTES = 10_000_000
model = WhisperModel("base", device="cpu", compute_type="int8")  # downloads once, on first start


def transcribe(data: bytes) -> str:
    segments, _ = model.transcribe(io.BytesIO(data), beam_size=5, vad_filter=True)
    return " ".join(segment.text.strip() for segment in segments)


@router.post("/api/transcribe")
async def transcribe_audio(file: UploadFile):
    data = await file.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise HTTPException(413, "That recording is too long.")
    return {"text": await asyncio.to_thread(transcribe, data)}
