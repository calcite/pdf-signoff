---
id: TASK-019
title: Integrate batch PDF review into the Hermes email adapter
status: To Do
assignee: []
created_date: '2026-12-01 16:10'
labels: []
dependencies:
  - TASK-018
documentation:
  - docs/batch-review-handoff.md
type: feature
ordinal: 32000
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
Once the upstream batch contract is available, extend pdf-signoff-workflow to stage selected attachments, obtain one private review link, and return a consolidated reply to the requester. The adapter lives outside this checkout.
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [ ] #1 Only selected attachments are staged, duplicate names are preserved safely, matching runs per PDF, and one shared lock and one private link cover the batch.
- [ ] #2 One reply to the requester contains all verified outputs with original display names and reports skipped, failed, and not-reviewed items; no mail is sent to the original sender.
- [ ] #3 Only verified final profiles are indexed, including recovered committed saves following interruption.
<!-- AC:END -->
