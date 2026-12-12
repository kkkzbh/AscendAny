# AscendAny Recommendation Trainer

Standalone offline trainer for the immutable
`ascendany.recommendation.inference-model.v1` production contract.

The trainer lives under `tools/recommendation-trainer/` as an offline-only tool
excluded from production releases and runtime closures. Python, SciPy, the
de-identified training dataset, SSH access, and training provenance stay out of
production builds. A production release receives only the canonical model JSON
plus its independently supplied SHA-256. The knowledge catalog is a separate
reviewed runtime-configuration candidate.

## Data boundary

- `extract-legacy` opens a PostgreSQL `REPEATABLE READ READ ONLY` transaction
  through `ssh km6`. It exports aggregate fingerprints, per-problem metrics,
  and source tags. It does not export names, student numbers, external actor
  IDs, submissions, or source code.
- `prepare-dataset` requires a separately Go-validated Pintia snapshot v2 and
  its exact SHA-256. It assigns transient actor indexes, derives the current Go
  analytics features, hashes the seven-field Go problem-fact object, and drops
  all identity attributes, source code, submission IDs, and problem content.
- `train` performs a bounded deterministic full-batch CPU fit and emits
  canonical JSON, subdocument digests, golden vectors, provenance, and an
  immutable fit report.
- `verify-go` runs the authoritative AscendAny snapshot and model CLIs. A Go
  test overlay calls the repository's own `buildProblemFact` and
  `parseKnowledgeCatalog` functions for exact current 15-problem coverage; the
  overlay does not modify the AscendAny worktree. Only this command creates the
  final `trainer-verification.v1.json` receipt with all Go gates marked passed.

## Reproducible workflow

```sh
uv sync --frozen --all-groups

uv run ascendany-recommendation-trainer extract-legacy \
  --output data/legacy-pintia-2039341868571590656.v1.json \
  --extracted-at 2026-07-13T08:00:00Z \
  --problem-set-id 2039341868571590656 \
  --host km6

uv run ascendany-recommendation-trainer prepare-dataset \
  --snapshot /absolute/current-snapshot.json \
  --snapshot-sha256 64_lowercase_hex \
  --legacy data/legacy-pintia-2039341868571590656.v1.json \
  --taxonomy config/legacy-tag-taxonomy.v1.json \
  --output data/pintia-2039341868571590656.training-dataset.v1.json

uv run ascendany-recommendation-trainer build-catalog \
  --dataset data/pintia-2039341868571590656.training-dataset.v1.json \
  --taxonomy config/legacy-tag-taxonomy.v1.json \
  --output data/pintia-2039341868571590656.knowledge-catalog.v1.json

uv run ascendany-recommendation-trainer train \
  --project-root "$PWD" \
  --dataset data/pintia-2039341868571590656.training-dataset.v1.json \
  --catalog data/pintia-2039341868571590656.knowledge-catalog.v1.json \
  --feature-schema ../../contracts/recommendation/ascendany.recommendation.feature-schema.v1.json \
  --output-dir artifacts/pintia-2039341868571590656-production-v1 \
  --trained-at 2026-07-13T08:00:00Z

uv run ascendany-recommendation-trainer verify-go \
  --project-root "$PWD" \
  --ascendany-repo ../.. \
  --snapshot /absolute/current-snapshot.json \
  --run-dir artifacts/pintia-2039341868571590656-production-v1
```

Run unit tests with `uv run --frozen pytest`.

## Deployment boundary

Copy only
`ascendany.recommendation.inference-model.v1.json` to the release-owned model
path and bind the exact digest printed in `trainer-verification.v1.json`.
Review and publish `ascendany.knowledge-catalog.recommendation.v1.json` through
the normal configuration workflow. Never copy this project, `data/`, Python,
the virtual environment, credentials, or trainer provenance into a production
release.

## Statistical limits

The current run contains one 35-participant, 15-problem set with 211 observed
actor/problem outcomes. Actor analytics summarize the same completed snapshot,
so they are useful for within-set follow-up ranking and contain target leakage
for claims about future unseen exams. Source knowledge tags are legacy
curriculum annotations and equal weights are deterministic heuristics. The
catalog prerequisite graph requires human curriculum review. Retraining on
multiple chronologically separated snapshots is required before treating
cross-validation as evidence of broad generalization.
