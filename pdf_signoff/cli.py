"""Click entry point and Onacol configuration bootstrap."""

import logging
import os
import webbrowser
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, TextIO, cast
from urllib.parse import urlsplit

import click
from fastapi import FastAPI
from onacol import ConfigManager, OnacolException  # type: ignore[import-untyped]
from pydantic import ValidationError

from pdf_signoff.batch import load_batch_manifest
from pdf_signoff.batch_review import BatchReviewSession, create_batch_review_app
from pdf_signoff.config import (
    DEFAULT_CONFIG_FILE,
    CliConfigArgumentError,
    load_config,
)
from pdf_signoff.crypto import L1Signer, L1SigningError, load_l1_signer
from pdf_signoff.inspection import (
    InputInspectionError,
    PdfInspection,
    ProfileMismatchError,
    inspect_pdf,
    inspect_signature_png,
    validate_profile_match,
)
from pdf_signoff.output import OutputError, resolve_output_path
from pdf_signoff.profile import (
    PlacementProfile,
    build_final_profile,
    load_profile,
    serialize_profile,
)
from pdf_signoff.server import (
    PACKAGED_FRONTEND,
    ReviewServer,
    create_review_app,
    prepare_review_session,
)
from pdf_signoff.session_info import publish_session_info
from pdf_signoff.stamping import StampingError, stamp_l0

LOGGER = logging.getLogger(__name__)

HELP_EPILOG = """
\b
MODES
  Review is the default. It opens a protected one-shot review session and
  completes only when Save is selected. Closing the browser does not cancel;
  press Ctrl+C to stop without creating an output or emitting a profile.

\b
  --auto never opens the UI and requires --coords with at least one placement.
  --coords alone still uses review mode, where placements are editable.

\b
  --batch MANIFEST --result-file PATH reviews multiple PDFs in a single tab.
  Batch is L0 only, requires a deliberate Save per PDF, and writes versioned
  checkpoints to PATH instead of emitting a profile on stdout.

\b
OUTPUTS AND PROCESS CONTRACT
  The input is never modified. Without --output, the configured suffix is
  inserted before the final extension (report.v2.pdf -> report.v2_signed.pdf).
  Input and output must differ. Existing outputs require explicit --overwrite.

\b
  A PDF is published transactionally only after every requested stage passes.
  After successful signing, stdout contains exactly one compact version-1
  placement-profile JSON object plus a newline. At the default INFO log level,
  stderr reports the PDF path. Higher levels may suppress that message, so
  automation should track --output instead of parsing stderr.

\b
  Failure returns nonzero, leaves stdout empty, and commits no partial output.
  In batch mode, earlier committed PDFs remain after cancellation or failure.

\b
PLACEMENT PROFILES
  Pages are 1-based. x, y, width, and height are fractions from 0 to 1 of the
  displayed CropBox after rotation; the origin is top-left. Page count,
  dimensions, rotations, and optional required text must match before reuse.
  created_from.sha256 is informational. Retain the emitted final profile because
  review may edit placements and the tool refreshes metadata.

\b
SIGNING LEVELS
  l0 places the PNG only; it provides no tamper evidence. l1 adds an invisible
  signature over the L0 revision and requires a configured PKCS#12 .p12/.pfx.
  Its password comes from the configured environment variable or a secure prompt.
  L1 provides revision integrity, not trust, identity, timestamping, or a
  legal/qualified signature claim.

\b
  PDFs containing a cryptographic signature are refused by default. Use
  --allow-signed-input only after accepting that processing may invalidate prior
  signatures; the override does not validate them.

\b
CONFIGURATION
  Precedence, lowest to highest: bundled defaults; --config FILE, otherwise
  $XDG_CONFIG_HOME/pdf-signoff/config.yaml then
  ~/.config/pdf-signoff/config.yaml; PDF_SIGNOFF__SECTION__KEY environment
  variables; nested options below.

\b
  --general--log-level LEVEL     INFO; DEBUG|INFO|WARNING|ERROR|CRITICAL
  --output-suffix TEXT           _signed; non-empty
  --default-level LEVEL          l0; l0|l1
  --default-signature-width N    0.16; > 0 and <= 1
  --open-browser BOOLEAN         true
  --host IP                     127.0.0.1; use 0.0.0.0 for container publishing
  --port INTEGER                 0 (ephemeral); 0 through 65535
  --public-url ORIGIN             empty; browser-facing HTTP(S) origin
  --session-info-file PATH        empty; private readiness JSON for the caller
  --l1--pkcs12-path PATH         empty by default
  --l1--password-env NAME        PDF_SIGN_PKCS12_PASSWORD
  --l1--reason TEXT              Internal document approval

\b
  Nested options require a value, including booleans as true or false. Generate
  complete schema-free YAML with --get-config-template FILE; use - for stdout.

\b
  With Docker, publish to host loopback and set --public-url to the published
  origin. --session-info-file atomically creates {"version":1,"url":"..."} after
  startup, refuses existing files, and removes it on exit. Its parent must exist.
  The file contains the secret review link; single-file stdout remains the
  final profile.

\b
EXAMPLES
  Review and capture the final profile:
    pdf-signoff report.pdf --signature signature.png > placement.json

\b
  Reuse it unattended with an explicit destination:
    pdf-signoff report.pdf --signature signature.png --coords placement.json \\
      --auto --level l0 --output report-approved.pdf > final-profile.json

\b
The caller is responsible for authorization, choosing the inputs and level, and
accepting the resulting PDF. Encrypted, malformed, repaired, and zero-page PDFs,
and non-PNG signature assets, are rejected.
"""


