"""Local owner controls. The read-only tool process has no access to this API."""

from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

from mailbrief.services.actions import ActionConflictError
from mailbrief.services.proposals import ProposalNotFoundError

from .decisions import apply, deliveries, replay, review, snapshot, undo
from .profile import DemoProfile, Refused
from .schema import Approval, Decision, Preview, Replay, ReviewPage, Undo


def create_app(profile: DemoProfile) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "api"])

    async def refusal(_: Request, error: Exception) -> JSONResponse:
        detail = str(error) if isinstance(error, Refused) else "Review the current change."
        return JSONResponse({"detail": detail}, status_code=409)

    for exc in (Refused, ActionConflictError, ProposalNotFoundError):
        app.add_exception_handler(exc, refusal)

    @app.exception_handler(RequestValidationError)
    async def invalid(_: Request, __: RequestValidationError) -> JSONResponse:
        return JSONResponse({"detail": "Invalid decision."}, status_code=422)

    @app.get("/", response_class=HTMLResponse)
    def home() -> str:
        return Path(__file__).with_name("review.html").read_text(encoding="utf-8")

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "synthetic"}

    @app.get("/review")
    async def previews() -> list[Preview]:
        return await review(profile)

    @app.get("/snapshot")
    async def page() -> ReviewPage:
        return await snapshot(profile)

    @app.get("/deliveries")
    async def history() -> list[Decision]:
        return await deliveries(profile)

    @app.post("/apply")
    async def approve(body: Approval) -> Decision:
        return await apply(profile, body)

    @app.post("/undo")
    async def reverse(body: Undo) -> Decision:
        return await undo(profile, body)

    @app.post("/replay", status_code=204)
    async def retry(body: Replay) -> None:
        await replay(profile, body)

    return app
