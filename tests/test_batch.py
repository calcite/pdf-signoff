"""Batch contract, review isolation, and interruption tests."""

import json
import os
import signal
import stat
import subprocess
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import monotonic, sleep
from typing import Any
from urllib.parse import urlsplit

import httpx2 as httpx
import pymupdf
import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient
from httpx2 import Response

from pdf_signoff import batch_review, cli, server
from pdf_signoff.batch import (
    BatchManifest,
    BatchResult,
    BatchResultError,
    BatchResultFile,
    FailedItem,
    SavedItem,
    file_sha256,
    load_batch_manifest,
    read_batch_result,
    saved_output_matches,
)
from pdf_signoff.batch_review import BatchReviewSession, create_batch_review_app
from pdf_signoff.stamping import StampingError

PLACEMENT = {"page": 1, "x": 0.4, "y": 0.3, "width": 0.25, "height": 0.046875}


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    for item in "abc":
        with pymupdf.open() as document:
            page = document.new_page(width=600, height=800)
            page.insert_text((40, 40), f"Form {item}")
            document.save(tmp_path / f"{item}.pdf")
    pixels = bytes((0, 0, 255, 255)) * (40 * 10)
    signature = pymupdf.Pixmap(pymupdf.csRGB, 40, 10, pixels, True)
    (tmp_path / "signature.png").write_bytes(signature.tobytes("png"))
    profile = {
        "version": 1,
        "match": {
            "page_count": 1,
            "pages": [{"page": 1, "width_pt": 600, "height_pt": 800, "rotation": 0}],
            "required_text": [{"page": 1, "text": "Form a"}],
        },
        "placements": [{**PLACEMENT, "x": 0.15}],
    }
    (tmp_path / "profile.json").write_text(json.dumps(profile), encoding="utf-8")
    (tmp_path / "manifest.json").write_text(
        json.dumps(
            {
                "version": 1,
                "items": [
                    {
                        "id": item,
                        "input": f"{item}.pdf",
                        "output": f"{item}-signed.pdf",
                        "display_name": "same.pdf" if item in "ab" else "third.pdf",
                        # The reusable template matches only A, so B falls back.
                        "profile_path": "profile.json" if item in "ab" else None,
                    }
                    for item in "abc"
                ],
            }
        ),
        encoding="utf-8",
    )
    return tmp_path


def manifest(directory: Path) -> BatchManifest:
    return load_batch_manifest(
        directory / "manifest.json",
        signature=directory / "signature.png",
        result_path=directory / "result.json",
        session_info_path=directory / "ready.json",
    )


def start_session(directory: Path) -> tuple[BatchReviewSession, TestClient]:
    session = BatchReviewSession(
        manifest(directory),
        signature_png=directory / "signature.png",
        result_path=directory / "result.json",
        default_signature_width=0.16,
    )
    return session, TestClient(create_batch_review_app(session))


def auth(session: BatchReviewSession) -> dict[str, str]:
    return {"Authorization": f"Bearer {session.token}"}


def save(client: TestClient, session: BatchReviewSession, item_id: str) -> Response:
    return client.post(
        "/api/save",
        headers=auth(session),
        json={"itemId": item_id, "placements": [PLACEMENT]},
    )


def skip(client: TestClient, session: BatchReviewSession, item_id: str) -> Response:
    return client.post("/api/skip", headers=auth(session), json={"itemId": item_id})