@dataclass(frozen=True)
class Invocation:
    """Validated command inputs handed to the later signing workflow."""

    input_pdf: Path
    signature: Path
    coords: Path | None
    output: Path
    mode: Literal["review", "auto"]
    level: Literal["l0", "l1"]
    overwrite: bool
    allow_signed_input: bool
    config: Mapping[str, Any]


class ReviewError(Exception):
    """The interactive review lifecycle could not complete."""


@contextmanager
def _configured_logging(log_level: str) -> Iterator[None]:
    """Temporarily route package logging to the invocation's stderr."""
    package_logger = logging.getLogger("pdf_signoff")
    previous_handlers = package_logger.handlers[:]
    previous_level = package_logger.level
    previous_propagate = package_logger.propagate
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(message)s"))
    package_logger.handlers.clear()
    package_logger.addHandler(handler)
    package_logger.setLevel(log_level)
    package_logger.propagate = False
    try:
        yield
    finally:
        package_logger.removeHandler(handler)
        package_logger.handlers.extend(previous_handlers)
        package_logger.setLevel(previous_level)
        package_logger.propagate = previous_propagate


def _write_config_template(
    ctx: click.Context,
    _param: click.Parameter,
    output_file: TextIO | None,
) -> None:
    if output_file is None or ctx.resilient_parsing:
        return
    ConfigManager(DEFAULT_CONFIG_FILE).generate_config_example(output_file)
    ctx.exit()


