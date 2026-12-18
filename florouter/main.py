"""FloRouter service entry point.

Run with:  uvicorn florouter.main:app --host 0.0.0.0 --port 8080
"""
import logging

from dotenv import load_dotenv

from .app import create_app

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

load_dotenv()

app = create_app()

if __name__ == "__main__":
    import uvicorn

    uvicorn.run("florouter.main:app", host="0.0.0.0", port=8080)