def test_batch_save_skip_save_and_reject_concurrent_stale_actions(
    workspace: Path,
) -> None:
    session, client = start_session(workspace)
    headers = auth(session)
    result_path = workspace / "result.json"
    original = file_sha256(workspace / "a.pdf")
    assert stat.S_IMODE(result_path.stat().st_mode) == 0o600
    assert client.get("/api/session").status_code == 401
    assert (
        client.get("/api/session", headers={**headers, "Host": "invalid"}).status_code
        == 400
    )
    assert (
        client.post(
            "/api/skip",
            headers={**headers, "Origin": "http://invalid"},
            json={"itemId": "a"},
        ).status_code
        == 403
    )
    assert client.get("/api/signature", headers=headers).content.startswith(b"\x89PNG")

    first = client.get("/api/session", headers=headers).json()
    assert first["mode"] == "batch" and first["total"] == 3
    assert first["item"]["documentName"] == "same.pdf"
    assert first["item"]["initialPlacements"][0]["x"] == 0.15
    assert first["item"]["position"] == 1
    assert client.get("/api/document", headers=headers).status_code == 422
    first_pdf = client.get("/api/document?item_id=a", headers=headers)
    assert first_pdf.content == (workspace / "a.pdf").read_bytes()
    assert "content-security-policy" in first_pdf.headers
    assert (
        client.post(
            "/api/save", headers=headers, json={"itemId": "a", "placements": []}
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/save",
            headers=headers,
            json={"itemId": "a", "placements": [PLACEMENT], "output": "x"},
        ).status_code
        == 422
    )

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _index: save(client, session, "a"), range(2)))
    assert sorted(response.status_code for response in responses) == [200, 409]
    assert skip(client, session, "a").status_code == 409
    assert client.get("/api/document?item_id=a", headers=headers).status_code == 409
    assert not (workspace / "b-signed.pdf").exists()
    checkpoint = read_batch_result(result_path)
    assert checkpoint.items["a"].status == "saved"
    assert checkpoint.items["b"].status == "not_reviewed"
    assert checkpoint.items["c"].status == "not_reviewed"

    second = client.get("/api/session", headers=headers).json()["item"]
    assert second["id"] == "b" and second["position"] == 2
    assert second["documentName"] == first["item"]["documentName"]
    assert not second["initialPlacements"]
    assert "manually" in second["notice"]
    partial_pdf = client.get(
        "/api/document?item_id=b", headers={**headers, "Range": "bytes=0-7"}
    )
    assert partial_pdf.status_code == 206
    assert partial_pdf.content == (workspace / "b.pdf").read_bytes()[:8]
    third = skip(client, session, "b").json()["item"]
    assert (
        third["id"] == "c"
        and not third["initialPlacements"]
        and third["notice"] is None
    )

    last = save(client, session, "c")
    assert last.status_code == 200
    assert [item["status"] for item in last.json()["summary"]] == [
        "saved",
        "skipped",
        "saved",
    ]
    session.wait_for_result()
    assert client.get("/api/session", headers=headers).status_code == 401
    result = read_batch_result(result_path)
    assert result.pending_save is None
    assert result.items["b"].status == "skipped"
    for item in "ac":
        saved = result.items[item]
        assert isinstance(saved, SavedItem) and saved_output_matches(saved)
        assert saved.profile.placements[0].model_dump() == PLACEMENT
        assert saved.profile.created_from is not None
        assert saved.profile.created_from.sha256 == file_sha256(
            workspace / f"{item}.pdf"
        )
        with pymupdf.open(saved.output) as signed:
            assert f"Form {item}" in signed[0].get_text()
            assert len(signed[0].get_images()) == 1
    assert file_sha256(workspace / "a.pdf") == original
    assert not (workspace / "b-signed.pdf").exists()
    assert session.token not in result_path.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("problem", "reason"),
    [
        ("garbage", "could not be read"),
        ("missing", "missing"),
        ("existing", "already exists"),
        ("hardlink", "safely distinct"),
        ("missing_output_directory", "directory does not exist"),
    ],
)
def test_unavailable_item_can_be_passed_without_writing(
    workspace: Path, problem: str, reason: str
) -> None:
    input_pdf = workspace / "a.pdf"
    output = workspace / "a-signed.pdf"
    if problem == "garbage":
        input_pdf.write_text("not a PDF", encoding="utf-8")
    elif problem == "missing":
        input_pdf.unlink()
    elif problem == "existing":
        output.write_bytes(b"existing data")
    elif problem == "hardlink":
        output.hardlink_to(input_pdf)
    else:
        change_manifest(
            workspace, lambda data: data["items"][0].update(output="missing/a.pdf")
        )
    previous_contents = output.read_bytes() if output.exists() else None
    session, client = start_session(workspace)
    first = client.get("/api/session", headers=auth(session)).json()["item"]
    assert reason in first["error"] and str(workspace) not in first["error"]
    assert (
        client.get("/api/document?item_id=a", headers=auth(session)).status_code == 404
    )
    assert save(client, session, "a").status_code == 409
    assert skip(client, session, "a").json()["item"]["id"] == "b"
    failed = read_batch_result(workspace / "result.json").items["a"]
    assert isinstance(failed, FailedItem) and failed.reason == first["error"]
    assert (output.read_bytes() if output.exists() else None) == previous_contents


