"""Versioned manifest and recoverable results for L0 batch review."""

import os
from hashlib import file_digest
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from pdf_signoff.profile import PlacementProfile, ProfileModel

ItemId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._-]{1,128}$")]
Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]


class BatchItem(ProfileModel):
    id: ItemId
    display_name: Annotated[str, StringConstraints(min_length=1)]
    input: Path
    output: Path
    profile_path: Path | None = None


class BatchManifest(ProfileModel):
    version: Literal[1]
    items: Annotated[list[BatchItem], Field(min_length=1)]


class UnreviewedItem(ProfileModel):
    status: Literal["not_reviewed"] = "not_reviewed"


class SkippedItem(ProfileModel):
    status: Literal["skipped"] = "skipped"


class FailedItem(ProfileModel):
    status: Literal["failed"] = "failed"
    reason: str


class SavedItem(ProfileModel):
    status: Literal["saved"] = "saved"
    output: Path
    output_sha256: Digest
    profile: PlacementProfile


ItemResult = Annotated[
    UnreviewedItem | SkippedItem | FailedItem | SavedItem,
    Field(discriminator="status"),
]


class PendingSave(ProfileModel):
    id: ItemId
    result: SavedItem


class BatchResult(ProfileModel):
    version: Literal[1]
    items: dict[ItemId, ItemResult]
    pending_save: PendingSave | None = None


class BatchResultError(RuntimeError):
    """A result checkpoint could not be published."""


def load_batch_manifest(
    path: Path,
    *,
    signature: Path,
    result_path: Path,
    session_info_path: Path | None,
) -> BatchManifest:
    """Anchor item paths to the manifest and reject collisions before review."""
    manifest = BatchManifest.model_validate_json(path.read_bytes())
    directory = path.absolute().parent
    occupied_paths = {path.resolve(), signature.resolve()}
    item_ids: set[str] = set()
    for item in manifest.items:
        if item.id in item_ids:
            raise ValueError(f"Duplicate batch item ID: {item.id}")
        item_ids.add(item.id)
        item.input = directory / item.input
        item.output = directory / item.output
        occupied_paths.add(item.input.resolve())
        if item.profile_path is not None:
            item.profile_path = directory / item.profile_path
            occupied_paths.add(item.profile_path.resolve())

    destinations = [result_path, *(item.output for item in manifest.items)]
    if session_info_path is not None:
        destinations.append(session_info_path)
    for destination in destinations:
        resolved = destination.resolve()
        if resolved in occupied_paths:
            raise ValueError(f"Conflicting batch destination: {destination}")
        occupied_paths.add(resolved)
    return manifest


def file_sha256(path: Path) -> str:
    with path.open("rb") as source:
        return file_digest(source, "sha256").hexdigest()


def saved_output_matches(saved: SavedItem) -> bool:
    """Verify that the expected output is a regular file with the recorded bytes."""
    output = saved.output
    return (
        not output.is_symlink()
        and output.is_file()
        and file_sha256(output) == saved.output_sha256
    )


def read_batch_result(path: Path) -> BatchResult:
    """Read results after exit and recover a Save interrupted during publication."""
    result = BatchResult.model_validate_json(path.read_bytes())
    pending = result.pending_save
    if pending is None:
        return result
    if not isinstance(result.items.get(pending.id), UnreviewedItem):
        raise ValueError("Pending batch Save must refer to an unreviewed item.")

    if saved_output_matches(pending.result):
        result.items[pending.id] = pending.result
    result.pending_save = None
    return result


class BatchResultFile:
    """Write private, atomic checkpoints for a single owning batch process."""

    def __init__(self, path: Path, manifest: BatchManifest) -> None:
        self.path = path
        self.result = BatchResult(
            version=1, items={item.id: UnreviewedItem() for item in manifest.items}
        )
        self._write(self.result, create=True)

    def prepare_save(
        self, item: BatchItem, profile: PlacementProfile, pdf: Path
    ) -> None:
        saved = SavedItem(
            output=item.output, output_sha256=file_sha256(pdf), profile=profile
        )
        self._write(
            BatchResult(
                version=1,
                items=self.result.items,
                pending_save=PendingSave(id=item.id, result=saved),
            )
        )

    def finish_save(self, item_id: str) -> None:
        pending = self.result.pending_save
        assert pending is not None and pending.id == item_id
        self.record(item_id, pending.result)

    def record(self, item_id: str, outcome: ItemResult) -> None:
        items = {**self.result.items, item_id: outcome}
        self._write(BatchResult(version=1, items=items))

    def _write(self, result: BatchResult, *, create: bool = False) -> None:
        temporary: Path | None = None
        try:
            try:
                with NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    dir=self.path.parent,
                    prefix=f".{self.path.name}.",
                    suffix=".tmp",
                    delete=False,
                ) as staging:
                    temporary = Path(staging.name)
                    staging.write(result.model_dump_json(exclude_none=True) + "\n")
                    staging.flush()
                    os.fsync(staging.fileno())
                if create:
                    os.link(temporary, self.path)
                else:
                    os.replace(temporary, self.path)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
        except OSError as exc:
            raise BatchResultError(f"Batch result could not be written: {exc}") from exc
        self.result = result
