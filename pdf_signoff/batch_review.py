"""Forward-only interactive review of a manifest in one protected session."""

from dataclasses import dataclass
from functools import partial
from pathlib import Path
from threading import Event, Lock
from typing import Literal

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import Field
from starlette.background import BackgroundTask

from pdf_signoff.batch import (
    BatchItem,
    BatchManifest,
    BatchResultError,
    BatchResultFile,
    FailedItem,
    ItemId,
    SkippedItem,
    file_sha256,
    saved_output_matches,
)
from pdf_signoff.inspection import (
    InputInspectionError,
    PdfInspection,
    ProfileMismatchError,
    inspect_pdf,
    inspect_signature_png,
    validate_profile_match,
)
from pdf_signoff.output import OutputError, OutputExistsError, resolve_output_path
from pdf_signoff.profile import (
    Placement,
    PlacementProfile,
    ProfileModel,
    load_profile,
    validate_placements,
)
from pdf_signoff.server import (
    ReviewCredential,
    create_protected_review_app,
    sign_review_pdf,
)
from pdf_signoff.stamping import StampingError, validate_signature_aspect_ratios

OUTPUT_EXISTS = "Output already exists and will not be overwritten."
OUTPUT_UNAVAILABLE = "The input or output file could not be accessed."


class BatchAction(ProfileModel):
    item_id: ItemId = Field(alias="itemId")


class BatchSave(BatchAction):
    placements: list[Placement]


class BatchItemView(ProfileModel):
    id: ItemId
    position: int
    document_name: str = Field(serialization_alias="documentName")
    page_count: int = Field(serialization_alias="pageCount")
    initial_placements: list[Placement] = Field(serialization_alias="initialPlacements")
    notice: str | None = None
    error: str | None = None


class BatchSummaryItem(ProfileModel):
    id: ItemId
    document_name: str = Field(serialization_alias="documentName")
    status: Literal["saved", "skipped", "failed", "not_reviewed"]
    reason: str | None


class BatchView(ProfileModel):
    mode: Literal["batch"] = "batch"
    total: int
    default_signature_width: float = Field(serialization_alias="defaultSignatureWidth")
    item: BatchItemView | None = None
    summary: list[BatchSummaryItem] | None = None


@dataclass(frozen=True)
class PreparedItem:
    pdf: PdfInspection | None = None
    profile: PlacementProfile | None = None
    notice: str | None = None
    error: str | None = None