@pytest.mark.parametrize(
    ("problem", "reason"),
    [
        ("changed_input", "Input PDF changed"),
        ("changed_signature", "Signature image changed"),
        ("stamp", "stamping failed"),
        ("existing", "already exists"),
        ("output_unavailable", "could not be accessed"),
    ],
)
def test_save_failure_keeps_current_item_available_to_continue(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, problem: str, reason: str
) -> None:
    session, client = start_session(workspace)
    output = workspace / "a-signed.pdf"
    if problem == "changed_input":
        (workspace / "a.pdf").write_bytes(b"new")
    elif problem == "changed_signature":
        (workspace / "signature.png").write_bytes(b"new")
    elif problem == "stamp":

        def fail_stamp(*_args, **_kwargs):
            raise StampingError("private path")

        monkeypatch.setattr(server, "stamp_l0", fail_stamp)
    elif problem == "existing":
        output.write_bytes(b"racing writer")
    else:
        real_link = os.link

        def denied_link(source, destination):
            if Path(destination) == output:
                raise PermissionError("could not link")
            return real_link(source, destination)

        monkeypatch.setattr(os, "link", denied_link)
    failure = save(client, session, "a")
    assert failure.status_code == 200
    assert failure.json()["item"]["id"] == "a"
    assert reason in failure.json()["item"]["error"]
    result = read_batch_result(workspace / "result.json")
    assert result.items["a"].status == "failed"
    assert result.pending_save is None
    assert skip(client, session, "a").json()["item"]["id"] == "b"
    assert (output.read_bytes() if output.exists() else None) == (
        b"racing writer" if problem == "existing" else None
    )


def test_failed_final_checkpoint_leaves_published_save_recoverable(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session, client = start_session(workspace)

    def fail_finish(_file: BatchResultFile, _id: str) -> None:
        raise BatchResultError("simulated disk failure")

    monkeypatch.setattr(BatchResultFile, "finish_save", fail_finish)
    assert save(client, session, "a").status_code == 500
    with pytest.raises(BatchResultError, match="simulated disk failure"):
        session.wait_for_result()
    assert not session.is_active
    result_path = workspace / "result.json"
    raw = BatchResult.model_validate_json(result_path.read_bytes())
    assert raw.pending_save is not None
    assert read_batch_result(result_path).items["a"].status == "saved"
    (workspace / "a-signed.pdf").write_bytes(b"replaced")
    assert read_batch_result(result_path).items["a"].status == "not_reviewed"
    raw.pending_save.id = "unknown"
    result_path.write_text(raw.model_dump_json(), encoding="utf-8")
    with pytest.raises(ValueError, match="must refer to an unreviewed item"):
        read_batch_result(result_path)


def test_error_checking_publication_leaves_pending_result(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session, client = start_session(workspace)
    real_link = os.link
    output = workspace / "a-signed.pdf"

    def failed_cleanup(source: Path, target: Path) -> None:
        real_link(source, target)
        if target == output:
            raise PermissionError("could not finish linking")

    def denied_read(_saved: SavedItem) -> bool:
        raise PermissionError("could not read")

    monkeypatch.setattr(os, "link", failed_cleanup)
    monkeypatch.setattr(batch_review, "saved_output_matches", denied_read)
    assert save(client, session, "a").status_code == 500
    with pytest.raises(BatchResultError, match="could not verify output publication"):
        session.wait_for_result()
    assert read_batch_result(workspace / "result.json").items["a"].status == "saved"


def test_inaccessible_next_input_does_not_replace_previous_save(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session, client = start_session(workspace)
    real_is_file = Path.is_file

    def deny_input(path: Path) -> bool:
        if path == workspace / "b.pdf":
            raise PermissionError("could not access file")
        return real_is_file(path)

    monkeypatch.setattr(Path, "is_file", deny_input)
    next_item = save(client, session, "a").json()["item"]
    assert next_item["id"] == "b" and next_item["error"]
    assert not next_item["initialPlacements"]
    assert skip(client, session, "b").json()["item"]["id"] == "c"
    result = read_batch_result(workspace / "result.json")
    assert result.items["a"].status == "saved"
    assert result.items["b"].status == "failed"


def test_missing_profile_loads_an_empty_editor(workspace: Path) -> None:
    (workspace / "profile.json").unlink()
    session, client = start_session(workspace)
    item = client.get("/api/session", headers=auth(session)).json()["item"]
    assert item["notice"] and not item["initialPlacements"]
    assert item["pageCount"] == 1 and item["error"] is None


def test_result_file_refuses_existing_destination(workspace: Path) -> None:
    path = workspace / "result.json"
    path.write_text("preserve", encoding="utf-8")
    with pytest.raises(BatchResultError, match="Batch result could not be written"):
        start_session(workspace)
    assert path.read_text(encoding="utf-8") == "preserve"


def change_manifest(directory: Path, update: Callable[[dict[str, Any]], None]) -> None:
    path = directory / "manifest.json"
    data = json.loads(path.read_bytes())
    update(data)
    path.write_text(json.dumps(data), encoding="utf-8")


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"id": "b"}, "Duplicate batch item ID"),
        ({"output": "b-signed.pdf"}, "Conflicting batch destination"),
        ({"output": "b.pdf"}, "Conflicting batch destination"),
        ({"output": "result.json"}, "Conflicting batch destination"),
        ({"output": "ready.json"}, "Conflicting batch destination"),
        ({"id": "a/../bad"}, "String should match pattern"),
    ],
)
def test_invalid_manifest_is_rejected(
    workspace: Path, changes: dict, message: str
) -> None:
    change_manifest(workspace, lambda data: data["items"][0].update(changes))
    with pytest.raises(ValueError, match=message):
        manifest(workspace)


