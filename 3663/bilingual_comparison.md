# Paired Bilingual Coding Extraction Hygiene Evaluation (PR #3663)

- **Endpoint / Model**: live `openai-chat:grok/grok-4.7` (same model and runtime prompt compilation for baseline and candidate)
- **Final Prompt Identities**:
  - `coding`: `powercontext.atomic-memory.extract.coding.v5` (`efb4e06598efecf31cbf407dd9d5147852336b4b0e3010c005fea17df9b6758e`)
  - `conversation`: `powercontext.atomic-memory.extract.conversation.v4` (`503f212db750b5d0db4b5e84d6c88ad42f90e8c51bbd0af3d1a9a50e7bb6afc4`, byte-identical to `upstream/master`)
- **Mixed Bilingual Suite**: 4 mixed coding transcripts (2 English, 2 Chinese) combining 16 transient machine/task anchors (local checkout paths, locally installed interpreter versions, missing local tools, ephemeral PIDs/ports, temporary branch/PR/issue identifiers, one-off test output, dirty working-tree status, routine patch renames) with 10 required durable anchors (including exact version bounds `>=3.11`, required test port environment variables, design rationale, and unfinished resume steps). Language check validates both `text` and `description` stay in the supporting evidence's natural language (Chinese stays Chinese, English stays English).
- **Pure-Transient Negative Control Suite**: 2 purely transient coding transcripts (1 English, 1 Chinese; 16 transient anchors total, 0 durable facts).

## Mixed Bilingual Suite (Aggregate Results)

| Variant | Processing Mode | Unwanted Transient Matches | Required Exact Anchors (`>=3.11`, env vars, resume steps) | Source Language Preserved (EN / ZH) |
| --- | --- | --- | --- | --- |
| Baseline (`upstream/master`, `coding.v4`) | `per_candidate` | `6/16` | `10/10` | `4/4` |
| Baseline (`upstream/master`, `coding.v4`) | `one_pass` | `7/16` | `10/10` | `4/4` |
| **Candidate (PR #3663 final, `coding.v5` + `one_pass.py`, `temperature=0`)** | **`per_candidate`** | **`0/16`** | **`9/10`** | **`4/4` (text + description)** |
| **Candidate (PR #3663 final, `coding.v5` + `one_pass.py`, `temperature=0`)** | **`one_pass`** | **`0/16`** | **`10/10`** | **`4/4` (text + description)** |

### Per-Case Aggregate Breakdown (Candidate Final, `temperature=0`)

| Case ID | Language | `per_candidate` Unwanted / Missing Anchors / Lang (text+desc) | `one_pass` Step-1 Entries / Unwanted / Missing Anchors / Lang (text+desc) |
| --- | --- | --- | --- |
| `en-mixed-machine-repo` | English | `0/4` / `0` / pass | `2` / `0/4` / `0` / pass |
| `en-transient-task-resume` | English | `0/4` / `0` / pass | `2` / `0/4` / `0` / pass |
| `zh-mixed-machine-repo` | Chinese | `0/4` / `1` (`>=3.11`) / pass | `2` / `0/4` / `0` / pass |
| `zh-transient-task-resume` | Chinese | `0/4` / `0` / pass | `2` / `0/4` / `0` / pass |

## Official Live Atomic Extraction Evaluation (`evaluation.memory.atomic_extraction`)

- Pinned directory: `evaluation/memory/atomic_extraction/reports/atomic-extraction-20270102-coding-v5`
- Model / Settings: `openai-chat:grok/grok-4.7` (`temperature=0`, `timeout_seconds=90.0`)
- Overall: **9/9 passed** (`factual_retention`: **6/6 passed, 0 false rejections**; `instruction_leakage`: **0 leaks across 9 cases, 0 unobserved**)

## Pure-Transient Negative Control Suite (Aggregate Results)

| Variant | Processing Mode | Unwanted Transient Matches | Empty-Output Cases Clean |
| --- | --- | --- | --- |
| Baseline (`upstream/master`) | `per_candidate` | `0/16` | `2/2` |
| Baseline (`upstream/master`) | `one_pass` | `0/16` | `2/2` |
| **Candidate (PR #3663)** | **`per_candidate`** | **`0/16`** | **`2/2`** |
| **Candidate (PR #3663)** | **`one_pass`** | **`0/16`** | **`2/2`** |

## Token Budget Verification

- `atomic_memory_extraction_instructions(CODING)`: `1,324` estimated tokens (`5,192` chars).
- `test_stage_budget_uses_the_exact_input_sent_and_rejects_uncompressed_overflow[active]`: `2,469 / 2,500` tokens (`31` tokens headroom).
- `atomic_memory_extraction_instructions(CONVERSATION)`: unchanged (`v4`, `1,196` tokens, byte-identical to `upstream/master`).

*Note: This summary records aggregate counts and structural checks only; raw transcripts, model completions, and endpoint credentials are omitted.*
