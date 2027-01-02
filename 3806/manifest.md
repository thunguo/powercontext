# Evidence Manifest — PowerContext Task 03 (`oceanbase/powercontext#3605`)

- **Commit SHA**: `432982405d96621fd9d53eb08eba135895363526`
- **Branch**: `feat/dashboard-batch-processing-track`
- **Capture setup**: Real local authenticated SQLite-backed PowerContext Server (`ACCESS_MODE=enforced`, `DASHBOARD_ENABLED=true`, real captured Sources and SQLite `SourceCursor` updates, plus CDP `Fetch` interception solely for simulated HTTP 503 / 401 failure scenarios) rendered in headless Google Chrome at `1440×900` (`2×` DPR).

## Screenshots

1. `01-tracking-frozen-batch.png`
   - **Caption**: Active fixed-batch tracking after pinning target `60` at `40/60` and manually refreshing at `50/70`: **Current cursor** (`50`), **Fixed target** (`60`), and **Latest input position** (`70`) are displayed separately while newer inputs arrive beyond the frozen target.
2. `02-batch-completed.png`
   - **Caption**: Original fixed batch completed after manually refreshing at `60/70`: shows **Batch complete** for pinned target `60` while clearly reporting that newer inputs have arrived beyond this batch (`70`) and noting that Source positions do not count memories created.
3. `03-error-or-reset-state.png`
   - **Caption**: After clicking **Reset** (updating the fixed target to `70`) and encountering a simulated HTTP `503` refresh failure: preserves the existing unavailable feedback, marks retained readings (`60` / `70` / `70`) with the **Last known result** badge, disables **Reset**, and triggers no false completion notice.
