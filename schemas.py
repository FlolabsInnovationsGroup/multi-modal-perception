from typing import Annotated, Literal

from pydantic import BaseModel, StringConstraints


class TranscriptionOutput(BaseModel):
    text: str


class SynthesisInput(BaseModel):
    text: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4096)
    ]


class PerceptionInput(BaseModel):
    """Expected request body for /process."""

    text_input: str
    audio_input: str


class PerceptionOutput(BaseModel):
    """The answer itself. /process and /openAI return PerceptionReply, which adds usage."""

    result: str
    model: str
    file_type: Literal["text", "audio", "image", "video"]


class PerceptionReply(PerceptionOutput):
    """Response body of /process and /openAI.

    FloBrain records total_tokens as usage; its usage chart needs the question (prompt) and
    answer (completion) counts too. None has a default, so a route that forgets one fails
    its tests instead of reporting 0.
    """

    total_tokens: int
    prompt_tokens: int
    completion_tokens: int