def cli_args(directory: Path) -> list[str]:
    return [
        "--signature",
        str(directory / "signature.png"),
        "--batch",
        str(directory / "manifest.json"),
        "--result-file",
        str(directory / "result.json"),
        "--session-info-file",
        str(directory / "ready.json"),
        "--open-browser",
        "false",
    ]


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (["--auto"], "--batch replaces INPUT_PDF"),
        (["--overwrite"], "does not allow overwrites"),
        (["--allow-signed-input"], "does not allow overwrites"),
        (["--level", "l1"], "supports only L0"),
        (["--default-level", "l1"], "supports only L0"),
    ],
)
def test_incompatible_cli_options(
    workspace: Path, extra: list[str], message: str
) -> None:
    result = CliRunner().invoke(cli.main, [*cli_args(workspace), *extra])
    assert result.exit_code == 2 and message in result.stderr
    assert not (workspace / "result.json").exists()


def test_batch_and_result_file_require_each_other(workspace: Path) -> None:
    args = cli_args(workspace)
    missing_result = CliRunner().invoke(cli.main, args[:4])
    assert (
        missing_result.exit_code == 2
        and "--batch requires --result-file" in missing_result.stderr
    )
    missing_batch = CliRunner().invoke(cli.main, [*args[:2], *args[4:]])
    assert (
        missing_batch.exit_code == 2
        and "--result-file requires --batch" in missing_batch.stderr
    )


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("manifest.json", "Batch manifest must be a regular file"),
        ("signature.png", "Signature PNG must be a regular file"),
    ],
)
def test_batch_cli_rejects_nonregular_shared_inputs(
    workspace: Path, name: str, message: str
) -> None:
    path = workspace / name
    path.unlink()
    os.mkfifo(path)
    result = CliRunner().invoke(cli.main, cli_args(workspace))
    assert result.exit_code == 1 and message in result.stderr and not result.stdout
    assert not (workspace / "ready.json").exists()


