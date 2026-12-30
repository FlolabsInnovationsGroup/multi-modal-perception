from fastapi import APIRouter, File, Form, HTTPException, UploadFile
import logging
from typing import Optional
from schemas import PerceptionReply
from api.speech import MAX_AUDIO_BYTES
from services.openai_service import DEFAULT_MODEL, get_ultra_fast_service, image_media_type

router = APIRouter()
logger = logging.getLogger(__name__)

# 20 pictures of 10 MB each, as in Claude's app. The total stays below the web server's
# upload limit, about 25 MB for the whole request (checked 2026-12-31).
MAX_IMAGES = 20
MAX_IMAGE_BYTES = 10_000_000
MAX_IMAGES_TOTAL_BYTES = 20_000_000


async def read_images(uploads: list[UploadFile]) -> list[bytes]:
    """The pictures in the order sent, or an error for the whole request if one is not accepted."""
    if len(uploads) > MAX_IMAGES:
        raise HTTPException(status_code=413, detail="Send at most 20 pictures.")
    images: list[bytes] = []
    total = 0
    for upload in uploads:
        data = await upload.read(MAX_IMAGE_BYTES + 1)
        total += len(data)
        if len(data) > MAX_IMAGE_BYTES:
            raise HTTPException(status_code=413, detail="Each picture must be 10 MB or smaller.")
        if total > MAX_IMAGES_TOTAL_BYTES:
            raise HTTPException(status_code=413, detail="The pictures must be 20 MB or smaller in total.")
        if image_media_type(data) is None:
            raise HTTPException(status_code=415, detail="Each picture must be a PNG, JPEG, WEBP or GIF file.")
        images.append(data)
    return images


@router.post("/process", response_model=PerceptionReply)
async def process_data(
    text_input: Optional[str] = Form(None),
    audio_file: Optional[UploadFile] = File(None),
    image_files: Optional[list[UploadFile]] = File(None),
):
    """
    Main trigger for the perception system: text, audio, pictures, or a mix.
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

    images = await read_images(image_files or [])

    normalized_text = (text_input or "").strip()
    if not normalized_text and not audio_bytes and not images:
        raise HTTPException(
            status_code=422,
            detail="Provide at least one of text_input, audio_file or image_files.",
        )

    try:
        if not normalized_text and audio_bytes:
            text_input = "reply to the audio"
        elif not normalized_text:
            text_input = "Describe this picture." if len(images) == 1 else "Describe these pictures."
        else:
            text_input = normalized_text

        # Determine file type
        if images:
            file_type = "image"
        elif audio_bytes:
            file_type = "audio"
        else:
            file_type = "text"

        ai_service = get_ultra_fast_service()
        processed_string, usage = await ai_service.generate_multimodal_response(
            text_input=text_input,
            audio_bytes=audio_bytes,
            audio_filename=audio_filename,
            images=images,
        )

        return PerceptionReply(
            result=processed_string,
            model=DEFAULT_MODEL,
            file_type=file_type,
            total_tokens=usage.total_tokens,
            prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
        )

    except RuntimeError as config_error:
        raise HTTPException(
            status_code=500,
            detail="Perception system misconfiguration (missing OpenAI setup).",
        ) from config_error
    except Exception as e:
        logger.error(f"Error during processing: {str(e)}")
        raise HTTPException(status_code=500, detail="Internal Perception System Error") from e