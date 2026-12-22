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
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import AbstractContextManager, asynccontextmanager, nullcontext
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Final, Literal
from urllib.parse import quote

import psycopg
from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi import Path as PathParam
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.routing import Route

from planetary_defense.api import auth as sessions
from planetary_defense.api.edge import ForwardedFor, policy_for, security_headers
from planetary_defense.api.errors import ApiError, RateLimiter, classify, error_response, from_domain
from planetary_defense.api.schemas import (
    AgentListOut,
    AgentOut,
    AnalysisResultOut,
    AnalyzeRequestIn,
    ApprovalRequestIn,
    ErrorDetail,
    NeoId,
    ObjectDetailOut,
    ObjectPage,
    ObjectSummary,
    Pagination,
    SessionOut,
    SeverityName,
    SkippedOut,
    SummaryOut,
    TrajectoryOut,
    UserIn,
    UserListOut,
    UserOut,
    UserPatchIn,
    WatchlistEntryCreate,
    WatchlistEntryOut,
    WatchlistPageOut,
    WatchlistProposalOut,
    WatchlistProposalPageOut,
)
from planetary_defense.application import metrics as telemetry
from planetary_defense.application.catalog_service import CatalogService
from planetary_defense.application.enrich_orbit import DEFAULT_MAX_AGE
from planetary_defense.application.ports import ChatClient, OrbitSource
from planetary_defense.application.watchlist_analyst import WatchlistAnalyst
from planetary_defense.config import AuthConfig, McpConfig
from planetary_defense.domain.anomaly_rules import AlertThresholds, default_rules
from planetary_defense.domain.catalog import ObjectQuery, Priority, SortKey, WatchRequest
from planetary_defense.domain.errors import NeoError, SignUpFull, SignUpsToday
from planetary_defense.domain.models import Severity
from planetary_defense.domain.proposals import ApprovalChoice, ProposalCriteria, ProposalStatus
from planetary_defense.domain.users import normalize_email
from planetary_defense.infrastructure.catalog_repository import ObjectRepository, WatchlistRepository
from planetary_defense.infrastructure.proposal_repository import ProposalRepository
from planetary_defense.infrastructure.repository import AsteroidRepository, OrbitRepository
from planetary_defense.infrastructure.user_repository import UserRepository
from planetary_defense.web.viewport.bridge import page_template, scene_script

logger = logging.getLogger(__name__)

PREFIX: Final = "/api/v1"
MCP_PATH: Final = "/mcp"  # ADR 0010
REGISTER_PATH: Final = "/register"  # OAuth dynamic client registration for agents (ADR 0013)
STATIC_SUBJECT: Final = "admin"  # the static MCP token acts for the first admin (ADR 0015)
ROOT: Final = Path(__file__).resolve().parents[3]
CONTRACT: Final = ROOT / "openapi.yaml"
STATIC: Final = Path(__file__).resolve().parent.parent / "web" / "static"
_REQUEST_ID: Final = re.compile(r"^[A-Za-z0-9_.-]{8,64}$")

ConnectionFactory = Callable[[], AbstractContextManager[psycopg.Connection]]

#: Reachable without a session when sign-in is on: the login page, what it loads, and signing in or out.
OPEN_PATHS: Final = frozenset({"/login.html", "/login.js", "/nav.js", "/api.js", "/dom.js", "/app.css",
                               "/deep-space.svg", "/privacy.html", sessions.SIGNIN_PATH, sessions.CALLBACK_PATH,
                               f"{PREFIX}/auth/logout", "/livez", "/readyz"})

#: Pages only an admin may open: anyone else signed in is sent to the dashboard (the API behind them answers
#: 403 anyway; this keeps a non-admin from landing on a form they can't use).
ADMIN_PAGES: Final = frozenset({"/admin.html"})

