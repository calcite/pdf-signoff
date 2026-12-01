"""Protected, single-invocation local review server boundary."""

from __future__ import annotations

import logging
import secrets
import socket
from collections.abc import Callable, Sequence
from functools import partial
from ipaddress import ip_address
from pathlib import Path
from threading import Event, Lock, Thread
from time import monotonic, sleep
from typing import Literal, Protocol
from urllib.parse import quote, urlsplit

import uvicorn
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from pydantic import ConfigDict, Field, HttpUrl, ValidationError
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp

from pdf_signoff.crypto import L1Signer, L1SigningError
from pdf_signoff.inspection import (
    PdfInspection,
    SignatureInspection,
    inspect_pdf,
    inspect_signature_png,
    validate_profile_match,
)
from pdf_signoff.output import OutputError
from pdf_signoff.profile import (
    Placement,
    PlacementProfile,
    ProfileModel,
    build_final_profile,
    validate_placements,
)
from pdf_signoff.stamping import StampingError, stamp_l0

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 0
PACKAGED_FRONTEND = Path(__file__).with_name("web_dist")
SESSION_TOKEN_BYTES = 32
SESSION_COOKIE = "pdf_signoff_session"
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "base-uri 'none'; "
    "connect-src 'self'; "
    "font-src 'self'; "
    "frame-ancestors 'none'; "
    "img-src 'self'; "
    "object-src 'none'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "worker-src 'self'"
)

_UVICORN_LOG_CONFIG = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "default": {
            "()": "uvicorn.logging.DefaultFormatter",
            "fmt": "%(levelprefix)s %(message)s",
            "use_colors": None,
        }
    },
    "handlers": {
        "default": {
            "class": "logging.StreamHandler",
            "formatter": "default",
            "stream": "ext://sys.stderr",
        }
    },
    "loggers": {
        "uvicorn": {
            "handlers": ["default"],
            "level": "INFO",
            "propagate": False,
        },
        "uvicorn.error": {"level": "INFO"},
        "uvicorn.access": {
            "handlers": [],
            "level": "WARNING",
            "propagate": False,
        },
    },
}


class SaveRequest(ProfileModel):
    """The browser may submit normalized placements and nothing else."""

    placements: list[Placement]


class SaveResponse(ProfileModel):
    """Minimal successful browser response."""

    ok: Literal[True] = True


