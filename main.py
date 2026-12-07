
"""
Multimodal Perception Microservice — main orchestration and API.
"""
import logging
import os
import secrets
from typing import Optional

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException
from fastapi.security import APIKeyHeader

from api import health, openAI, process

logging.basicConfig(level=logging.INFO)

load_dotenv()

api_key_header = APIKeyHeader(
    name="X-API-Key",
    auto_error=False
)


async def require_api_key(
    provided_key: Optional[str] = Depends(api_key_header),
):
    expected_key = os.getenv("MULTIMODAL_API_KEY")

    if not expected_key:
        raise HTTPException(
            status_code=503,
            detail="API authentication is not configured.",
        )

    if not provided_key or not secrets.compare_digest(
        provided_key,
        expected_key
    ):
        raise HTTPException(
            status_code=401,
            detail="Invalid or missing API key.",
        )


app = FastAPI(
    title="Multimodal Perception Microservice",
    description="Foundation for multimodal perception system",
    version="0.1.0"
)

# Public health check
app.include_router(health.router, tags=["System"])

# Protected processing endpoints
app.include_router(
    process.router,
    tags=["Perception"],
    dependencies=[Depends(require_api_key)],
)

app.include_router(
    openAI.router,
    tags=["OpenAI"],
    dependencies=[Depends(require_api_key)],
)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
