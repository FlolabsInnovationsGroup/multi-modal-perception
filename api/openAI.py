from fastapi import APIRouter, File, Form, HTTPException, UploadFile
import logging
from typing import Optional
from schemas import PerceptionReply
from api.speech import MAX_AUDIO_BYTES
from services.openai_service import ChatGenerationError, get_ultra_fast_service, DEFAULT_MODEL

router = APIRouter()
logger = logging.getLogger(__name__)


@router.post("/openAI", response_model=PerceptionReply)
async def openAI_data(
    text_input: Optional[str] = Form(None),
    audio_file: Optional[UploadFile] = File(None),
):
    """
    Use OpenAI to generate a response.
    """
    if audio_file is not None:
        # The same 25 MB cap as /transcribe (OpenAI's transcription limit): read at most one
        # byte more than allowed, so an oversized upload is never held in memory whole.
        audio_bytes = await audio_file.read(MAX_AUDIO_BYTES + 1)
        if len(audio_bytes) > MAX_AUDIO_BYTES:
            raise HTTPException(status_code=413, detail="Audio must be 25 MB or smaller.")
        audio_filename = audio_file.filename or "audio.wav"
    else:
        audio_bytes = b""
        audio_filename = "audio.wav"

    normalized_text = (text_input or "").strip()
    if not normalized_text and not audio_bytes:
        raise HTTPException(
            status_code=422,
            detail="Provide at least one of text_input or audio_file.",
        )

    try:
        if not normalized_text and audio_bytes:
            text_input = "reply to the audio"
        else:
            text_input = normalized_text

        # Determine file type
        if audio_bytes and normalized_text:
            file_type = "audio"
        elif audio_bytes:
            file_type = "audio"
        else:
            file_type = "text"

        ai_service = get_ultra_fast_service()
        processed_string, total_tokens = await ai_service.generate_multimodal_response(
            text_input=text_input,
            audio_bytes=audio_bytes,
            audio_filename=audio_filename,
        )

        return PerceptionReply(
            result=processed_string,
            model=DEFAULT_MODEL,
            file_type=file_type,
            total_tokens=total_tokens,
        )

    except ChatGenerationError as failure:
        raise HTTPException(status_code=failure.status, detail="The AI service is temporarily unavailable.") from None
    except RuntimeError as config_error:
        raise HTTPException(
            status_code=500,
            detail="Perception system misconfiguration (missing OpenAI setup).",
        ) from config_error
    except Exception as e:
        logger.error("Error during processing: %s", type(e).__name__)
        raise HTTPException(status_code=500, detail="Internal Perception System Error") from e