@click.command(
    context_settings={
        "ignore_unknown_options": True,
        "allow_extra_args": True,
    },
    epilog=HELP_EPILOG,
)
@click.argument(
    "input_pdf",
    required=False,
)
@click.option(
    "--batch",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Review a version-1 JSON manifest of PDFs in one tab.",
)
@click.option(
    "--result-file",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Private JSON checkpoint destination (required with --batch).",
)
@click.option(
    "--signature",
    required=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="PNG to place; one signature image per invocation.",
)
@click.option(
    "--coords",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Version-1 profile to edit in review or apply in auto mode.",
)
@click.option(
    "--output",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Explicit output PDF; otherwise use the configured suffix.",
)
@click.option(
    "--review",
    is_flag=True,
    help="Use interactive review mode (the default).",
)
@click.option(
    "--auto",
    "automatic",
    is_flag=True,
    help="Sign without opening the UI; requires --coords.",
)
@click.option(
    "--level",
    type=click.Choice(("l0", "l1"), case_sensitive=True),
    default=None,
    help="Signing level; defaults to the configured default_level.",
)
@click.option(
    "--overwrite",
    is_flag=True,
    help="Explicitly allow atomic replacement of an existing output.",
)
@click.option(
    "--allow-signed-input",
    is_flag=True,
    help="Accept possible invalidation of prior PDF signatures.",
)
@click.option(
    "--config",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="Explicit user YAML; otherwise XDG and home paths are searched.",
)
@click.option(
    "--get-config-template",
    type=click.File("w"),
    callback=_write_config_template,
    expose_value=False,
    is_eager=True,
    help="Write schema-free YAML and exit; use - for stdout.",
)
@click.version_option(package_name="pdf-signoff")
@click.pass_context
def main(
    ctx: click.Context,
    input_pdf: str | None,
    batch: Path | None,
    result_file: Path | None,
    signature: Path,
    coords: Path | None,
    output: Path | None,
    review: bool,
    automatic: bool,
    level: Literal["l0", "l1"] | None,
    overwrite: bool,
    allow_signed_input: bool,
    config: Path | None,
) -> Invocation | None:
    """Validate a PDF signing invocation and run visual or integrity signing."""
    config_args = ctx.args
    if batch is not None:
        # With no positional PDF, Click puts the first forwarded Onacol option
        # in the optional positional slot.
        if input_pdf is not None and input_pdf.startswith("--"):
            config_args = [input_pdf, *config_args]
            input_pdf = None
        if automatic or any(value is not None for value in (input_pdf, coords, output)):
            raise click.UsageError(
                "--batch replaces INPUT_PDF, --auto, --coords and --output."
            )
        if overwrite or allow_signed_input:
            raise click.UsageError(
                "--batch does not allow overwrites or signed inputs."
            )
        if result_file is None:
            raise click.UsageError("--batch requires --result-file.")
    elif result_file is not None:
        raise click.UsageError("--result-file requires --batch.")
    elif input_pdf is None:
        raise click.UsageError("Missing argument 'INPUT_PDF'.")

    try:
        config_manager = load_config(config, config_args)
    except CliConfigArgumentError as exc:
        raise click.UsageError(str(exc)) from exc
    except (OnacolException, OSError) as exc:
        raise click.ClickException(f"Configuration validation failed: {exc}") from exc

    with _configured_logging(config_manager.config["general"]["log_level"]):
        if batch is not None:
            assert result_file is not None
            if (level or config_manager.config["default_level"]) != "l0":
                raise click.UsageError(
                    "--batch supports only L0 review; use --level l0."
                )
            try:
                _run_batch_review(batch, signature, result_file, config_manager.config)
            except (
                InputInspectionError,
                ReviewError,
                OSError,
                RuntimeError,
                ValueError,
            ) as exc:
                raise click.ClickException(str(exc)) from exc
            return None

        assert input_pdf is not None
        input_param = next(
            param for param in ctx.command.params if param.name == "input_pdf"
        )
        input_path = cast(
            Path,
            click.Path(exists=True, dir_okay=False, path_type=Path).convert(
                input_pdf, input_param, ctx
            ),
        )
        if review and automatic:
            raise click.UsageError("--review and --auto are mutually exclusive.")
        if automatic and coords is None:
            raise click.UsageError("--auto requires --coords.")
        if automatic and config_manager.config["session_info_file"]:
            raise click.UsageError("--session-info-file requires review mode.")

        try:
            resolved_output = resolve_output_path(
                input_path,
                explicit_output=output,
                output_suffix=config_manager.config["output_suffix"],
                overwrite=overwrite,
            )
        except OutputError as exc:
            raise click.ClickException(str(exc)) from exc

        invocation = Invocation(
            input_pdf=input_path,
            signature=signature,
            coords=coords,
            output=resolved_output,
            mode="auto" if automatic else "review",
            level=level or config_manager.config["default_level"],
            overwrite=overwrite,
            allow_signed_input=allow_signed_input,
            config=config_manager.config,
        )
        LOGGER.debug(
            "Signing request configured for %s mode at level %s.",
            invocation.mode,
            invocation.level.upper(),
        )
        try:
            pdf = inspect_pdf(invocation.input_pdf)
            _enforce_signed_input_policy(invocation, pdf)
            l1_signer = (
                load_l1_signer(invocation.config["l1"])
                if invocation.level == "l1"
                else None
            )
            final_profile = (
                _run_automatic_l0(invocation, pdf=pdf, l1_signer=l1_signer)
                if invocation.mode == "auto"
                else _run_review_l0(invocation, pdf=pdf, l1_signer=l1_signer)
            )
        except (
            InputInspectionError,
            L1SigningError,
            ProfileMismatchError,
            ReviewError,
            StampingError,
            OutputError,
            OSError,
            RuntimeError,
            UnicodeError,
            ValueError,
            ValidationError,
        ) as exc:
            raise click.ClickException(str(exc)) from exc
        click.echo(serialize_profile(final_profile))
        LOGGER.info("Saved signed PDF: %s", invocation.output)
        return invocation


def _enforce_signed_input_policy(
    invocation: Invocation,
    pdf: PdfInspection,
) -> None:
    """Refuse signed inputs unless the caller explicitly accepts invalidation risk."""
    if not pdf.has_cryptographic_signatures:
        return
    if not invocation.allow_signed_input:
        raise InputInspectionError(
            "Input PDF contains an existing cryptographic signature. Stamping or "
            "rewriting the PDF may invalidate prior signatures. Refusing to continue; "
            "use --allow-signed-input only if you accept this risk."
        )
    LOGGER.warning(
        "WARNING: Input PDF contains an existing cryptographic signature. Continuing "
        "because --allow-signed-input was provided. Stamping or rewriting may "
        "invalidate prior signatures; no claim is made about the validity of any "
        "previous signature."
    )