#: Browsers must re-check the dashboard's files on every load (cheap: an unchanged file is a 304 via its ETag);
#: without it they guess a freshness lifetime and keep serving a stale app.css after an update.
REVALIDATE: Final = {"Cache-Control": "no-cache"}
#: The background video and its poster (web/static/media): large and rarely replaced, so cached for a day.
MEDIA_CACHE: Final = {"Cache-Control": "public, max-age=86400"}
#: web/static/vendor: third-party files under a versioned folder, so a URL's content never changes.
VENDOR_CACHE: Final = {"Cache-Control": "public, max-age=31536000, immutable"}
#: ReDoc for /api/docs, pinned with Subresource Integrity: the browser refuses it if one byte differs from the
#: release checked against npm (redoc@2.5.1, bundles/redoc.standalone.js).
REDOC_URL: Final = "https://cdn.jsdelivr.net/npm/redoc@2.5.1/bundles/redoc.standalone.js"
REDOC_SRI: Final = "sha384-up2uPEo+8XzxuLXKGY4DOk79DbbRclvlcx22QZ60aPWQf8LW69XJ8BWzLFewC05H"


class RevalidatedStaticFiles(StaticFiles):
    def file_response(self, *args: Any, **kwargs: Any) -> Response:
        response = super().file_response(*args, **kwargs)
        scope = kwargs.get("scope") if "scope" in kwargs else (args[2] if len(args) > 2 else {})
        path = str((scope or {}).get("path", ""))
        response.headers.update(VENDOR_CACHE if path.startswith("/vendor/") else
                                MEDIA_CACHE if path.startswith("/media/") else REVALIDATE)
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
    auth: AuthConfig | None = None,
    login_limiter: RateLimiter | None = None,
    registration_limiter: RateLimiter | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    mcp: McpConfig | None = None,
    google_tokens: sessions.GoogleTokens = sessions.exchange_code,
) -> FastAPI:
    """``open_orbit_source``: where trajectories fetch an orbit missing from the cache (NASA); None = cache only.

    ``llm``: the free provider the Watchlist Analyst's investigation agent runs on (ADR 0005); None = rule-based
    proposals only (``llm_missing_reason`` says why in every analysis result).

    ``auth``: sign-in with Google for the people on the allow-list (ADR 0014); None = no sign-in (local
    development). With it, every API call needs the session cookie (401 otherwise) and every page redirects to
    /login.html until signed in. ``google_tokens`` exchanges Google's code for ID token claims (tests fake it).

    ``mcp``: also serve the MCP server for LLM agents at /mcp (ADR 0010); it has its own bearer token instead
    of the session cookie.
    """
    rules = default_rules(thresholds)
    criteria = ProposalCriteria.from_thresholds(thresholds or AlertThresholds())
    reads = read_limiter or RateLimiter(capacity=240, per_second=4)
    writes = write_limiter or RateLimiter(capacity=20, per_second=0.2)
    logins = login_limiter or RateLimiter(capacity=10, per_second=0.05)  # then one attempt per 20 s
    # Agents register themselves (OAuth, ADR 0013) without signing in: 5 an hour per address, so nobody can fill
    # the registration limit (mcp_server/oauth.py MAX_CLIENTS) and keep real agents out.
    registrations = registration_limiter or RateLimiter(capacity=5, per_second=5 / 3600)
    mcp_app: Any = None
    oauth: Any = None
    lifespan: Any = None
    if mcp is not None:
        from planetary_defense.mcp_server.http import http_app
        from planetary_defense.mcp_server.server import Backend, build_server

        if mcp.public_url is not None:
            if auth is None:  # Settings.mcp() refuses this; a direct caller gets a clear error too
                raise ValueError("OAuth for /mcp needs sign-in: an admin approves each agent")
            from planetary_defense.mcp_server.oauth import AstraeaOAuthProvider, OAuthStore

            oauth = AstraeaOAuthProvider(OAuthStore(open_connection), public_url=mcp.public_url,
                                         session_secret=auth.session_secret, operator=STATIC_SUBJECT,
                                         static_token_sha256=mcp.token_sha256)
        def mcp_owner() -> str | None:
            """Whose watchlist an agent works on (ADR 0015): the user who approved it (its token's subject), or for
            the static token the first admin. Checked on every call, so pausing or removing the user stops it."""
            if auth is None:
                return None
            from mcp.server.auth.middleware.auth_context import get_access_token

            from planetary_defense.domain.errors import AccessRevoked

            token = get_access_token()
            subject = token.subject if token is not None else None
            with open_connection() as conn:
                users = UserRepository(conn, admin_email=auth.admin_email)
                user = users.get(subject) if subject not in (None, STATIC_SUBJECT) else users.first_admin()
            if user is None or not user.active:
                raise AccessRevoked("The ASTRAEA user this agent works for no longer has access.")
            return user.id

        mcp_server = build_server(Backend(open_connection, today=today, clock=clock, thresholds=thresholds, llm=llm,
                                          llm_missing_reason=llm_missing_reason, owner=mcp_owner),
                                  allow_writes=not mcp.read_only,
                                  oauth=oauth)
        mcp_app = http_app(mcp_server, mcp.token_sha256, oauth=oauth is not None)

        @asynccontextmanager
        async def run_mcp(_app: FastAPI) -> AsyncIterator[None]:
            async with mcp_server.session_manager.run():
                yield

        lifespan = run_mcp

    app = FastAPI(title="ASTRAEA Planetary Defense API", openapi_url=None, docs_url=None, redoc_url=None,
                  lifespan=lifespan)
    mcp_paths: frozenset[str] = frozenset()
    if mcp_app is not None:  # exactly these paths; not part of openapi.yaml
        from planetary_defense.mcp_server.oauth import OAUTH_PATHS

        mcp_paths = frozenset({MCP_PATH, *(OAUTH_PATHS if oauth is not None else ())})
        for path in sorted(mcp_paths):
            app.router.routes.insert(0, Route(path, endpoint=mcp_app))

    # ------------------------------------------------------------ plumbing

    def load_session(token: str) -> sessions.Session | None:
        """The signed-in user of a cookie, if the token is valid and the user still exists and is active."""
        assert auth is not None
        found = sessions.read(auth, token, clock())
        if found is None:
            return None
        user_id, expires = found
        with open_connection() as conn:
            user = UserRepository(conn).get(user_id)
        if user is None or not user.active:
            return None
        return sessions.Session(user.id, user.email, user.role, expires)

    # Declared first, so it runs inside request_id: even a 401 carries X-Request-ID.
    @app.middleware("http")
    async def require_session(request: Request, call_next: Callable[[Request], Any]) -> Response:
        mcp_call = request.url.path in mcp_paths  # its own bearer token, or OAuth's public endpoints
        if mcp_call and request.url.path == REGISTER_PATH and request.method == "POST":
            try:
                registrations.check(client_of(request))
            except ApiError as exc:
                logger.warning("Agent registrations from one address hit the limit [%s]", request.state.request_id)
                return error_response(request, exc)
        if auth is None or request.url.path in OPEN_PATHS or mcp_call:
            return await call_next(request)
        cookie = request.cookies.get(sessions.COOKIE)
        try:
            session = await run_in_threadpool(load_session, cookie) if cookie else None
        except NeoError as exc:  # the database is down: say so rather than "sign in"
            logger.warning("Session check failed [%s]: %s", request.state.request_id, exc)
            return error_response(request, from_domain(exc))
        if session is not None:
            if request.url.path in ADMIN_PAGES and session.role != "admin":
                return RedirectResponse("/", status_code=303)
            request.state.session = session
            return await call_next(request)
        if request.url.path.startswith(f"{PREFIX}/"):  # the API answers in JSON; pages redirect to the login
            return error_response(request, ApiError(401, "UNAUTHENTICATED", "Sign in to continue."))
        target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse(f"/login.html?next={quote(target, safe='')}", status_code=303)

    @app.middleware("http")
    async def request_id(request: Request, call_next: Callable[[Request], Any]) -> Response:
        incoming = request.headers.get("X-Request-ID", "")
        request.state.request_id = incoming if _REQUEST_ID.match(incoming) else uuidlib.uuid4().hex[:16]
        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        return response

    # Declared last, so it is the outermost: redirects to the login and error responses get the headers too.
    @app.middleware("http")
    async def add_security_headers(request: Request, call_next: Callable[[Request], Any]) -> Response:
        response = await call_next(request)
        security_headers(response.headers, https=request.url.scheme == "https")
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

    def owner_of(request: Request) -> str | None:
        """Whose watchlist a request works on (ADR 0015): the signed-in user's; None without sign-in."""
        session = getattr(request.state, "session", None)
        return session.user_id if session is not None else None

    def service(request: Request) -> Iterator[CatalogService]:
        owner = owner_of(request)
        with open_connection() as conn:
            yield CatalogService(ObjectRepository(conn, owner=owner), AsteroidRepository(conn), OrbitRepository(conn),
                                 WatchlistRepository(conn, owner=owner))

    def trajectory_service(request: Request) -> Iterator[CatalogService]:
        """Like service(), plus NASA for orbits missing from the cache."""
        owner = owner_of(request)
        with open_connection() as conn, (open_orbit_source() if open_orbit_source else nullcontext(None)) as source:
            yield CatalogService(ObjectRepository(conn, owner=owner), AsteroidRepository(conn), OrbitRepository(conn),
                                 WatchlistRepository(conn, owner=owner), orbit_source=source,
                                 orbit_max_age=orbit_max_age)

    def analyst(request: Request) -> Iterator[WatchlistAnalyst]:
        owner = owner_of(request)
        with open_connection() as conn:
            objects, orbits = ObjectRepository(conn, owner=owner), OrbitRepository(conn)
            catalog = CatalogService(objects, AsteroidRepository(conn), orbits, WatchlistRepository(conn, owner=owner))
            yield WatchlistAnalyst(objects, orbits, ProposalRepository(conn, owner=owner), rules, criteria,
                                   inspect=catalog.get_object, chat=llm, chat_missing_reason=llm_missing_reason)

    def client_of(request: Request) -> str:
        return request.client.host if request.client else "unknown"

    def limit_reads(request: Request) -> None:
        reads.check(client_of(request))

    def limit_writes(request: Request) -> None:
        writes.check(client_of(request))

    per_hour = auth.analyses_per_hour if auth else 0
    analyses = RateLimiter(capacity=per_hour, per_second=per_hour / 3600) if auth else None

    def limit_analyses(request: Request) -> None:
        """Each user may run the analyst a few times an hour: each run can spend the LLM quota. Admins aren't
        limited by it."""
        session = getattr(request.state, "session", None)
        if analyses is None or session is None or session.is_admin:
            return
        try:
            analyses.check(session.user_id)
        except ApiError as exc:
            minutes = max(1, -(-int(exc.headers.get("Retry-After", "60")) // 60))
            raise ApiError(429, "RATE_LIMITED",
                           f"You can run the analysis {per_hour} times an hour; try again in {minutes} "
                           f"minute{'' if minutes == 1 else 's'}.", headers=exc.headers) from None

    def users() -> Iterator[UserRepository]:
        with open_connection() as conn:
            yield UserRepository(conn, admin_email=auth.admin_email if auth else None)

    def admin_only(request: Request) -> str | None:
        """The acting admin's user ID (None without sign-in, local development); 403 for everyone else."""
        if auth is None:
            return None
        session = getattr(request.state, "session", None)
        if session is None or not session.is_admin:
            raise ApiError(403, "FORBIDDEN", "Only an admin can manage who has access.")
        return session.user_id

    async def raw_body(request: Request) -> bytes:
        return await request.body()

    # ------------------------------------------------------------ health (for probes and deploy checks)
    # Not /healthz: Cloud Run reserves paths ending in /healthz. Open without a session, outside openapi.yaml, and
    # deliberately terse: they say whether, never why (the reason goes to the log).

    @app.get("/livez", include_in_schema=False)
    def livez() -> JSONResponse:
        """The process answers requests. No database, so a slow or suspended Neon never restarts the container."""
        return JSONResponse({"status": "ok"}, headers={"Cache-Control": "no-store"})

    @app.get("/readyz", include_in_schema=False)
    def readyz() -> JSONResponse:
        """The process can reach the database (one ``SELECT 1``)."""
        try:
            with open_connection() as conn:
                conn.execute("SELECT 1")
        except Exception as exc:  # noqa: BLE001 - any failure means not ready
            logger.warning("Readiness check failed: %s", type(exc).__name__)
            return JSONResponse({"status": "unavailable"}, status_code=503, headers={"Cache-Control": "no-store"})
        return JSONResponse({"status": "ok"}, headers={"Cache-Control": "no-store"})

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

    @app.post(f"{PREFIX}/watchlist-proposals/analyze", dependencies=[Depends(limit_writes),
                                                                    Depends(limit_analyses)])
    def analyze_watchlist_candidates(
        svc: Annotated[WatchlistAnalyst, Depends(analyst)],
        body: Annotated[bytes, Depends(raw_body)],
    ) -> JSONResponse:
        try:
            payload = AnalyzeRequestIn.model_validate_json(body) if body.strip() else AnalyzeRequestIn()
        except ValidationError as exc:
            raise classify(exc.errors(), body=True) from exc
        out = svc.analyze(today(), max_proposals=payload.max_proposals, horizon_days=payload.horizon_days,
                          use_llm=payload.use_llm, now=clock())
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
        telemetry.DECISIONS.add(1, {"decision": "approve", "result": "replayed" if result.replayed
                                    else "added" if result.created else "updated_or_linked"})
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
        rejected = svc.reject(str(proposal_id))
        telemetry.DECISIONS.add(1, {"decision": "reject", "result": rejected.kind})
        return JSONResponse(WatchlistProposalOut.of(rejected).model_dump(mode="json"))

    # ------------------------------------------------------------ sign-in with Google (ADR 0014)

    no_store = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}

    @app.get(sessions.SIGNIN_PATH, include_in_schema=False, dependencies=[Depends(limit_reads)])
    def google_sign_in(next_path: Annotated[str | None, Query(alias="next", max_length=2048)] = None) -> Response:
        if auth is None:
            return RedirectResponse(sessions.safe_next(next_path), status_code=303)
        url, attempt = sessions.start(auth, clock(), next_path)
        response = RedirectResponse(url, status_code=303, headers=no_store)
        # Lax, not Strict: it must come back on Google's redirect to the callback (a top-level GET).
        response.set_cookie(sessions.SIGNIN_COOKIE, attempt, max_age=int(sessions.SIGNIN_TTL.total_seconds()),
                            path=sessions.SIGNIN_PATH, httponly=True, secure=auth.cookie_secure, samesite="lax")
        return response

    @app.get(sessions.CALLBACK_PATH, include_in_schema=False)
    def google_callback(
        request: Request,
        code: Annotated[str | None, Query(max_length=2048)] = None,
        state: Annotated[str | None, Query(max_length=512)] = None,
        error: Annotated[str | None, Query(max_length=256)] = None,
    ) -> Response:
        if auth is None:
            return RedirectResponse("/", status_code=303)

        def refused(reason: str) -> Response:
            assert auth is not None
            telemetry.LOGINS.add(1, {"outcome": reason})
            response = RedirectResponse(f"/login.html?error={reason}", status_code=303, headers=no_store)
            response.delete_cookie(sessions.SIGNIN_COOKIE, path=sessions.SIGNIN_PATH, httponly=True,
                                   secure=auth.cookie_secure, samesite="lax")
            return response

        try:
            logins.check(client_of(request))
        except ApiError:
            return refused("limited")
        if error is not None:
            return refused("cancelled" if error == "access_denied" else "failed")
        now = clock()
        attempt = sessions.resume(auth, request.cookies.get(sessions.SIGNIN_COOKIE), state, now)
        if attempt is None or not code:
            return refused("expired")
        try:
            subject, email = sessions.identity(auth, google_tokens(auth, code, attempt.verifier), attempt.nonce, now)
        except sessions.SignInFailed as exc:
            logger.warning("Google sign-in failed [%s]: %s", request.state.request_id, exc)
            return refused("failed")
        try:
            with open_connection() as conn:
                user = UserRepository(conn, admin_email=auth.admin_email).sign_in(
                    subject, email, now, sign_up_limit=auth.max_users if auth.open_signup else None,
                    sign_ups_per_day=auth.max_signups_per_day if auth.open_signup else None)
        except SignUpFull as exc:
            logger.warning("A new Google account couldn't sign up: %s [%s]", exc, request.state.request_id)
            return refused("full")
        except SignUpsToday as exc:
            logger.warning("A new Google account couldn't sign up: %s [%s]", exc, request.state.request_id)
            return refused("full_today")
        if user is None:  # no email in the log: this person isn't a user
            logger.info("A Google account that isn't on the list tried to sign in [%s]", request.state.request_id)
            return refused("not_invited")
        if not user.active:
            logger.info("Paused user %s tried to sign in [%s]", user.id, request.state.request_id)
            return refused("inactive")
        token, expires = sessions.issue(auth, now, user.id)
        response = HTMLResponse(sessions.continue_page(attempt.next), headers=no_store)
        response.set_cookie(sessions.COOKIE, token, max_age=max(1, int((expires - now).total_seconds())),
                            path="/", httponly=True, secure=auth.cookie_secure, samesite="strict")
        response.delete_cookie(sessions.SIGNIN_COOKIE, path=sessions.SIGNIN_PATH, httponly=True,
                               secure=auth.cookie_secure, samesite="lax")
        telemetry.LOGINS.add(1, {"outcome": "success", "account": user.role})
        logger.info("User %s signed in (%s) [%s]", user.id, user.role, request.state.request_id)
        return response

    @app.post(f"{PREFIX}/auth/logout", status_code=204, dependencies=[Depends(limit_writes)])
    def logout() -> Response:
        response = Response(status_code=204)
        response.delete_cookie(sessions.COOKIE, path="/", httponly=True,
                               secure=auth.cookie_secure if auth else False, samesite="strict")
        return response

    @app.get(f"{PREFIX}/auth/session", dependencies=[Depends(limit_reads)])
    def get_session(request: Request) -> JSONResponse:
        session = getattr(request.state, "session", None)
        body = SessionOut(auth_enabled=auth is not None, email=session.email if session else None,
                          role=session.role if session else None,
                          expires_at=session.expires_at if session else None)
        return JSONResponse(body.model_dump(mode="json"))

    # ------------------------------------------------------------ who has access (admins, ADR 0014)

    @app.get(f"{PREFIX}/users", dependencies=[Depends(limit_reads), Depends(admin_only)])
    def list_users(repo: Annotated[UserRepository, Depends(users)]) -> JSONResponse:
        return JSONResponse(UserListOut(items=[UserOut.of(u) for u in repo.all()]).model_dump(mode="json"))

    @app.post(f"{PREFIX}/users", status_code=201, dependencies=[Depends(limit_writes)])
    def add_user(
        repo: Annotated[UserRepository, Depends(users)],
        acting: Annotated[str | None, Depends(admin_only)],
        body: Annotated[bytes, Depends(raw_body)],
    ) -> JSONResponse:
        try:
            payload = UserIn.model_validate_json(body or b"")
        except ValidationError as exc:
            raise classify(exc.errors(), body=True) from exc
        email = normalize_email(payload.email)
        if email is None:
            raise ApiError(422, "VALIDATION_FAILED", "That is not an email address.",
                           [ErrorDetail(field="body.email", reason="expected an address like name@example.org")])
        user = repo.add(email, payload.role)
        logger.info("Admin %s added user %s (%s)", acting, user.id, user.role)
        return JSONResponse(UserOut.of(user).model_dump(mode="json"), status_code=201,
                            headers={"Location": f"{PREFIX}/users/{user.id}"})

    @app.patch(PREFIX + "/users/{user_id}", dependencies=[Depends(limit_writes)])
    def change_user(
        repo: Annotated[UserRepository, Depends(users)],
        acting: Annotated[str | None, Depends(admin_only)],
        user_id: Annotated[uuidlib.UUID, PathParam()],
        body: Annotated[bytes, Depends(raw_body)],
    ) -> JSONResponse:
        try:
            payload = UserPatchIn.model_validate_json(body or b"")
        except ValidationError as exc:
            raise classify(exc.errors(), body=True) from exc
        user = repo.update(str(user_id), role=payload.role, active=payload.active, acting=acting)
        logger.info("Admin %s changed user %s (%s, %s)", acting, user.id, user.role,
                    "active" if user.active else "paused")
        return JSONResponse(UserOut.of(user).model_dump(mode="json"))

    @app.delete(PREFIX + "/users/{user_id}", status_code=204, dependencies=[Depends(limit_writes)])
    def remove_user(
        repo: Annotated[UserRepository, Depends(users)],
        acting: Annotated[str | None, Depends(admin_only)],
        user_id: Annotated[uuidlib.UUID, PathParam()],
    ) -> Response:
        repo.delete(str(user_id), acting=acting)
        logger.info("Admin %s removed user %s", acting, user_id)
        return Response(status_code=204)

    # ------------------------------------------------------------ approving an agent (MCP OAuth, ADR 0013)

    if oauth is not None:
        from urllib.parse import parse_qs

        from planetary_defense.mcp_server.oauth import CONSENT_HEADERS, CONSENT_PATH, consent_html

        def consent_page(html: str, status: int = 200) -> HTMLResponse:
            return HTMLResponse(html, status_code=status, headers=CONSENT_HEADERS)

        @app.get(CONSENT_PATH, include_in_schema=False, dependencies=[Depends(limit_reads)])
        def oauth_consent(request: Request,
                          pending_request: Annotated[str, Query(alias="request", max_length=4096)] = "") -> Response:
            pending = oauth.pending(pending_request)  # any user on the list may connect agents (ADR 0016)
            if pending is None:
                return consent_page(consent_html(None, message="This request has expired or is not valid. Start "
                                                 "connecting again from the agent."), 400)
            return consent_page(consent_html(pending, request=pending_request, operator=request.state.session.email,
                                             read_only=mcp is not None and mcp.read_only))

        @app.post(CONSENT_PATH, include_in_schema=False, dependencies=[Depends(limit_writes)])
        async def oauth_decide(request: Request, body: Annotated[bytes, Depends(raw_body)]) -> Response:
            origin = request.headers.get("origin")
            if origin is not None and origin != oauth.public_url:
                return consent_page(consent_html(None, message="This answer did not come from this page."), 403)
            form = parse_qs(body.decode("utf-8", "replace"), max_num_fields=4)
            pending = oauth.pending((form.get("request") or [""])[0])
            if pending is None:
                return consent_page(consent_html(None, message="This request has expired or is not valid. Start "
                                                 "connecting again from the agent."), 400)
            allow = (form.get("decision") or [""])[0] == "allow"
            session = request.state.session
            return RedirectResponse(await oauth.decide(pending, allow, session.user_id), status_code=303,
                                    headers={"Cache-Control": "no-store"})

    # ------------------------------------------------------------ your agents (MCP OAuth, ADR 0016)

    from planetary_defense.mcp_server.oauth import OAuthStore as _AgentStore

    agent_store = _AgentStore(open_connection)

    def signed_in_user(request: Request) -> str | None:
        session = getattr(request.state, "session", None)
        return session.user_id if session is not None else None

    @app.get(f"{PREFIX}/agents", dependencies=[Depends(limit_reads)])
    def list_agents(user: Annotated[str | None, Depends(signed_in_user)]) -> JSONResponse:
        found = agent_store.connections(user) if user is not None else []
        items = [AgentOut(id=a.client_id, name=a.name or None, connected_at=a.connected_at,
                          expires_at=a.expires_at) for a in found]
        return JSONResponse(AgentListOut(items=items).model_dump(mode="json"))

    @app.delete(PREFIX + "/agents/{agent_id}", status_code=204, dependencies=[Depends(limit_writes)])
    def disconnect_agent(
        user: Annotated[str | None, Depends(signed_in_user)],
        agent_id: Annotated[str, PathParam(min_length=1, max_length=128)],
    ) -> Response:
        if user is None or not agent_store.disconnect(agent_id, user):
            raise ApiError(404, "NOT_FOUND", "No agent with this ID is connected for you.")
        logger.info("User %s disconnected MCP agent %s", user, agent_id)
        return Response(status_code=204)

    # ------------------------------------------------------------ contract and dashboard

    @app.get("/api/openapi.yaml", include_in_schema=False)
    def contract() -> FileResponse:
        return FileResponse(CONTRACT, media_type="application/yaml")

    docs_page = ('<!doctype html><html><head><meta charset="utf-8"><title>ASTRAEA API</title></head><body>'
                 '<redoc spec-url="/api/openapi.yaml"></redoc>'
                 f'<script src="{REDOC_URL}" integrity="{REDOC_SRI}" crossorigin="anonymous"></script>'
                 "</body></html>")
    # ReDoc runs its search in a worker made from a blob, and shows its own logo from cdn.redoc.ly (an image).
    docs_policy = policy_for(script_src="https://cdn.jsdelivr.net blob:", worker_src="'self' blob:",
                             img_src="https://cdn.redoc.ly")

    @app.get("/api/docs", include_in_schema=False)
    def docs() -> HTMLResponse:
        return HTMLResponse(docs_page, headers={"Content-Security-Policy": docs_policy})

    # The 3D scene page; web/static/viewport-boot.js loads its geometry from GET /objects/{id}/trajectory. Built
    # once: its inline scripts (the import map and the boot line) are allowed by their exact hash.
    viewport_html = page_template().replace("__SCENE_JS__", 'import "./viewport-boot.js";').replace(
        "__PAYLOAD__", "null")
    viewport_headers = {**REVALIDATE, "Content-Security-Policy": policy_for(viewport_html)}
    viewport_js = scene_script()

    @app.get("/viewport.html", include_in_schema=False)
    def viewport_page() -> HTMLResponse:
        return HTMLResponse(viewport_html, headers=viewport_headers)

    @app.get("/viewport-scene.js", include_in_schema=False)
    def viewport_scene() -> Response:
        return Response(viewport_js, media_type="text/javascript", headers=REVALIDATE)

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
    from planetary_defense.infrastructure.db import open_pool, pooled
    from planetary_defense.infrastructure.error_boundary import CircuitBreaker, GuardedOrbitSource
    from planetary_defense.infrastructure.nasa_client import INTERACTIVE, NeoWsClient

    parser = argparse.ArgumentParser(description="Serve the ASTRAEA REST API and dashboard.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8010)
    parser.add_argument("--new-session-secret", action="store_true",
                        help="Print a new AUTH_SESSION_SECRET (signs the session cookies, ADR 0014).")
    args = parser.parse_args()
    if args.new_session_secret:
        print(f"AUTH_SESSION_SECRET={sessions.new_session_secret()}")
        return
    settings = Settings.load()
    try:
        auth = settings.auth()
    except ConfigError as exc:
        raise SystemExit(f"Configuration error: {exc}") from None
    leftovers = sorted(k for k in settings.env if k in {"AUTH_USERNAME", "AUTH_PASSWORD_HASH"}
                       or k.startswith("AUTH_DEMO_"))
    if leftovers:  # the password and demo logins are gone (ADR 0014); these settings do nothing now
        print(f"Ignoring settings of the removed password login: {', '.join(leftovers)}")

    import atexit

    pool = open_pool(settings.db(), application_name="neo-api", connect_timeout=3)
    atexit.register(pool.close)

    def open_connection() -> AbstractContextManager[psycopg.Connection]:
        return pooled(pool)  # reuses connections within a burst of requests; none kept when idle

    from planetary_defense.infrastructure import log_format

    log_format.configure("INFO", settings)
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

    try:
        mcp = settings.mcp()
    except ConfigError as exc:
        raise SystemExit(f"Configuration error: {exc}") from None
    if mcp is not None:
        access = ("OAuth" + (" and the static token" if mcp.token_sha256 else "") if mcp.public_url
                  else "token required" if mcp.token_sha256 else "no token: localhost only")
        logging.getLogger(__name__).info("MCP server for agents at /mcp (%s, %s)", access,
                                         "read-only" if mcp.read_only else "read and write")
    app = create_app(open_connection, open_orbit_source=open_orbit_source,
                     orbit_max_age=settings.orbit_cache_max_age(), llm=llm,
                     llm_missing_reason=llm_missing_reason, thresholds=settings.alert_thresholds(), auth=auth,
                     mcp=mcp)
    try:
        telemetry_config = settings.telemetry()
    except ConfigError as exc:
        raise SystemExit(f"Configuration error: {exc}") from None
    if telemetry_config is not None:  # ADR 0009: traces, metrics and logs to TELEMETRY_OTLP_ENDPOINT
        import atexit

        from planetary_defense.infrastructure import telemetry as otel

        providers = otel.setup(telemetry_config, "astraea-api")
        otel.instrument_app(app, providers)
        system = otel.watch_system(open_connection, idle_aware=True)  # never wakes the database by itself
        telemetry.watch_process()

        @app.middleware("http")
        async def note_traffic(request: Request, call_next: Callable[[Request], Any]) -> Response:
            system.busy()
            return await call_next(request)

        atexit.register(otel.shutdown, providers)
    try:
        hops = settings.forwarded_hops()
    except ConfigError as exc:
        raise SystemExit(f"Configuration error: {exc}") from None
    # log_config=None: uvicorn's own loggers (startup, access lines) go through the root logger set up above, so
    # they get the same format (JSON on Cloud Run) instead of uvicorn's plain text. uvicorn's proxy handling is
    # off: ForwardedFor reads X-Forwarded-For from the right, so a client can't choose its own address.
    uvicorn.run(ForwardedFor(app, hops), host=args.host, port=args.port, proxy_headers=False, log_config=None)

