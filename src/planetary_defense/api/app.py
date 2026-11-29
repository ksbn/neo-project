"""The REST API (``openapi.yaml``, version 1) and the dashboard that consumes it.

:func:`create_app` is the composition root: it receives a connection factory (tests pass
their throwaway-schema connection; :func:`main` opens PostgreSQL from ``.env``), wires
the repositories into :class:`application.catalog_service.CatalogService`, and turns
domain errors into ``ErrorResponse`` bodies. FastAPI's generated schema is switched off:
the hand-written contract is served at ``/api/openapi.yaml`` instead.

No ``from __future__ import annotations`` here: FastAPI must evaluate the endpoint annotations,
which refer to dependencies defined inside :func:`create_app`.
"""

import logging
import re
import uuid as uuidlib
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, nullcontext
from datetime import date, timedelta
from pathlib import Path
from typing import Annotated, Any, Final, Literal

import psycopg
from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi import Path as PathParam
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from planetary_defense.api.errors import ApiError, RateLimiter, classify, error_response, from_domain
from planetary_defense.api.schemas import (
    AnalysisResultOut,
    AnalyzeRequestIn,
    ApprovalRequestIn,
    ErrorDetail,
    NeoId,
    ObjectDetailOut,
    ObjectPage,
    ObjectSummary,
    Pagination,
    SeverityName,
    SkippedOut,
    SummaryOut,
    TrajectoryOut,
    WatchlistEntryCreate,
    WatchlistEntryOut,
    WatchlistPageOut,
    WatchlistProposalOut,
    WatchlistProposalPageOut,
)
from planetary_defense.application.catalog_service import CatalogService
from planetary_defense.application.enrich_orbit import DEFAULT_MAX_AGE
from planetary_defense.application.ports import ChatClient, OrbitSource
from planetary_defense.application.watchlist_analyst import WatchlistAnalyst
from planetary_defense.domain.anomaly_rules import AlertThresholds, default_rules
from planetary_defense.domain.catalog import ObjectQuery, Priority, SortKey, WatchRequest
from planetary_defense.domain.errors import NeoError
from planetary_defense.domain.models import Severity
from planetary_defense.domain.proposals import ApprovalChoice, ProposalCriteria, ProposalStatus
from planetary_defense.infrastructure.catalog_repository import ObjectRepository, WatchlistRepository
from planetary_defense.infrastructure.proposal_repository import ProposalRepository
from planetary_defense.infrastructure.repository import AsteroidRepository, OrbitRepository
from planetary_defense.ui.components.orbital_3d.bridge import INDEX_HTML, SCENE_JS, TEXTURE_BASE, THREE_VERSION

logger = logging.getLogger(__name__)

PREFIX: Final = "/api/v1"
ROOT: Final = Path(__file__).resolve().parents[3]
CONTRACT: Final = ROOT / "openapi.yaml"
STATIC: Final = Path(__file__).resolve().parent.parent / "web" / "static"
_REQUEST_ID: Final = re.compile(r"^[A-Za-z0-9_.-]{8,64}$")

ConnectionFactory = Callable[[], AbstractContextManager[psycopg.Connection]]

#: Browsers must re-check the dashboard's files on every load (cheap: an unchanged file is a 304 via its ETag);
#: without it they guess a freshness lifetime and keep serving a stale app.css after an update.
REVALIDATE: Final = {"Cache-Control": "no-cache"}
#: The background video and its poster (web/static/media): large and rarely replaced, so cached for a day.
MEDIA_CACHE: Final = {"Cache-Control": "public, max-age=86400"}


class RevalidatedStaticFiles(StaticFiles):
    def file_response(self, *args: Any, **kwargs: Any) -> Response:
        response = super().file_response(*args, **kwargs)
        scope = kwargs.get("scope") if "scope" in kwargs else (args[2] if len(args) > 2 else {})
        media = str((scope or {}).get("path", "")).startswith("/media/")
        response.headers.update(MEDIA_CACHE if media else REVALIDATE)
        return response
OrbitSourceFactory = Callable[[], AbstractContextManager[OrbitSource]]



