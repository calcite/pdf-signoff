# 0002: Batch review in one session with recoverable item checkpoints

Date: 2026-12-01

Status: Proposed

## Context

An email workflow may need human review of several independently signed PDFs.
Starting a new one-shot review process per attachment requires a new browser
link or another service to coordinate navigation. The caller also needs to
identify completed saves when review is cancelled or the process is interrupted.

## Decision

- One `pdf-signoff` session owns the forward-only queue for a versioned manifest.
  Each document disposition is explicit; Save signs one PDF, while Skip signs
  nothing. The cursor and stable item ID constrain both actions and PDF serving.
- Reuse the host-local link handoff and protection from
  [ADR 0001](0001-host-local-container-review-sessions.md). Preserve the
  single-file command, including its one-shot behavior and stdout profile.
- Persist a separate private, versioned result for the whole queue. Each Save
  writes its final placement profile and the digest of the staged PDF as a
  pending checkpoint. Publish the PDF atomically without replacement, then
  finalize the checkpoint. An offline reader can verify and reconcile an
  interruption between those two publications.
- The upstream command handles PDF review and per-item results. The calling
  workflow stages inputs, matches templates, presents the private link and
  distributes verified outputs.

## Consequences

The reviewer uses one link and one tab for the queue. An interruption leaves
earlier saves available even when no final summary was shown. Clients read
results after process exit and verify files before use; they cannot infer a
committed Save from the mere presence of a destination PDF. Recovery determines
outcomes; it does not resume a queue. The publication contract covers process
interruption; it does not promise recovery after loss of the underlying storage
or a system power failure.

Running a series of existing single-file processes was rejected because their
individual credentials and lifetimes would require a separate layer to keep
the link stable. Writing results only at queue completion or only after each
PDF was published would lose evidence in an interruption window.
