---
id: TASK-018
title: Review a batch of PDFs in one protected browser session
status: In Review
assignee:
  - '@opencode'
created_date: '2026-12-01 16:10'
updated_date: '2026-12-01 16:43'
labels: []
dependencies: []
references:
  - docs/adr/0001-host-local-container-review-sessions.md
  - docs/adr/0002-batch-review-and-result-checkpoints.md
documentation:
  - docs/batch-review-handoff.md
type: feature
ordinal: 31000
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
Hermes needs one local review link for the selected PDF attachments from an email. Add a forward-only L0 batch workflow to pdf-signoff, keeping each document’s Save deliberate and independent. Preserve the single-file command and private session-info handoff. Hermes adapter changes are a separate follow-up.
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [x] #1 A real browser can edit and save A, skip B, and place and save C in one tab, ending with a summary and exactly the intended independent outputs and profiles.
- [x] #2 Duplicate display names work; invalid profiles fall back to manual placement; unsupported or signed inputs can be passed with a failure reason; no input or existing output is overwritten.
- [x] #3 Reload reflects the current item; stale and repeated requests cannot commit or advance a different item; existing token, Host and origin restrictions apply.
- [x] #4 A private versioned result accounts for every item and preserves verified saves across cancellation or abrupt interruption, including at the output-publication boundary.
- [x] #5 Document the CLI and adapter contract and verify existing single-file behavior plus the batch flow.
<!-- AC:END -->

## Implementation Plan

<!-- SECTION:PLAN:BEGIN -->
1. Add the L0 manifest and recoverable per-item result contract with explicit path collision checks.
2. Reuse the protected review server and per-PDF signing for a locked forward-only batch session with item-aware preview, Save and Skip.
3. Extend the Vue review editor and verify with Python and real browser tests, including abrupt interruption.
4. Document the integration contract and link the separate Hermes adapter follow-up TASK-019.
<!-- SECTION:PLAN:END -->

## Implementation Notes

<!-- SECTION:NOTES:BEGIN -->
Checkout main is at v0.2.1. Single-file finishing is triggered after the Save response, and the same frontend PDF component can be keyed by item and given an item-specific PDF URL. Use the existing no-replace PDF publication boundary to checkpoint final profile and staged digest before publication. Hermes adapter is outside this checkout.

Implemented the manifest, protected batch API, Vue navigation and pending-save recovery. Chromium Save A / Skip B / Save C and reload passed. Real subprocess tests pass for SIGINT and forced exit immediately before and after the output link. Hermes integration remains TASK-019. Run full Python coverage/release checks before review.

Verified with 302 Python tests at 100% statement coverage, including a real cryptographically signed input, concurrent stale Saves, graceful SIGINT, forced process exit before and after the output link, and final-checkpoint failure. Frontend: 24 Vitest tests, Vite build and three Chromium scenarios including the real batch CLI, duplicate display names, invalid profile fallback and reload. Ruff lint/format, mypy, lockfile, diff and source/wheel build checks passed; the wheel contains the batch modules and packaged review assets.

Release preparation: project and package metadata and the uv lockfile now report 0.3.0, with a dated changelog entry. uv lock --check, the CLI version check, and local wheel/source builds passed. Release commit, push and tag are left to the human.
<!-- SECTION:NOTES:END -->

## Comments

<!-- COMMENTS:BEGIN -->
author: Human
created: 2026-12-01 16:10
---
**Human:** Agreed to the proposed forward-only L0 batch workflow, private per-item result checkpoints, unchanged single-file behavior, and existing session lifetime; requested implementation.
---

author: Human
created: 2026-12-01 16:43
---
**Human:** Requested the local 0.3.0 version bump and changelog update for batch review. The human will push the release; publication runs in CI.
---
<!-- COMMENTS:END -->

## Final Summary

<!-- SECTION:FINAL_SUMMARY:BEGIN -->
Added L0 batch review to pdf-signoff with one protected local link, explicit Save/Skip per item, a terminal summary and an atomic versioned result file. Stable IDs tie previews and decisions to the current item; existing single-file behavior and readiness handoff are preserved. Pre-publication profile and output-digest checkpoints recover committed saves after interruption. README and ADR 0002 document the contract and reference the host-local model in ADR 0001. Verified by Python, frontend, real-browser and packaging checks recorded above. Review is forward-only and does not resume a stopped queue; recovery covers process interruption. Hermes email integration remains TASK-019 in the separate adapter repository.
<!-- SECTION:FINAL_SUMMARY:END -->