def create_app(
    open_connection: ConnectionFactory,
    *,
    read_limiter: RateLimiter | None = None,
    write_limiter: RateLimiter | None = None,
    today: Callable[[], date] = date.today,
    open_orbit_source: OrbitSourceFactory | None = None,
    orbit_max_age: timedelta = DEFAULT_MAX_AGE,
    llm: ChatClient | None = None,
    llm_missing_reason: str = "no LLM provider is configured",
    thresholds: AlertThresholds | None = None,
) -> FastAPI:
    """``open_orbit_source``: where trajectories fetch an orbit missing from the cache (NASA); None = cache only.

    ``llm``: the free provider the Watchlist Analyst's investigation agent runs on (ADR 0005); None = rule-based
    proposals only (``llm_missing_reason`` says why in every analysis result).
    """
    rules = default_rules(thresholds)
    criteria = ProposalCriteria.from_thresholds(thresholds or AlertThresholds())
    reads = read_limiter or RateLimiter(capacity=240, per_second=4)
    writes = write_limiter or RateLimiter(capacity=20, per_second=0.2)
    app = FastAPI(title="ASTRAEA Planetary Defense API", openapi_url=None, docs_url=None, redoc_url=None)

    # ------------------------------------------------------------ plumbing

    @app.middleware("http")
    async def request_id(request: Request, call_next: Callable[[Request], Any]) -> Response:
        incoming = request.headers.get("X-Request-ID", "")
        request.state.request_id = incoming if _REQUEST_ID.match(incoming) else uuidlib.uuid4().hex[:16]
        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        return response

    @app.exception_handler(ApiError)
    async def on_api_error(request: Request, exc: ApiError) -> JSONResponse:
        return error_response(request, exc)

    @app.exception_handler(NeoError)
    async def on_domain_error(request: Request, exc: NeoError) -> JSONResponse:
        err = from_domain(exc)
        if err.status >= 500:
            logger.warning("%s %s failed [%s]: %s", request.method, request.url.path, request.state.request_id, exc)
        return error_response(request, err)

    @app.exception_handler(RequestValidationError)
    async def on_invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
        return error_response(request, classify(exc.errors(), body=False))

    @app.exception_handler(StarletteHTTPException)
    async def on_http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = "NOT_FOUND" if exc.status_code == 404 else "BAD_REQUEST"
        return error_response(request, ApiError(exc.status_code, code, str(exc.detail)))

    @app.exception_handler(Exception)
    async def on_bug(request: Request, exc: Exception) -> JSONResponse:
        logger.exception("Unhandled error [%s]", getattr(request.state, "request_id", "unknown"))
        return error_response(request, ApiError(500, "INTERNAL_ERROR", "An unexpected error occurred."))

    def service() -> Iterator[CatalogService]:
        with open_connection() as conn:
            yield CatalogService(ObjectRepository(conn), AsteroidRepository(conn), OrbitRepository(conn),
                                 WatchlistRepository(conn))

    def trajectory_service() -> Iterator[CatalogService]:
        """Like service(), plus NASA for orbits missing from the cache."""
        with open_connection() as conn, (open_orbit_source() if open_orbit_source else nullcontext(None)) as source:
            yield CatalogService(ObjectRepository(conn), AsteroidRepository(conn), OrbitRepository(conn),
                                 WatchlistRepository(conn), orbit_source=source, orbit_max_age=orbit_max_age)

    def analyst() -> Iterator[WatchlistAnalyst]:
        with open_connection() as conn:
            objects, orbits = ObjectRepository(conn), OrbitRepository(conn)
            catalog = CatalogService(objects, AsteroidRepository(conn), orbits, WatchlistRepository(conn))
            yield WatchlistAnalyst(objects, orbits, ProposalRepository(conn), rules, criteria,
                                   inspect=catalog.get_object, chat=llm, chat_missing_reason=llm_missing_reason)

    def client_of(request: Request) -> str:
        return request.client.host if request.client else "unknown"

    def limit_reads(request: Request) -> None:
        reads.check(client_of(request))

    def limit_writes(request: Request) -> None:
        writes.check(client_of(request))

    async def raw_body(request: Request) -> bytes:
        return await request.body()

    # ------------------------------------------------------------ routes

    @app.get(f"{PREFIX}/objects", dependencies=[Depends(limit_reads)])
    def list_objects(
        svc: Annotated[CatalogService, Depends(service)],
        q: Annotated[str | None, Query(min_length=1, max_length=100)] = None,
        hazardous: bool | None = None,
        max_distance_ld: Annotated[float | None, Query(gt=0, le=10_000)] = None,
        min_velocity_km_s: Annotated[float | None, Query(ge=0, le=1_000)] = None,
        min_severity: SeverityName | None = None,
        watched: bool | None = None,
        approach_from: date | None = None,
        approach_to: date | None = None,
        sort: SortKey = "-approach_date",
        limit: Annotated[int, Query(ge=1, le=100)] = 25,
        offset: Annotated[int, Query(ge=0, le=100_000)] = 0,
    ) -> JSONResponse:
        try:
            query = ObjectQuery(
                q=q, hazardous=hazardous, max_distance_ld=max_distance_ld, min_velocity_km_s=min_velocity_km_s,
                min_severity=Severity[min_severity.upper()] if min_severity else None,
                approach_from=approach_from, approach_to=approach_to, watched=watched, sort=sort, limit=limit,
                offset=offset,
            )
        except ValueError as exc:  # parameters that are fine alone but not together
            raise ApiError(400, "BAD_REQUEST", "The request has invalid parameters.",
                           [ErrorDetail(field="query.approach_from", reason=str(exc))]) from exc
        page = svc.list_objects(query)
        body = ObjectPage(items=[ObjectSummary.of(r) for r in page.rows],
                          pagination=Pagination.of(page.total, limit, offset))
        return JSONResponse(body.model_dump(mode="json"))

    @app.get(PREFIX + "/objects/{neo_reference_id}", dependencies=[Depends(limit_reads)])
    def get_object(
        svc: Annotated[CatalogService, Depends(service)], neo_reference_id: Annotated[NeoId, PathParam()]
    ) -> JSONResponse:
        detail = svc.get_object(neo_reference_id)
        return JSONResponse(ObjectDetailOut.of_detail(detail, today()).model_dump(mode="json"))

    @app.get(PREFIX + "/objects/{neo_reference_id}/trajectory", dependencies=[Depends(limit_reads)])
    def get_object_trajectory(
        svc: Annotated[CatalogService, Depends(trajectory_service)],
        neo_reference_id: Annotated[NeoId, PathParam()],
        which: Annotated[Literal["latest", "next"], Query(alias="pass")] = "latest",
    ) -> JSONResponse:
        result = svc.trajectory(neo_reference_id, which, today())
        found = svc.get_object(neo_reference_id).row  # name and hazard flag, as listed
        body = TrajectoryOut.of(neo_reference_id, found.name, found.is_potentially_hazardous, which, result.payload,
                                result.orbit_origin.value if result.orbit_origin else None, result.provenance)
        return JSONResponse(body.model_dump(mode="json", by_alias=True))

    @app.get(f"{PREFIX}/watchlist", dependencies=[Depends(limit_reads)])
    def list_watchlist_entries(
        svc: Annotated[CatalogService, Depends(service)],
        limit: Annotated[int, Query(ge=1, le=100)] = 25,
        offset: Annotated[int, Query(ge=0, le=100_000)] = 0,
    ) -> JSONResponse:
        page = svc.list_watchlist(limit, offset)
        body = WatchlistPageOut(items=[WatchlistEntryOut.of(e) for e in page.entries],
                                pagination=Pagination.of(page.total, limit, offset))
        return JSONResponse(body.model_dump(mode="json"))

    @app.get(f"{PREFIX}/summary", dependencies=[Depends(limit_reads)])
    def get_summary(svc: Annotated[CatalogService, Depends(service)]) -> JSONResponse:
        return JSONResponse(SummaryOut.of(svc.summary(today())).model_dump(mode="json"))

    @app.post(f"{PREFIX}/watchlist", status_code=201, dependencies=[Depends(limit_writes)])
    def create_watchlist_entry(
        svc: Annotated[CatalogService, Depends(service)],
        body: Annotated[bytes, Depends(raw_body)],
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", min_length=8, max_length=128,
                                                      pattern=r"^[A-Za-z0-9_.:-]+$")] = None,
    ) -> JSONResponse:
        try:
            payload = WatchlistEntryCreate.model_validate_json(body or b"")
        except ValidationError as exc:
            raise classify(exc.errors(), body=True) from exc
        request = WatchRequest(neo_reference_id=payload.neo_reference_id, priority=Priority(payload.priority),
                               alert_threshold_ld=payload.alert_threshold_ld, note=payload.note,
                               tags=tuple(payload.tags))
        result = svc.watch(request, idempotency_key)
        return JSONResponse(
            WatchlistEntryOut.of(result.entry).model_dump(mode="json"), status_code=201,
            headers={"Location": f"{PREFIX}/objects/{result.entry.neo_reference_id}",
                     "Idempotent-Replayed": "true" if result.replayed else "false"},
        )

    # ------------------------------------------------------------ watchlist proposals (ADR 0004)

    @app.get(f"{PREFIX}/watchlist-proposals", dependencies=[Depends(limit_reads)])
    def list_watchlist_proposals(
        svc: Annotated[WatchlistAnalyst, Depends(analyst)],
        status: ProposalStatus | None = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 25,
        offset: Annotated[int, Query(ge=0, le=100_000)] = 0,
    ) -> JSONResponse:
        items, total = svc.proposals(status, limit, offset)
        body = WatchlistProposalPageOut(items=[WatchlistProposalOut.of(p) for p in items],
                                        pagination=Pagination.of(total, limit, offset))
        return JSONResponse(body.model_dump(mode="json"))

    @app.post(f"{PREFIX}/watchlist-proposals/analyze", dependencies=[Depends(limit_writes)])
    def analyze_watchlist_candidates(
        svc: Annotated[WatchlistAnalyst, Depends(analyst)],
        body: Annotated[bytes, Depends(raw_body)],
    ) -> JSONResponse:
        try:
            payload = AnalyzeRequestIn.model_validate_json(body) if body.strip() else AnalyzeRequestIn()
        except ValidationError as exc:
            raise classify(exc.errors(), body=True) from exc
        out = svc.analyze(today(), max_proposals=payload.max_proposals, horizon_days=payload.horizon_days,
                          use_llm=payload.use_llm)
        result = AnalysisResultOut(
            candidates=out.candidates, created=out.created, updated=out.updated, unchanged=out.unchanged,
            source=out.source, provider=out.provider, model=out.model,
            fallback_used=out.fallback_used, fallback_reason=out.fallback_reason, agent_turns=out.agent_turns,
            skipped=[SkippedOut(neo_reference_id=s.neo_reference_id, name=s.name, reason=s.reason)
                     for s in out.skipped],
            proposals=[WatchlistProposalOut.of(p) for p in out.proposals])
        return JSONResponse(result.model_dump(mode="json"))

    @app.post(PREFIX + "/watchlist-proposals/{proposal_id}/approve", dependencies=[Depends(limit_writes)])
    def approve_watchlist_proposal(
        svc: Annotated[WatchlistAnalyst, Depends(analyst)],
        proposal_id: Annotated[uuidlib.UUID, PathParam()],
        body: Annotated[bytes, Depends(raw_body)],
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", min_length=8, max_length=128,
                                                      pattern=r"^[A-Za-z0-9_.:-]+$")] = None,
    ) -> JSONResponse:
        try:
            payload = ApprovalRequestIn.model_validate_json(body) if body.strip() else ApprovalRequestIn()
        except ValidationError as exc:
            raise classify(exc.errors(), body=True) from exc
        choice = ApprovalChoice(priority=payload.priority, alert_threshold_ld=payload.alert_threshold_ld,
                                note=payload.note, tags=tuple(payload.tags))
        result = svc.approve(str(proposal_id), choice, idempotency_key)
        headers = {"Idempotent-Replayed": "true" if result.replayed else "false"}
        if result.created:
            headers["Location"] = f"{PREFIX}/objects/{result.entry.neo_reference_id}"
        return JSONResponse(WatchlistEntryOut.of(result.entry).model_dump(mode="json"),
                            status_code=201 if result.created else 200, headers=headers)

    @app.post(PREFIX + "/watchlist-proposals/{proposal_id}/reject", dependencies=[Depends(limit_writes)])
    def reject_watchlist_proposal(
        svc: Annotated[WatchlistAnalyst, Depends(analyst)],
        proposal_id: Annotated[uuidlib.UUID, PathParam()],
    ) -> JSONResponse:
        return JSONResponse(WatchlistProposalOut.of(svc.reject(str(proposal_id))).model_dump(mode="json"))

    # ------------------------------------------------------------ contract and dashboard

    @app.get("/api/openapi.yaml", include_in_schema=False)
    def contract() -> FileResponse:
        return FileResponse(CONTRACT, media_type="application/yaml")

    @app.get("/api/docs", include_in_schema=False)
    def docs() -> HTMLResponse:
        return HTMLResponse(
            '<!doctype html><html><head><meta charset="utf-8"><title>ASTRAEA API</title></head><body>'
            '<redoc spec-url="/api/openapi.yaml"></redoc>'
            '<script src="https://cdn.jsdelivr.net/npm/redoc@2.5.1/bundles/redoc.standalone.js"></script>'
            "</body></html>"
        )

    @app.get("/viewport.html", include_in_schema=False)
    def viewport_page() -> HTMLResponse:
        """The 3D scene page; web/static/viewport-boot.js loads its geometry from GET /objects/{id}/trajectory."""
        page = INDEX_HTML.read_text("utf-8").replace("__THREE_VERSION__", THREE_VERSION)
        page = page.replace("__SCENE_JS__", 'import "./viewport-boot.js";').replace("__PAYLOAD__", "null")
        return HTMLResponse(page, headers=REVALIDATE)

    @app.get("/viewport-scene.js", include_in_schema=False)
    def viewport_scene() -> Response:
        return Response(SCENE_JS.read_text("utf-8").replace("__TEXTURE_BASE__", TEXTURE_BASE),
                        media_type="text/javascript", headers=REVALIDATE)

    if STATIC.is_dir():
        app.mount("/", RevalidatedStaticFiles(directory=STATIC, html=True), name="dashboard")
    return app