def test_batch_browser_launch_error_never_prints_the_token(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    launch_urls: list[str] = []

    def fail_open(url: str) -> bool:
        launch_urls.append(url)
        raise cli.webbrowser.Error(f"Could not launch {url}")

    monkeypatch.setattr(cli.webbrowser, "open", fail_open)
    args = cli_args(workspace)
    result = CliRunner().invoke(cli.main, [*args[:-1], "true"])
    assert result.exit_code == 1 and not result.stdout
    assert len(launch_urls) == 1
    assert "private token" in result.stderr
    assert urlsplit(launch_urls[0]).query not in result.stderr
    assert not (workspace / "ready.json").exists()
    assert (
        read_batch_result(workspace / "result.json").items["a"].status == "not_reviewed"
    )


def test_batch_cli_completes_after_last_disposition(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready = workspace / "ready.json"

    def finish_review(url: str) -> bool:
        assert json.loads(ready.read_bytes())["url"] == url
        origin = f"http://{urlsplit(url).netloc}"
        with httpx.Client(follow_redirects=True, trust_env=False) as client:
            assert client.get(url).status_code == 200
            for item in "ab":
                skipped = client.post(f"{origin}/api/skip", json={"itemId": item})
                assert skipped.is_success
            response = client.post(
                f"{origin}/api/save", json={"itemId": "c", "placements": [PLACEMENT]}
            )
            assert response.status_code == 200 and response.json()["summary"]
        return True

    monkeypatch.setattr(cli.webbrowser, "open", finish_review)
    args = cli_args(workspace)
    result = CliRunner().invoke(
        cli.main, [*args[:-1], "true", "--default-level", "l1", "--level", "l0"]
    )
    assert result.exit_code == 0 and not result.stdout
    assert not ready.exists()
    dispositions = read_batch_result(workspace / "result.json").items
    assert [dispositions[item].status for item in "abc"] == [
        "skipped",
        "skipped",
        "saved",
    ]


INTERRUPT_AT_PUBLICATION = """
import os
import sys
from pathlib import Path
from pdf_signoff.cli import main

boundary, destination, *args = sys.argv[1:]
link = os.link

def checkpoint_link(source, target):
    if Path(target) != Path(destination):
        return link(source, target)
    if boundary == "after":
        link(source, target)
    os._exit(37)

os.link = checkpoint_link
main(args=args)
"""


def wait_for_ready(path: Path, process: subprocess.Popen[bytes]) -> str:
    deadline = monotonic() + 10
    while monotonic() < deadline and process.poll() is None:
        if path.is_file():
            return json.loads(path.read_bytes())["url"]
        sleep(0.01)
    raise AssertionError("Batch CLI did not publish its readiness file.")


@pytest.mark.parametrize("interrupt", ["sigint", "before", "after"])
def test_real_cli_interruption_recovers_only_committed_outputs(
    workspace: Path, interrupt: str
) -> None:
    args = cli_args(workspace)
    command = [sys.executable, "-m", "pdf_signoff.cli", *args]
    if interrupt != "sigint":
        command = [
            sys.executable,
            "-c",
            INTERRUPT_AT_PUBLICATION,
            interrupt,
            str(workspace / "a-signed.pdf"),
            *args,
        ]
    with subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    ) as process:
        try:
            ready = workspace / "ready.json"
            url = wait_for_ready(ready, process)
            assert stat.S_IMODE(ready.stat().st_mode) == 0o600
            with httpx.Client(follow_redirects=True, trust_env=False) as client:
                assert client.get(url).status_code == 200
                origin = urlsplit(url).netloc
                data = {"itemId": "a", "placements": [PLACEMENT]}
                save_url = f"http://{origin}/api/save"
                if interrupt == "sigint":
                    assert client.post(save_url, json=data).json()["item"]["id"] == "b"
                    process.send_signal(signal.SIGINT)
                else:
                    with pytest.raises(httpx.RemoteProtocolError):
                        client.post(save_url, json=data)
            stdout, stderr = process.communicate(timeout=10)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()
    assert process.returncode == (1 if interrupt == "sigint" else 37)
    assert not stdout
    assert urlsplit(url).query.split("=", 1)[1].encode() not in stderr
    assert ready.exists() == (interrupt != "sigint")
    result_path = workspace / "result.json"
    raw = BatchResult.model_validate_json(result_path.read_bytes())
    assert (raw.pending_save is not None) == (interrupt != "sigint")
    result = read_batch_result(result_path)
    assert result.items["b"].status == result.items["c"].status == "not_reviewed"
    if interrupt == "before":
        assert result.items["a"].status == "not_reviewed"
        assert not (workspace / "a-signed.pdf").exists()
    else:
        recorded = result.items["a"]
        assert isinstance(recorded, SavedItem) and saved_output_matches(recorded)
        assert recorded.profile.placements[0].x == PLACEMENT["x"]
