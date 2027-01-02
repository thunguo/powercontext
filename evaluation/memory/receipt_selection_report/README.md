# Atomic Memory receipt selection report

This offline tool summarizes repeated Atomic Memory selections and their share of rendered UTF-8 bytes from one or two
observation windows of `POST /v1/context/prepare` receipt JSONL records. It runs locally with the Python standard
library only, requires no live database or model credentials, and does not change recall behavior.

## Run

Run from the repository root against the sanitized local-Server demo fixtures:

```bash
uv run --locked python -m evaluation.memory.receipt_selection_report \
  --window1 evaluation/memory/receipt_selection_report/fixtures/server-demo-window1.jsonl \
  --window2 evaluation/memory/receipt_selection_report/fixtures/server-demo-window2.jsonl \
  --output .powercontext/receipt-selection-report
```

You can also run a single window and print Markdown or JSON directly to stdout:

```bash
uv run --locked python evaluation/memory/receipt_selection_report/run.py \
  --window1 evaluation/memory/receipt_selection_report/fixtures/server-demo-window1.jsonl \
  --format json
```

Run the test suite:

```bash
uv run --locked pytest tests/evaluation/test_receipt_selection_report.py -q
```

## Collect JSONL windows

Each input file is UTF-8 JSONL with one JSON object per line for a single request Scope (`scope_id`). Receipt rows
from standard `POST /v1/context/prepare` (`receipt`), reuse-enabled `POST /v1/context/prepare` (`context.receipt`),
and authorized prepare-diagnostics exports (`receipt_payload`) are accepted:

1. Direct `POST /v1/context/prepare` (`"include_receipt": true`, with or without `"include_reuse": true`) or bare
   receipt output projected with `jq`:

```bash
SCOPE_ID="project:demo"
curl --fail-with-body -sS http://127.0.0.1:8000/v1/context/prepare \
  -H 'Content-Type: application/json' --data-binary @prepare.json \
  | jq -c --arg scope_id "$SCOPE_ID" '
      (.context.receipt // .receipt // (if has("receipt_id") then . else null end)) as $r
      | {
          scope_id: $scope_id,
          receipt: (
            if $r == null then null
            else {
              receipt_id: $r.receipt_id,
              selected: [
                ($r.selected // [])[]
                | if .kind == "atomic-memory" then
                    {kind, artifact_address, rendered_bytes, truncated}
                  else
                    {kind: "non-atomic"}
                  end
              ]
            }
            end
          )
        }' >> window1.jsonl
```

2. Projection of an authorized prepare-diagnostics JSONL export (`scope_id` with `receipt_payload`, `context.receipt`,
   or `receipt`):

```bash
jq -c '
  (.receipt_payload // .context.receipt // .receipt) as $r
  | {
      scope_id,
      receipt_payload: (
        if $r == null then null
        else {
          receipt_id: $r.receipt_id,
          selected: [
            ($r.selected // [])[]
            | if .kind == "atomic-memory" then
                {kind, artifact_address, rendered_bytes, truncated}
              else
                {kind: "non-atomic"}
              end
          ]
        }
        end
      )
    }' diagnostics.jsonl > window1.jsonl
```

Direct rows carrying `receipt`, `context.receipt`, or `receipt_payload` are also accepted as-is; the `jq` projections
above strip queries, prepared content, digests, and ignored non-atomic fields before saving to disk while keeping a
minimal `{"kind": "non-atomic"}` marker so `ignored_non_atomic_selections` remains accurate.

## Rules and output

### Parameters

| Parameter | Meaning |
| --- | --- |
| `--window1 PATH` | Required. JSONL file for observation Window 1. |
| `--window2 PATH` | Optional. JSONL file for observation Window 2. Must share the same request `scope_id` as Window 1. |
| `--output DIR` | Optional. Directory where `report.json` and `report.md` are written (LF line endings). |
| `--format markdown\|json` | Stdout format when `--output` is omitted (default: `markdown`). |
| `--top-n INT` | Number of ranked rows in each top-N table (default: `10`). |
| exit status | `0` on success; `1` on input or validation error (with a privacy-safe message on stderr). |

### Accounting semantics

- **Included entries**: Only `selected[]` items with `kind == "atomic-memory"` are counted. Other families
  (`topic-memory`, `experience`, `profile`, `code`, or plugin families) are ignored and reported in
  `ignored_non_atomic_selections`.
- **Empty vs. missing receipts**: A valid receipt with `selected: []` counts as a measured request. A row with
  `receipt: null`, `receipt_payload: null`, or no receipt object is reported in `missing_receipt_rows` and excluded
  from `measured_requests`.
- **Grouping**: Selections are grouped by `(artifact_address.scope_id, artifact_address.artifact.artifact_id)` and
  broken down by exact `artifact_address.artifact.revision`. Entries with the same `artifact_id` from different source
  Scopes are never merged.
- **Deduplication**: Repeating the same `receipt_id` with identical normalized data inside a window is deduplicated
  without inflating totals. Two distinct `receipt_id` values for the same question count separately. Repeating the same
  `receipt_id` with conflicting scope or selections is rejected with the 1-based line number.
- **Byte share**: `total_rendered_bytes` sums `rendered_bytes` over included Atomic Memory selections once (without
  double-counting revision subtotals or using the full prepared context size). When `total_rendered_bytes` is `0`,
  `byte_share_pct` is `null` in JSON (`unavailable` in Markdown).
- **Two-window comparison**: Uses the same deterministic anonymized aliases (`S1`, `S2`, ..., `M1`, `M2`, ...) across
  both windows, reports `delta_bytes` and `delta_byte_share_pp`, and lists `window1_only`, `window2_only`, and `shared`
  entries. Mismatched request Scopes between windows (or multiple request Scopes within one window) are rejected.

### `report.json` schema

`schema_version` is `powercontext.receipt-selection-report.v1`. Top-level keys are `schema_version`, `request_scope`,
`source_scope_count`, `distinct_memory_count`, `top_n`, `window1`, `window2` (`null` for single-window runs),
`comparison` (`null` for single-window runs), and `non_claims`.

## Privacy and non-claims

- Queries, memory bodies, prepared content, credentials, raw Scope/Artifact/Receipt IDs, and digests are excluded from
  reports and error messages. All Scope and Artifact identities are replaced with deterministic aliases (`S1`, `M1`,
  ...).
- This report measures observed Atomic Memory selections and rendered UTF-8 bytes in the input receipts only. It cannot
  establish memory relevance, downstream delivery to an agent, answer quality, or actual token savings.
