"""The upload interface, described in docs/upload-interface.md."""

from __future__ import annotations

import errno
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, FastAPI, Header, Path, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, BaseModel, Field

from echo_server import live
from echo_server.library import Library, LibraryError
from echo_server.security import key_matches

MAX_CHUNK_BYTES = 4 * 1024 * 1024
MAX_CHUNKS = 10_000_000

_HTTP_STATUS = {
    "unauthorized": 401,
    "not_found": 404,
    "already_saved": 409,
    "chunk_conflict": 409,
    "chunk_too_large": 413,
}


class StartRequest(BaseModel):
    client_id: UUID
    started_at: AwareDatetime
    sample_rate: int = Field(ge=8000, le=96000)
    channels: int = Field(default=1, ge=1, le=2)
    encoding: Literal["pcm_s16le"] = "pcm_s16le"
    device: str = Field(default="phone", min_length=1, max_length=100)
    workspace: Literal["work", "personal", "unclassified"] = "unclassified"


class FinishRequest(BaseModel):
    chunks: int = Field(ge=1, le=MAX_CHUNKS)
    samples: int = Field(ge=1)


def create_app(library: Library, access_key: str) -> FastAPI:
    def authorise(authorization: Annotated[str, Header()] = "") -> None:
        scheme, _, given = authorization.partition(" ")
        if scheme.lower() != "bearer" or not key_matches(given, access_key):
            raise live.LiveError("unauthorized", "the access key is missing or wrong")

    app = FastAPI(
        title="Echo Server",
        dependencies=[Depends(authorise)],
        docs_url=None, redoc_url=None, openapi_url=None,
    )

    def failure(status: int, code: str, message: str) -> JSONResponse:
        return JSONResponse({"error": code, "message": message}, status_code=status)

    @app.exception_handler(live.LiveError)
    async def live_error(request: Request, e: live.LiveError) -> JSONResponse:
        return failure(_HTTP_STATUS.get(e.code, 422), e.code, str(e))

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, e: RequestValidationError) -> JSONResponse:
        problems = "; ".join(f"{err['loc'][-1]}: {err['msg']}" for err in e.errors())
        return failure(422, "invalid_request", problems)

    @app.exception_handler(LibraryError)
    async def library_error(request: Request, e: LibraryError) -> JSONResponse:
        return failure(500, "storage_error", str(e))

    @app.exception_handler(OSError)
    async def os_error(request: Request, e: OSError) -> JSONResponse:
        if e.errno in (errno.ENOSPC, errno.EDQUOT):
            return failure(507, "disk_full", "the laptop's disk is full")
        return failure(500, "storage_error", e.strerror or str(e))

    @app.get("/v1/status")
    def server_status() -> dict:
        return {"server": "echo", "interface": 1}

    @app.post("/v1/recordings")
    def start(body: StartRequest) -> dict:
        recording_id = live.start(
            library,
            client_id=str(body.client_id),
            started_at=body.started_at,
            sample_rate=body.sample_rate,
            channels=body.channels,
            device=body.device,
            workspace=body.workspace,
        )
        return {"recording_id": recording_id}

    @app.put("/v1/recordings/{recording_id}/chunks/{sequence}")
    async def chunk(
        request: Request,
        recording_id: str,
        sequence: Annotated[int, Path(ge=0, lt=MAX_CHUNKS)],
        echo_start_sample: Annotated[int, Header(ge=0, lt=2**53)],
        echo_captured_at: Annotated[int, Header(ge=0, lt=2**53)],
        echo_sha256: Annotated[str, Header(pattern="^[0-9a-fA-F]{64}$")],
    ) -> dict:
        data = bytearray()
        async for part in request.stream():
            data += part
            if len(data) > MAX_CHUNK_BYTES:
                raise live.LiveError(
                    "chunk_too_large", f"a chunk can be at most {MAX_CHUNK_BYTES} bytes"
                )
        await run_in_threadpool(
            live.add_chunk,
            library,
            recording_id,
            sequence,
            start_sample=echo_start_sample,
            captured_at_ms=echo_captured_at,
            sha256=echo_sha256,
            data=bytes(data),
        )
        return {"stored": sequence}

    @app.post("/v1/recordings/{recording_id}/finish")
    def finish(recording_id: str, body: FinishRequest) -> dict:
        return live.finish(library, recording_id, chunks=body.chunks, samples=body.samples)

    @app.get("/v1/recordings/{recording_id}")
    def recording(recording_id: str) -> dict:
        return live.status(library, recording_id)

    return app