class SessionMetadata(ProfileModel):
    """Path-free metadata needed by the placement frontend."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    page_count: int = Field(serialization_alias="pageCount")
    document_name: str = Field(serialization_alias="documentName")
    initial_placements: list[Placement] = Field(serialization_alias="initialPlacements")
    default_signature_width: float = Field(serialization_alias="defaultSignatureWidth")


class SessionInactiveError(RuntimeError):
    """The one-shot review session no longer accepts operations."""


class ReviewAccess(Protocol):
    """Interface used by the protected app and server lifecycle."""

    @property
    def token(self) -> str: ...

    @property
    def is_active(self) -> bool: ...

    def matches_token(self, candidate: str | None) -> bool: ...

    def close(self) -> None: ...


class ReviewCredential:
    def __init__(self) -> None:
        self._token = secrets.token_urlsafe(SESSION_TOKEN_BYTES)

    @property
    def token(self) -> str:
        """Return the secret used only to bootstrap the local browser session."""
        return self._token

    def matches_token(self, candidate: str | None) -> bool:
        """Compare an untrusted credential without ordinary string timing leakage."""
        return candidate is not None and secrets.compare_digest(candidate, self._token)


def sign_review_pdf(
    *,
    input_pdf: Path,
    output_pdf: Path,
    signature_png: Path,
    pdf: PdfInspection,
    signature: SignatureInspection,
    placements: Sequence[Placement],
    input_profile: PlacementProfile | None,
    overwrite: bool = False,
    finalize: Callable[[PlacementProfile, Path], None] | None = None,
) -> PlacementProfile:
    """Apply approved placements and bind the final profile to the commit."""
    profile = build_final_profile(
        source_sha256=pdf.sha256,
        pages=pdf.pages,
        placements=placements,
        input_profile=input_profile,
    )
    stamp_l0(
        input_pdf,
        signature_png,
        output_pdf,
        placements,
        pages=pdf.pages,
        signature=signature,
        overwrite=overwrite,
        finalize=partial(finalize, profile) if finalize is not None else None,
    )
    return profile


class ReviewSession(ReviewCredential):
    """Private state and shared signing pipeline for one fixed invocation."""

    def __init__(
        self,
        *,
        input_pdf: Path,
        signature_png: Path,
        output_pdf: Path,
        pdf: PdfInspection,
        signature: SignatureInspection,
        input_profile: PlacementProfile | None = None,
        default_signature_width: float = 0.16,
        overwrite: bool = False,
        l1_signer: L1Signer | None = None,
    ) -> None:
        super().__init__()
        if not 0 < default_signature_width <= 1:
            raise ValueError(
                "default signature width must be greater than 0 and at most 1"
            )
        self._input_pdf = input_pdf
        self._signature_png = signature_png
        self._output_pdf = output_pdf
        self._pdf = pdf
        self._signature = signature
        self._input_profile = input_profile
        self._default_signature_width = default_signature_width
        self._overwrite = overwrite
        self._l1_signer = l1_signer
        self._state: Literal["active", "saving", "saved", "closed"] = "active"
        self._result: PlacementProfile | None = None
        self._lock = Lock()
        self._finished = Event()

    @property
    def input_pdf(self) -> Path:
        """Return the fixed PDF selected for this review session."""
        return self._input_pdf

    @property
    def signature_png(self) -> Path:
        """Return the fixed signature image selected for this review session."""
        return self._signature_png

    @property
    def is_active(self) -> bool:
        """Return whether a new authenticated operation may begin."""
        with self._lock:
            return self._state == "active"

    @property
    def metadata(self) -> SessionMetadata:
        """Build safe metadata without exposing invocation paths or hashes."""
        placements = (
            list(self._input_profile.placements)
            if self._input_profile is not None
            else []
        )
        return SessionMetadata(
            page_count=self._pdf.page_count,
            document_name=self._input_pdf.name,
            initial_placements=placements,
            default_signature_width=self._default_signature_width,
        )

    def save(self, placements: object) -> PlacementProfile:
        """Validate, stamp, and build the final profile for one save attempt."""
        validated = validate_placements(
            placements,
            page_count=self._pdf.page_count,
            require_non_empty=True,
        )
        with self._lock:
            if self._state != "active":
                raise SessionInactiveError("Review session is no longer active.")
            self._state = "saving"

        try:
            return sign_review_pdf(
                input_pdf=self._input_pdf,
                output_pdf=self._output_pdf,
                signature_png=self._signature_png,
                pdf=self._pdf,
                signature=self._signature,
                placements=validated,
                input_profile=self._input_profile,
                overwrite=self._overwrite,
                finalize=self._finalize_l1 if self._l1_signer is not None else None,
            )
        except Exception:
            with self._lock:
                self._state = "active"
            raise

    def _finalize_l1(self, _profile: PlacementProfile, path: Path) -> None:
        assert self._l1_signer is not None
        self._l1_signer.sign(path)

    def finish_save(self, profile: PlacementProfile) -> None:
        """Consume the session after FastAPI has completed the success response."""
        with self._lock:
            if self._state != "saving":
                raise SessionInactiveError("Review session has no pending save.")
            self._result = profile
            self._state = "saved"
            self._finished.set()

    def close(self) -> None:
        """Invalidate a session when its owning CLI/server lifetime ends."""
        with self._lock:
            if self._state != "saved":
                self._state = "closed"
            self._finished.set()

    def wait_for_result(self, timeout: float | None = None) -> PlacementProfile | None:
        """Wait for save or close; later CLI lifecycle code can consume the result."""
        self._finished.wait(timeout)
        with self._lock:
            return self._result


def prepare_review_session(
    *,
    input_pdf: Path,
    signature_png: Path,
    output_pdf: Path,
    input_profile: PlacementProfile | None = None,
    default_signature_width: float = 0.16,
    overwrite: bool = False,
    l1_signer: L1Signer | None = None,
    pdf: PdfInspection | None = None,
) -> ReviewSession:
    """Inspect fixed invocation resources and create a protected session."""
    pdf = inspect_pdf(input_pdf) if pdf is None else pdf
    signature = inspect_signature_png(signature_png)
    if input_profile is not None:
        validate_profile_match(input_profile, pdf)
    return ReviewSession(
        input_pdf=input_pdf,
        signature_png=signature_png,
        output_pdf=output_pdf,
        pdf=pdf,
        signature=signature,
        input_profile=input_profile,
        default_signature_width=default_signature_width,
        overwrite=overwrite,
        l1_signer=l1_signer,
    )


class _SessionProtectionMiddleware(BaseHTTPMiddleware):
    def __init__(
        self,
        app: ASGIApp,
        *,
        session: ReviewAccess,
        allowed_hosts: set[str],
    ) -> None:
        super().__init__(app)
        self._session = session
        self._allowed_hosts = allowed_hosts

    async def dispatch(
        self,
        request: Request,
        call_next: RequestResponseEndpoint,
    ) -> Response:
        if request.headers.get("host") not in self._allowed_hosts:
            return _error_response(400, "Invalid Host header.")
        if not self._session.is_active:
            return _error_response(401, "Review session is no longer active.")
        if not _is_same_origin(request):
            return _error_response(403, "Cross-origin requests are not allowed.")

        bootstrap_token = request.query_params.get("token")
        if request.method == "GET" and request.url.path == "/" and bootstrap_token:
            if not self._session.matches_token(bootstrap_token):
                return _error_response(401, "Invalid review session.")
            response = RedirectResponse("/", status_code=303)
            response.set_cookie(
                SESSION_COOKIE,
                self._session.token,
                httponly=True,
                samesite="strict",
                secure=False,
            )
            return _harden(response)

        if not self._session.matches_token(_request_token(request)):
            return _error_response(401, "Invalid review session.")
        return _harden(await call_next(request))


def create_protected_review_app(
    session: ReviewAccess,
    *,
    frontend_directory: Path | None = None,
) -> FastAPI:
    """Set up the shared authentication, frontend and security headers."""
    app = FastAPI(
        title="PDF Signoff local review",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.review_session = session
    # TestClient uses this host until ReviewServer replaces it with its bound address.
    allowed_hosts = {"testserver"}
    app.state.review_allowed_hosts = allowed_hosts
    app.add_middleware(
        _SessionProtectionMiddleware,
        session=session,
        allowed_hosts=allowed_hosts,
    )

    frontend_index: Path | None = None
    if frontend_directory is not None:
        frontend_index = frontend_directory / "index.html"
        assets_directory = frontend_directory / "assets"
        if not frontend_index.is_file() or not assets_directory.is_dir():
            raise ValueError("frontend directory must contain index.html and assets/")
        app.mount(
            "/assets",
            StaticFiles(directory=assets_directory, check_dir=True),
            name="frontend-assets",
        )

    @app.exception_handler(RequestValidationError)
    async def invalid_request(
        _request: Request,
        _error: RequestValidationError,
    ) -> JSONResponse:
        return _error_response(422, "Invalid request.")

    @app.get("/", include_in_schema=False)
    async def frontend() -> Response:
        if frontend_index is None:
            raise HTTPException(status_code=404, detail="Frontend is not installed.")
        return FileResponse(frontend_index, media_type="text/html")

    return app


def create_review_app(
    session: ReviewSession,
    *,
    frontend_directory: Path | None = None,
) -> FastAPI:
    """Create the narrowly scoped ASGI application for one PDF."""
    app = create_protected_review_app(session, frontend_directory=frontend_directory)

    @app.get("/api/document", include_in_schema=False)
    async def document() -> FileResponse:
        return FileResponse(session.input_pdf, media_type="application/pdf")

    @app.get("/api/signature", include_in_schema=False)
    async def signature() -> FileResponse:
        return FileResponse(session.signature_png, media_type="image/png")

    @app.get(
        "/api/session",
        response_model=SessionMetadata,
        response_model_by_alias=True,
        include_in_schema=False,
    )
    async def metadata() -> SessionMetadata:
        return session.metadata

    @app.post(
        "/api/save",
        response_model=SaveResponse,
        include_in_schema=False,
    )
    def save(
        request: SaveRequest,
        background_tasks: BackgroundTasks,
    ) -> SaveResponse:
        try:
            profile = session.save(request.placements)
        except SessionInactiveError as exc:
            raise HTTPException(
                status_code=409, detail="Save is already complete."
            ) from exc
        except (ValueError, StampingError) as exc:
            raise HTTPException(status_code=422, detail="Invalid placements.") from exc
        except OutputError as exc:
            raise HTTPException(
                status_code=409, detail="Output cannot be written."
            ) from exc
        except L1SigningError as exc:
            raise HTTPException(
                status_code=500, detail="Cryptographic signing failed."
            ) from exc
        background_tasks.add_task(session.finish_save, profile)
        return SaveResponse()

    return app


class ReviewServer:
    """Threaded Uvicorn handle with an observable pre-bound ephemeral port."""

    def __init__(
        self,
        app: FastAPI,
        *,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        public_url: str = "",
        startup_timeout: float = 5.0,
        log_level: str | int = logging.INFO,
    ) -> None:
        address = ip_address(host)
        if not 0 <= port <= 65535:
            raise ValueError("review server port must be between 0 and 65535")
        if startup_timeout <= 0:
            raise ValueError("startup timeout must be greater than zero")
        self.app = app
        self.host = str(address)
        self._url_host = (
            ("::1" if address.version == 6 else "127.0.0.1")
            if address.is_unspecified
            else self.host
        )
        self._public_url = _normalize_public_url(public_url) if public_url else ""
        self.requested_port = port
        self.startup_timeout = startup_timeout
        self.log_level = log_level
        self.port: int | None = None
        self._socket: socket.socket | None = None
        self._server: uvicorn.Server | None = None
        self._thread: Thread | None = None

    @property
    def url(self) -> str:
        """Return the secret bootstrap URL only to the owning CLI integration."""
        if self.port is None:
            raise RuntimeError("review server has not started")
        base_url = self._public_url or _normalize_public_url(
            f"http://{_host_header(self._url_host, self.port)}"
        )
        token = quote(self.app.state.review_session.token, safe="")
        return f"{base_url}/?token={token}"

    def start(self) -> ReviewServer:
        """Bind and start Uvicorn, preserving port 0's selected port."""
        if self._thread is not None:
            raise RuntimeError("review server has already started")
        family = socket.AF_INET6 if ":" in self.host else socket.AF_INET
        bound_socket = socket.socket(family, socket.SOCK_STREAM)
        try:
            bound_socket.bind((self.host, self.requested_port))
            bound_socket.listen(128)
            self.port = int(bound_socket.getsockname()[1])
            allowed_hosts: set[str] = self.app.state.review_allowed_hosts
            allowed_hosts.clear()
            allowed_hosts.add(urlsplit(self.url).netloc)
            config = uvicorn.Config(
                self.app,
                host=self.host,
                port=self.port,
                access_log=False,
                log_config=_UVICORN_LOG_CONFIG,
                log_level=self.log_level,
            )
            self._socket = bound_socket
            self._server = uvicorn.Server(config)
            self._thread = Thread(
                target=self._server.run,
                kwargs={"sockets": [bound_socket]},
                name="pdf-signoff-review-server",
                daemon=True,
            )
            self._thread.start()
            deadline = monotonic() + self.startup_timeout
            while not self._server.started:
                if not self._thread.is_alive():
                    raise RuntimeError("review server failed to start")
                if monotonic() >= deadline:
                    raise RuntimeError("review server startup timed out")
                sleep(0.01)
        except Exception:
            bound_socket.close()
            self.stop()
            raise
        return self

    def stop(self) -> None:
        """Stop Uvicorn and invalidate the session owned by this server."""
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=self.startup_timeout)
            if self._thread.is_alive():
                logging.getLogger(__name__).error("Review server did not stop cleanly.")
        if self._socket is not None:
            self._socket.close()
        session: ReviewAccess = self.app.state.review_session
        session.close()

    def __enter__(self) -> ReviewServer:
        return self.start()

    def __exit__(self, *_exc_info: object) -> None:
        self.stop()