class BatchReviewSession(ReviewCredential):
    """Own the cursor and serialize every disposition with its checkpoint."""

    def __init__(
        self,
        manifest: BatchManifest,
        *,
        signature_png: Path,
        result_path: Path,
        default_signature_width: float,
    ) -> None:
        super().__init__()
        self.signature_png = signature_png
        if not signature_png.is_file():
            raise InputInspectionError("Signature PNG must be a regular file.")
        self._signature = inspect_signature_png(signature_png)
        self._signature_digest = file_sha256(signature_png)
        self._width = default_signature_width
        self._items = manifest.items
        self._index = 0
        self._current = self._prepare(self._items[0])
        self._results = BatchResultFile(result_path, manifest)
        self._lock = Lock()
        self._finished = Event()
        self._failure: BatchResultError | None = None

    @property
    def is_active(self) -> bool:
        return not self._finished.is_set()

    def close(self) -> None:
        self._finished.set()

    def wait_for_result(self) -> None:
        self._finished.wait()
        if self._failure is not None:
            raise self._failure

    def view(self) -> BatchView:
        with self._lock:
            return self._view()

    def document(self, item_id: str) -> Path:
        with self._lock:
            item = self._require_current(item_id)
            if self._current.pdf is None:
                raise HTTPException(status_code=404, detail="PDF is unavailable.")
            return item.input

    def decide(self, action: BatchAction) -> BatchView:
        with self._lock:
            item = self._require_current(action.item_id)
            try:
                if isinstance(action, BatchSave):
                    if not self._save(item, action.placements):
                        return self._view()
                elif self._current.error is not None:
                    self._results.record(
                        item.id, FailedItem(reason=self._current.error)
                    )
                else:
                    self._results.record(item.id, SkippedItem())
            except BatchResultError as exc:
                self._failure = exc
                raise

            self._index += 1
            if self._index < len(self._items):
                # Once the cursor advances, never reuse the previous preview
                # even if preparing the new item fails unexpectedly.
                self._current = PreparedItem(error=OUTPUT_UNAVAILABLE)
                self._current = self._prepare(self._items[self._index])
            return self._view()

    def _require_current(self, item_id: str) -> BatchItem:
        if (
            self._failure is not None
            or not self.is_active
            or self._index == len(self._items)
            or self._items[self._index].id != item_id
        ):
            raise HTTPException(
                status_code=409, detail="This item is no longer current."
            )
        return self._items[self._index]

    def _view(self) -> BatchView:
        view = BatchView(total=len(self._items), default_signature_width=self._width)
        if self._index == len(self._items):
            view.summary = []
            for item in self._items:
                outcome = self._results.result.items[item.id]
                view.summary.append(
                    BatchSummaryItem(
                        id=item.id,
                        document_name=item.display_name,
                        status=outcome.status,
                        reason=(
                            outcome.reason if isinstance(outcome, FailedItem) else None
                        ),
                    )
                )
        else:
            item = self._items[self._index]
            current = self._current
            view.item = BatchItemView(
                id=item.id,
                position=self._index + 1,
                document_name=item.display_name,
                page_count=current.pdf.page_count if current.pdf is not None else 0,
                initial_placements=(
                    current.profile.placements if current.profile is not None else []
                ),
                notice=current.notice,
                error=current.error,
            )
        return view

    def _prepare(self, item: BatchItem) -> PreparedItem:
        try:
            input_exists = item.input.is_file()
            output_directory_exists = item.output.parent.is_dir()
        except OSError:
            return PreparedItem(error=OUTPUT_UNAVAILABLE)
        if not input_exists:
            return PreparedItem(error="Input PDF is missing or is not a regular file.")
        try:
            pdf = inspect_pdf(item.input)
        except InputInspectionError as exc:
            # Inspection details can contain local paths and library diagnostics.
            return PreparedItem(error=str(exc).split(f": {item.input}", 1)[0])
        if pdf.has_cryptographic_signatures:
            return PreparedItem(
                error="Input PDF already has a cryptographic signature."
            )
        try:
            resolve_output_path(item.input, explicit_output=item.output)
        except OutputExistsError:
            return PreparedItem(error=OUTPUT_EXISTS)
        except OutputError:
            return PreparedItem(error="Output is not safely distinct from the input.")
        if not output_directory_exists:
            return PreparedItem(error="The output directory does not exist.")

        if item.profile_path is None:
            return PreparedItem(pdf=pdf)
        try:
            if not item.profile_path.is_file():
                raise ValueError("Placement profile must be a regular file.")
            profile = load_profile(item.profile_path)
            validate_profile_match(profile, pdf)
            validate_signature_aspect_ratios(
                profile.placements, pdf.pages, self._signature
            )
        except (OSError, ValueError, ProfileMismatchError, StampingError):
            return PreparedItem(
                pdf=pdf,
                notice="Invalid placement profile. Place the signature manually.",
            )
        return PreparedItem(pdf=pdf, profile=profile)

    def _save(self, item: BatchItem, placements: list[Placement]) -> bool:
        current = self._current
        pdf = current.pdf
        if pdf is None:
            raise HTTPException(status_code=409, detail="This item cannot be signed.")
        try:
            validated = validate_placements(
                placements, page_count=pdf.page_count, require_non_empty=True
            )
            validate_signature_aspect_ratios(validated, pdf.pages, self._signature)
        except (ValueError, StampingError) as exc:
            raise HTTPException(status_code=422, detail="Invalid placements.") from exc

        try:
            if not item.input.is_file() or file_sha256(item.input) != pdf.sha256:
                return self._fail(item, "Input PDF changed during review.")
            if (
                not self.signature_png.is_file()
                or file_sha256(self.signature_png) != self._signature_digest
            ):
                return self._fail(item, "Signature image changed during review.")
            sign_review_pdf(
                input_pdf=item.input,
                output_pdf=item.output,
                signature_png=self.signature_png,
                pdf=pdf,
                signature=self._signature,
                placements=validated,
                input_profile=current.profile,
                finalize=partial(self._results.prepare_save, item),
            )
        except OutputExistsError:
            return self._fail(item, OUTPUT_EXISTS)
        except OSError:
            # An error cleaning up after publication must not erase a pending
            # record for an output that might already have been committed.
            pending = self._results.result.pending_save
            try:
                published = pending is not None and saved_output_matches(pending.result)
            except OSError as exc:
                raise BatchResultError(
                    "Batch could not verify output publication."
                ) from exc
            if not published:
                return self._fail(item, OUTPUT_UNAVAILABLE)
        except StampingError:
            return self._fail(item, "PDF stamping failed.")
        self._results.finish_save(item.id)
        return True

    def _fail(self, item: BatchItem, reason: str) -> Literal[False]:
        self._results.record(item.id, FailedItem(reason=reason))
        self._current = PreparedItem(error=reason)
        return False


def create_batch_review_app(
    session: BatchReviewSession, *, frontend_directory: Path | None = None
) -> FastAPI:
    app = create_protected_review_app(session, frontend_directory=frontend_directory)

    @app.exception_handler(BatchResultError)
    async def result_error(_request: Request, _error: BatchResultError) -> JSONResponse:
        return JSONResponse(
            status_code=500,
            content={
                "detail": "Batch stopped. Check the batch result before proceeding."
            },
            background=BackgroundTask(session.close),
        )

    @app.get("/api/session")
    def metadata() -> BatchView:
        return session.view()

    @app.get("/api/signature")
    def signature() -> FileResponse:
        return FileResponse(session.signature_png, media_type="image/png")

    @app.get("/api/document")
    def document(item_id: ItemId) -> FileResponse:
        return FileResponse(session.document(item_id), media_type="application/pdf")

    def advance(action: BatchAction, background_tasks: BackgroundTasks) -> BatchView:
        view = session.decide(action)
        if view.summary is not None:
            background_tasks.add_task(session.close)
        return view

    @app.post("/api/save")
    def save(request: BatchSave, background_tasks: BackgroundTasks) -> BatchView:
        return advance(request, background_tasks)

    @app.post("/api/skip")
    def skip(request: BatchAction, background_tasks: BackgroundTasks) -> BatchView:
        return advance(request, background_tasks)

    return app
