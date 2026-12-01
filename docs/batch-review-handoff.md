# Batch PDF review — devcontainer handoff

**Goal:** Review the selected PDF attachments from one email in one browser tab, without asking Hermes to start the next attachment. Each PDF still requires its own deliberate Save. No “Sign all” or final batch approval button.

## Decision

Add batch review to [`calcite/pdf-signoff`](https://github.com/calcite/pdf-signoff). Keep `pdf-signoff-workflow` as the thin Hermes adapter for staging, template matching, and email delivery. Do not introduce a second review service or proxy.

**Why:** In the inspected 0.2.1 release, `pdf_signoff/cli.py::_run_review_l0` starts a review server for one `ReviewSession` and exits after that session returns its saved profile. `pdf_signoff/server.py::ReviewSession` owns one fixed input, output, and placement profile. A wrapper can queue separate invocations, but keeping one stable private link and tab across them would require a second browser session layer. Batch navigation belongs in the existing UI and server; the signing operation remains per document. Check the devcontainer branch before editing, as the baseline above is the installed release.

## `pdf-signoff`: first implementation

- Add an explicit batch review entry point, e.g. `pdf-signoff --batch manifest.json` (proposed spelling, not an existing flag). Use a versioned manifest with an ordered list of stable item IDs, input paths, display filenames, explicit output paths, and an optional existing placement profile per item. One configured PNG per batch; start with visual signing (L0). Leave the existing single-file command and its stdout profile contract unchanged.
- Keep one authenticated local review server alive for the batch. Show the current filename, progress (e.g. **2 of 5**), editable placements, **Save & Next**, and **Skip**. The last disposition leads to a summary, not another confirmation. Reload should show the server’s current item. Tie Save/Skip to the current item ID so a stale tab or double-click cannot commit the next document.
- Reuse the existing per-PDF validation and signing code. Each successful Save immediately commits a separate output PDF and its final placement profile. An invalid preloaded profile must not be used; if the document itself is valid, allow manual placement with a clear notice. For an item that cannot be signed, show the reason and allow the reviewer to continue. Skip, cancel, expiry, or later failures never undo prior saves or sign untouched files. Originals remain unchanged; no merging, overwriting, or bypassing the existing signed-input check.
- Expose a versioned machine-readable result keyed by item ID, with each item accounted for: saved (output and final profile), skipped, failed (reason), or not reviewed. Persist successful item results as they happen so interruption does not lose evidence of already-completed saves. Keep tokens out of results and logs. Preserve the existing private session-info handoff and loopback-only browser access with the current Host/origin checks.

**Starting points:** `pdf_signoff/cli.py`, `pdf_signoff/server.py`, and `frontend/`; extend `tests/test_cli.py` and `tests/test_server.py`. Factor out only what batch and single-file review actually share.

## Hermes adapter: follow-up once the batch contract works

Extend `pdf-signoff-workflow/scripts/signoff.py` with `submit-batch`. Stage only the attachments the user selected, preserve their display names, handle duplicate basenames without overwriting, and run the existing profile matching per PDF. Use the existing shared review lock for the whole batch. Send one clickable private review link to the requester. Once the batch is finished, index only verified final profiles and return all verified signed PDFs in one reply to the requester, with skipped/failed/unreviewed items called out. Do not auto-send to the original sender. Keep email, OCR/template recognition, and memory out of the upstream package.

## Acceptance checks

- With three synthetic PDFs and a dummy signature, open one link, adjust and save A, skip B, and save C. The same tab advances; exactly A and C have separate readable outputs and final profiles, and B has no output.
- Test one preloaded profile and one empty placement; confirm the saved profile reflects the user’s edits. Test duplicate filenames, an unsupported input, a stale or duplicate Save, and interruption after the first Save. Verify that only intended documents are committed and that prior saves remain discoverable.
- Run the existing single-file review and CLI tests unchanged or with equivalent assertions. In a separate Hermes integration check, verify one clickable link, one consolidated result, correct attachment names, and no mail to the original sender.

**Scope of this handoff:** Proposal only. No source, installed skill, or deployment changes were made.