def _request_token(request: Request) -> str | None:
    authorization = request.headers.get("authorization")
    if authorization is not None:
        scheme, separator, credential = authorization.partition(" ")
        if separator and scheme.lower() == "bearer":
            return credential
    return request.cookies.get(SESSION_COOKIE)


def _host_header(host: str, port: int) -> str:
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def _normalize_public_url(value: str) -> str:
    message = (
        "public_url must be an HTTP(S) origin with a host and optional port, "
        "without credentials, a path, query or fragment"
    )
    try:
        # Check raw input before the URL parser can strip controls or normalize paths.
        raw = urlsplit(value)
        if (
            not value.isascii()
            or any(character.isspace() or ord(character) < 32 for character in value)
            or "\\" in value
            or "?" in value
            or "#" in value
            or raw.path not in {"", "/"}
            or raw.username is not None
            or raw.password is not None
        ):
            raise ValueError(message)
        normalized = str(HttpUrl(value)).removesuffix("/")
        parsed = urlsplit(normalized)
        if parsed.port == 0 or parsed.hostname in {"0.0.0.0", "::"}:
            raise ValueError(message)
    except (ValueError, ValidationError) as exc:
        # Do not echo untrusted URLs, which may contain credentials, in diagnostics.
        raise ValueError(message) from exc
    return normalized


def _is_same_origin(request: Request) -> bool:
    origin = request.headers.get("origin")
    if origin is None:
        return request.headers.get("sec-fetch-site") != "cross-site"
    parsed = urlsplit(origin)
    return parsed.scheme in {"http", "https"} and parsed.netloc == request.headers.get(
        "host"
    )


def _error_response(status_code: int, detail: str) -> JSONResponse:
    response = JSONResponse({"detail": detail}, status_code=status_code)
    _harden(response)
    return response


def _harden(response: Response) -> Response:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Content-Security-Policy"] = CONTENT_SECURITY_POLICY
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response
