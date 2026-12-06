import os
from pathlib import Path

import uvicorn
from starlette.responses import FileResponse

from app.main import app as api

FRONTEND = Path(__file__).resolve().parents[1] / "frontend" / "index.html"


async def app(scope, receive, send):
    if (
        scope["type"] == "http"
        and scope["method"] in {"GET", "HEAD"}
        and scope["path"] in {"/", "/index.html"}
    ):
        response = FileResponse(
            FRONTEND,
            headers={"Cache-Control": "no-cache"},
            media_type="text/html; charset=utf-8",
        )
        await response(scope, receive, send)
        return
    await api(scope, receive, send)


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