def _run_review_l0(
    invocation: Invocation,
    *,
    pdf: PdfInspection | None = None,
    l1_signer: L1Signer | None = None,
) -> PlacementProfile:
    """Run one protected browser session and wait for its completed response."""
    info_path = _session_info_path(invocation.config)
    if info_path is not None and info_path.resolve() == invocation.output.resolve():
        raise ReviewError("Session-info file and output PDF must be different paths.")
    input_profile = (
        load_profile(invocation.coords, auto=False)
        if invocation.coords is not None
        else None
    )
    session = prepare_review_session(
        input_pdf=invocation.input_pdf,
        signature_png=invocation.signature,
        output_pdf=invocation.output,
        input_profile=input_profile,
        default_signature_width=invocation.config["default_signature_width"],
        overwrite=invocation.overwrite,
        l1_signer=l1_signer,
        pdf=pdf,
    )
    app = create_review_app(session, frontend_directory=PACKAGED_FRONTEND)

    try:
        with _serve_review(app, invocation.config, info_path):
            final_profile = session.wait_for_result()
    except KeyboardInterrupt:
        LOGGER.info("Review interrupted; no profile was emitted.")
        raise

    if final_profile is None:
        raise ReviewError("Review session ended without saving.")
    return final_profile


def _session_info_path(config: Mapping[str, Any]) -> Path | None:
    info_file = config["session_info_file"]
    if not info_file:
        return None
    return Path(os.path.expandvars(os.path.expanduser(info_file)))


def _run_batch_review(
    manifest_path: Path, signature: Path, result_path: Path, config: Mapping[str, Any]
) -> None:
    info_path = _session_info_path(config)
    if not manifest_path.is_file():
        raise ReviewError("Batch manifest must be a regular file.")
    manifest = load_batch_manifest(
        manifest_path,
        signature=signature,
        result_path=result_path,
        session_info_path=info_path,
    )
    session = BatchReviewSession(
        manifest,
        signature_png=signature,
        result_path=result_path,
        default_signature_width=config["default_signature_width"],
    )
    app = create_batch_review_app(session, frontend_directory=PACKAGED_FRONTEND)
    try:
        with _serve_review(app, config, info_path):
            session.wait_for_result()
    except KeyboardInterrupt:
        LOGGER.info("Batch review interrupted; check the result file for dispositions.")
        raise


@contextmanager
def _serve_review(
    app: FastAPI, config: Mapping[str, Any], info_path: Path | None
) -> Iterator[None]:
    server = ReviewServer(
        app,
        host=config["host"],
        port=config["port"],
        public_url=config["public_url"],
        log_level=config["general"]["log_level"],
    )
    with server:
        url = server.url
        with publish_session_info(info_path, url):
            if config["open_browser"]:
                try:
                    opened = webbrowser.open(url)
                except webbrowser.Error as exc:
                    detail = str(exc)
                    token = urlsplit(url).query.removeprefix("token=")
                    if token:
                        detail = detail.replace(token, "[private token]")
                    raise ReviewError(
                        f"Could not open the review browser: {detail}"
                    ) from exc
                if opened:
                    LOGGER.info(
                        "Review session opened in the browser; waiting for Save."
                    )
                else:
                    LOGGER.info(
                        "The browser could not be opened; "
                        "review session is still waiting."
                    )
            else:
                LOGGER.info("Review session started; browser opening is disabled.")
            yield


def _run_automatic_l0(
    invocation: Invocation,
    *,
    pdf: PdfInspection | None = None,
    l1_signer: L1Signer | None = None,
) -> PlacementProfile:
    """Run conservative startup and the shared transactional L0 pipeline."""
    if invocation.coords is None:  # Guard the reusable seam as well as the CLI.
        raise StampingError("Automatic signing requires a placement profile.")

    pdf = inspect_pdf(invocation.input_pdf) if pdf is None else pdf
    signature = inspect_signature_png(invocation.signature)
    profile = load_profile(invocation.coords, auto=True)
    validate_profile_match(profile, pdf)
    stamp_l0(
        invocation.input_pdf,
        invocation.signature,
        invocation.output,
        profile.placements,
        pages=pdf.pages,
        signature=signature,
        overwrite=invocation.overwrite,
        finalize=l1_signer.sign if l1_signer is not None else None,
    )
    return build_final_profile(
        source_sha256=pdf.sha256,
        pages=pdf.pages,
        placements=profile.placements,
        input_profile=profile,
    )


if __name__ == "__main__":
    main()  # pragma: no cover
