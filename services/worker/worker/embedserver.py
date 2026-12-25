"""The embedding sidecar (task P2-17, spec §4, §12.5).

`python -m worker.embedserver` — one model, held resident, answering HTTP.

Runs from the worker's image, which carries the model's libraries; the weights come from
a volume `fetchmodel` fills. It holds no credentials and needs no egress. Loading is lazy,
and `/health` reports whether the weights are resident. See
docs/features/embedding.md#the-service.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hmac
import os
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from typing import Annotated

from fastapi import Body, FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from meridian_core.logging import configure_logging, get_logger

from .embeddings import BGEEmbedder, EmbedderSettings, EmbeddingError
from .rerank import CrossEncoderReranker, RerankerSettings

log = get_logger(__name__)

#: Matches `meridian_core.embedder.MAX_TEXTS`. A cap on both sides so the
#: refusal is the same whichever end is older after a deploy.
MAX_TEXTS = 256


#: Texts encoded per thread call (`B-82`). Between slices the server checks the
#: client is still there, so a restarted backfill does not leave a batch running for
#: nobody, and lets a waiting reader go first (`B-167`), so this is also the most
#: background work a reader can be kept waiting behind.
SLICE = 16

#: At most this many texts makes an embedding a reader's (a query), not the backfill's.
URGENT_TEXTS = 4


class Turns:
    """One model call at a time, a reader's before the backfill's (`B-167`).

    On a GPU the backfill keeps the card busy, and a query or a rerank queued behind
    a 256-passage request timed out. Background work takes its turn a slice at a time,
    and only when no reader is waiting. See docs/features/embedding.md#the-service.
    """

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._waiting = 0
        self._clear = asyncio.Event()
        self._clear.set()

    @contextlib.asynccontextmanager
    async def urgent(self) -> AsyncIterator[None]:
        self._waiting += 1
        self._clear.clear()
        try:
            async with self._lock:
                yield
        finally:
            self._waiting -= 1
            if not self._waiting:
                self._clear.set()

    @contextlib.asynccontextmanager
    async def background(self) -> AsyncIterator[None]:
        while True:
            await self._clear.wait()
            await self._lock.acquire()
            if not self._waiting:
                break
            # A reader arrived while this waited for the lock; it goes first.
            self._lock.release()
        try:
            yield
        finally:
            self._lock.release()


class Abandoned(Exception):
    """The client went away; the rest of the batch was not computed."""


async def embed_in_slices(
    embed: Callable[[Sequence[str]], list[list[float]]],
    texts: Sequence[str],
    gone: Callable[[], Awaitable[bool]],
    size: int = SLICE,
    turn: Callable[[], contextlib.AbstractAsyncContextManager[None]] | None = None,
) -> list[list[float]]:
    """``embed(texts)`` a slice at a time, off the event loop, stopping if ``gone()``.

    Each slice waits for ``turn``, when given.
    """
    if size < 1:
        raise ValueError("a slice holds at least one text")
    vectors: list[list[float]] = []
    for start in range(0, len(texts), size):
        if start and await gone():
            raise Abandoned(f"client left after {start} of {len(texts)} texts")
        async with turn() if turn else contextlib.nullcontext():
            vectors.extend(await asyncio.to_thread(embed, texts[start : start + size]))
    return vectors


class EmbedRequest(BaseModel):
    texts: Annotated[list[str], Field(min_length=1, max_length=MAX_TEXTS)]


class EmbedResponse(BaseModel):
    vectors: list[list[float]]
    dimensions: int
    model: str


class RerankRequest(BaseModel):
    query: Annotated[str, Field(min_length=1, max_length=2000)]
    texts: Annotated[list[str], Field(min_length=1, max_length=MAX_TEXTS)]


class RerankResponse(BaseModel):
    #: One per text, in the order sent; higher is more relevant.
    scores: list[float]
    model: str


def create_app(embedder: object | None = None, reranker: object | None = None) -> FastAPI:
    """The app. Both models are injectable so a test needs no download.

    ``reranker`` None means the one `MERIDIAN_RERANK_MODEL` names, or none at all.
    """
    settings = EmbedderSettings.from_env()
    model = embedder or BGEEmbedder(settings)
    if reranker is None:
        rerank_settings = RerankerSettings.from_env()
        reranker = CrossEncoderReranker(rerank_settings) if rerank_settings.enabled else None

    app = FastAPI(title="Meridian embedder", summary="Vectors for the corpus and its queries.")
    # A shared secret when the sidecar runs on another machine (`P3-12`); unset on
    # one machine. `/health` stays open so a supervisor needs no secret.
    token = os.environ.get("MERIDIAN_EMBEDDER_TOKEN", "").strip()
    turns = Turns()

    @app.get("/health")
    async def health() -> dict[str, object]:
        """Liveness, and whether the weights are resident.

        Up with no model loaded means starting, or never asked for anything yet.
        """
        return {
            "status": "ok",
            "model": settings.model_name,
            "dimensions": settings.dimensions,
            "loaded": bool(getattr(model, "loaded", False)),
            # None when reranking is off (`B-167`).
            "rerank_model": reranker.settings.model_name if reranker else None,
            "rerank_loaded": bool(getattr(reranker, "loaded", False)),
        }

    def check(raw: Request) -> None:
        if token and not hmac.compare_digest(
            raw.headers.get("authorization", ""), f"Bearer {token}"
        ):
            raise HTTPException(status_code=401, detail="A valid embedder token is required.")

    @app.post("/embed", response_model=EmbedResponse)
    async def embed(request: Annotated[EmbedRequest, Body()], raw: Request) -> EmbedResponse:
        check(raw)
        try:
            # In a thread, so a synchronous encode does not stall `/health`.
            vectors = await embed_in_slices(
                model.embed,
                request.texts,
                raw.is_disconnected,
                turn=turns.urgent if len(request.texts) <= URGENT_TEXTS else turns.background,
            )
        except Abandoned as exc:
            # Nobody is reading the answer; 499 is for the log, not the client.
            log.info("embedding abandoned", extra={"reason": str(exc)})
            raise HTTPException(status_code=499, detail="client closed request") from exc
        except EmbeddingError as exc:
            # 503, not 500. The model failing to load is a dependency problem
            # the caller should retry past, and `RemoteEmbedder` turns any
            # failure here into a degraded search rather than an error page.
            log.error("embedding failed", extra={"reason": str(exc)})
            raise HTTPException(
                status_code=503, detail="The embedding model is unavailable."
            ) from exc

        return EmbedResponse(
            vectors=vectors,
            dimensions=settings.dimensions,
            # Named in every response so a caller can tell it is talking to the
            # model its corpus was built with. Vectors from a different one
            # compare without erroring and rank nonsense confidently.
            model=settings.model_name,
        )

    @app.post("/rerank", response_model=RerankResponse)
    async def rerank(request: Annotated[RerankRequest, Body()], raw: Request) -> RerankResponse:
        """Scores for re-ordering search results (`B-167`).

        404 when reranking is off, so a caller can tell "not configured" from "failed".
        """
        check(raw)
        if reranker is None:
            raise HTTPException(status_code=404, detail="Reranking is not configured.")
        try:
            async with turns.urgent():
                scores = await asyncio.to_thread(reranker.score, request.query, request.texts)
        except EmbeddingError as exc:
            log.error("reranking failed", extra={"reason": str(exc)})
            raise HTTPException(status_code=503, detail="The reranker is unavailable.") from exc
        return RerankResponse(scores=scores, model=reranker.settings.model_name)

    return app


def main() -> None:
    """Entry point: ``python -m worker.embedserver``."""
    parser = argparse.ArgumentParser(description="Serve vectors from the corpus's own model.")
    # Every interface by default: the server exists to be reached from other machines, and
    # MERIDIAN_EMBEDDER_TOKEN guards it (docs/reference/environment.md).
    host = os.environ.get("MERIDIAN_EMBEDDER_HOST", "0.0.0.0")  # noqa: S104
    parser.add_argument("--host", default=host)
    parser.add_argument(
        "--port", type=int, default=int(os.environ.get("MERIDIAN_EMBEDDER_PORT", "8100"))
    )
    args = parser.parse_args()

    configure_logging("embedserver")
    import uvicorn

    uvicorn.run(create_app(), host=args.host, port=args.port, access_log=False)


if __name__ == "__main__":  # pragma: no cover - entry point
    main()
