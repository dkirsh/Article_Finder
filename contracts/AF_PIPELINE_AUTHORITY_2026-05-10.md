# AF Pipeline Authority

Date: 2026-05-10
Status: authoritative baseline with draft amendments for review

## Purpose

This contract states the canonical AF pipeline as it presently exists.

## Canonical Stages

1. ingestion / acquisition
   - `ingest/`
   - attempts a corpus check through `core/database.py` and records a pending check on source failure
2. metadata enrichment and PDF attachment
   - `ingest/`
3. triage and topical relevance
   - `triage/`
4. corpus expansion and search
   - `search/`
5. AF → AE handoff
   - `eater_interface/`
6. AE output parsing and storage
   - `eater_interface/`
   - `knowledge/`
7. UI and operator control
   - `ui/`
   - `cli/`
8. quarantine and health governance
   - `scripts/build_quarantine_manifest.py`
   - `scripts/verify_af_quarantine.py`
   - `scripts/run_weekly_system_health.py`

## Discovery through handoff · draft amendment 2026-12-30

Use this section for cross-stage decisions. The other authorities retain their
own operational scope. This draft covers application behavior on test stores.
It grants no permission to admit papers or operate a live service.

### Local identity and review

1. Replaying a local discovery retains its ID. Compare normalized DOI and
   available file digest first. If neither identifies a row, a complete title,
   first author and year may identify one. A shared title alone can flag
   related editions. Competing strong identifiers require review.
2. Discovery fills blanks and preserves populated values. An explicit edit
   targets an existing ID. Identity conflicts retain the disputed offer.
   Reviewers compare the stored evidence for both editions. A changed source,
   file or review invalidates the displayed comparison.
3. If the external corpus cannot be checked, record
   `duplicate_check_pending`. Old match data remain historical. A pending
   check or unresolved duplicate can stop publication and dispatch even
   when an earlier triage decision was favorable.

### Scoring and discovery

A scoring transaction updates computed node scores and the decision together.
A new run removes superseded computed scores and preserves manual values.
Triage uses the computed similarities. The bundle includes up to twenty
persisted scores, including a manual value that supersedes a computed one.

Check each pending DOI spelling separately. Before filling a queue row,
compare scientific symbols in the original titles. Preserve differences
in letters, scripts and operators even if the lookup key drops them.
Ignore ordinary typography and recognized formatting tags. This extra
check currently protects queue offers. Direct catalog writes still rely
on the older lookup key. Conflicting titles, different
first-author surnames or a year gap greater than one require review. An
untitled entry can take a compatible complete citation together. A changed
abstract alone does not establish a DOI conflict. A missing replacement
abstract leaves the earlier text in place. Migration 11 records observations
in `queue_offer_evidence`, including their source and time when known.
When a DOI is missing, competing descriptions under the same title key
retain the original and the disputed offer. A failed save stays pending.
The queue write and its acknowledgment are separate transactions.

### Sending and receiving

Only an eligible current row with acceptable duplicate evidence and verified
file bytes can leave Finder. Check again before publication and invocation.
The receiver rechecks the selected source and corpus before registration.
Its planner reads the selected database separately from the file bundle.
Bundle creation alone proves neither registration nor successful extraction.

Keep the seven required fields of `ae.paper.v1`. The format also permits
`apa_citation`, `classification` and `triage.facet_scores` independently.
At most twenty numeric facet values are allowed, each at most one. These
preliminary fields confer no approval of the citation, type or topic.

### Checking the contract

Run from a trusted, isolated Finder checkout with both projects' test
dependencies installed and the shared package available on the Python path.
Set `EATER_ROOT` to a local code-only receiver checkout. Use disposable
test stores and offline settings.

```sh
python -B scripts/validate_pipeline.py --finder . --eater "$EATER_ROOT" \
  --conditions contracts/AF_PIPELINE_SUCCESS_CONDITIONS_2026-12-30.json
python -B -m pytest -q tests/test_validate_pipeline.py
```

The [numbered conditions](AF_PIPELINE_SUCCESS_CONDITIONS_2026-12-30.json)
name the responsible Python definition or schema rule and the regression
test. A met result requires the binding to exist and every collected case
to pass, including setup and teardown. A missing, skipped or failing case
returns a nonzero exit status. Each real-data check is a separate instruction
for an authorized reviewer with copies. A passing test cannot certify those
observations. A result of `not built` keeps an open requirement visible.
These include guarantees about low scores, unknown types, provenance across
all routes and registration against the numbered receiver schema.

### Failure checks on separate scratch copies

| Condition | One change per copy | Observation |
|---|---|---|
| 2 | Use the raw DOI for lookup | Lookup test failed |
| 3 | Accept a stale review snapshot | Review test failed |
| 11 | Acknowledge the queue before saving | Failed-save test failed |
| 12 | Ignore conflicting offers | Title and source evidence tests failed |
| 16 | Raise the receiving score limit to 21 | Schema rejection test failed |

Each run returned a nonzero exit status. The validator tests also cover a
missing function, missing test, skipped parameter, failed assertion and
teardown failure independently.

## Present Structural Weaknesses

- `cli/main.py` is too large and acts as a dispatcher monolith
- `core/database.py` is also too large and contains schema, state logic, and
  general operations in one place
- health checking existed but was shallower than the live system required
- quarantine handling existed operationally before it was constitutionally
  governed

These weaknesses do not negate the pipeline, but they do justify future
refactoring.