def main() -> None:  # pragma: no cover - starts a server
    """``neo-api``: serve the API and the dashboard on http://localhost:8010."""
    import argparse
    from contextlib import contextmanager

    import uvicorn

    from planetary_defense.config import Settings
    from planetary_defense.domain.errors import ConfigError, UpstreamError
    from planetary_defense.infrastructure.db import connect
    from planetary_defense.infrastructure.error_boundary import CircuitBreaker, GuardedOrbitSource
    from planetary_defense.infrastructure.nasa_client import INTERACTIVE, NeoWsClient

    parser = argparse.ArgumentParser(description="Serve the ASTRAEA REST API and dashboard.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8010)
    args = parser.parse_args()
    settings = Settings.load()

    @contextmanager
    def open_connection() -> Iterator[psycopg.Connection]:
        with connect(settings.db(), connect_timeout=3, application_name="neo-api") as conn:
            yield conn

    logging.basicConfig(level="INFO", format="%(asctime)s %(levelname)-8s %(name)s: %(message)s")
    open_orbit_source: OrbitSourceFactory | None = None
    try:
        key = settings.nasa_api_key()
    except ConfigError as exc:
        logging.getLogger(__name__).warning("3D trajectories use cached orbits only: %s", exc)
    else:
        breaker = CircuitBreaker(120, trips_on=(UpstreamError,))  # one outage skips NASA for everyone, briefly

        @contextmanager
        def nasa_orbit_source() -> Iterator[OrbitSource]:
            with NeoWsClient(key, profile=INTERACTIVE, user_agent="neo-api/1.0") as client:
                yield GuardedOrbitSource(client, breaker)

        open_orbit_source = nasa_orbit_source

    # The Watchlist Analyst's free LLM provider (ADR 0004); without one, the rules write the reasons.
    llm: ChatClient | None = None
    llm_missing_reason = "no LLM provider is configured"
    try:
        llm_config = settings.llm_config()
    except ConfigError as exc:
        llm_missing_reason = str(exc)
        logging.getLogger(__name__).warning("Watchlist Analyst uses rule-based reasons: %s", exc)
    else:
        if llm_config is not None:
            from planetary_defense.infrastructure.llm import HttpLlmClient

            llm = HttpLlmClient(llm_config)
            logging.getLogger(__name__).info("Watchlist Analyst agent runs on %s (%s)", llm.provider, llm.model)

    uvicorn.run(create_app(open_connection, open_orbit_source=open_orbit_source,
                           orbit_max_age=settings.orbit_cache_max_age(), llm=llm,
                           llm_missing_reason=llm_missing_reason, thresholds=settings.alert_thresholds()),
                host=args.host, port=args.port)
