# PR #3653 Verification & Evidence Summary

- **Branch**: `feat/desktop-memory-read-retry`
- **Final Commit SHA**: `be5df5ec9c66c3576b6fd165f47faafba07d6b23`
- **Parent Commit SHA**: `0b747993e7338d6cdec802a9624a9f740aa6af9e`
- **Host**: macOS arm64 (`Darwin`, `rustc 1.100.0`, `Node v26.11.1`, `PowerContext Server` + SQLite)

## 1. Refactor Summary (Engineering Quality)

- Extracted `desktop/ui/src/app/memory-read-coordinator.ts` (`useMemoryReadCoordinator`, `isRetryableMemoryReadError`, `nativeMemoryItem`) to unify Memory keyword search reads and exact-revision detail reads behind a single request-slot lifecycle (`token`, `phase`, `timer`, `restoreFocus`).
- Eliminated independent `searchVersion` / `detailVersion` counters, `searchInFlightRef` / `detailInFlightRef` flags, and duplicated initial-vs-retry handlers across `MemoryWorkspaceContent.tsx` (net reduction of ~230 lines in `MemoryWorkspaceContent.tsx`).
- Extracted `ReadRetryAction` in `MemoryWorkspaceContent.tsx` to share accessible retry button state (`disabled`, `aria-busy`, reduced-motion spinner, polite live-region `role="status"`).
- Coordinated search refreshes and detail retries cleanly:
  - A scheduled or active search refresh blocks starting a conflicting detail retry until the refresh completes.
  - An already-running detail retry completes cleanly before a pending search refresh proceeds.
  - Consecutive transient failures (including temporary `authentication_unavailable`) keep keyboard-accessible Retry enabled and restore focus cleanly.

## 2. Automated Test & Build Results (against final committed tree `be5df5ec9c66c3576b6fd165f47faafba07d6b23`)

| Check | Scope | Result |
| --- | --- | --- |
| `./node_modules/.bin/oxlint ui scripts` | Desktop UI + scripts | Passed (0 warnings, 0 errors, 94 files) |
| `./node_modules/.bin/prettier --check ui/src/app ui/src/shared ui/tests scripts vite.config.ts` | Desktop formatting | Passed |
| `./node_modules/.bin/tsc --noEmit` | TypeScript strict typecheck | Passed (0 errors) |
| `./node_modules/.bin/vite build` | Production UI bundle (`desktop/dist`) | Passed |
| `node --test scripts/prepare-openapi-generator.test.mjs` | Desktop generator script tests | Passed (8/8) |
| `./node_modules/.bin/vitest run` | Full Desktop UI test suite (simulated IPC) | Passed (24 files / 356 tests; `memory-read-retry.test.tsx`: 22/22, `memory.test.tsx`: 43/43) |
| `cargo +stable build --locked --features custom-protocol --manifest-path src-tauri/Cargo.toml` | Native macOS arm64 Tauri debug binary embedding `desktop/dist` | Passed |
| `cargo +stable test --locked --manifest-path src-tauri/Cargo.toml --test memory` | Native Rust desktop memory IPC/transport suite | Passed (13/13) |

> Note: `node scripts/generate.mjs --check` was skipped because Java is not installed on this host; `openapi/powercontext.yaml` and generated files were not modified.

## 3. Real PowerContext Server + SQLite + Fault-Injection Proxy Verification

### Environment & Verification Boundary
- **Real Backend**: Local `uv run powercontext server run --host 127.0.0.1 --port 18765 --no-env-file` backed by a fresh SQLite DB (`POWERCONTEXT_SERVER_ACCESS_MODE=disabled`).
- **Seeded Real Data**:
  - Scope: `PR #3653 Retry Verification` (`scp_6h6wksm5zab30q65wtbst3bznk`)
  - Primary Atomic Memory (`art_82de8ffddb5a43d5a75000b5ff28d6da`) created at rev 1, replaced to rev 2 (`If-Match: "revision:1"`), replaced to **rev 3** (`If-Match: "revision:2"`): `"Release checklist rev 3 — exact selected revision body (verify checksum before tagging)"`
  - Companion Atomic Memory (`art_6e5e145e6edc4501987b7343c8bad87c`): `"Release checklist companion — publish macOS build notes after sign-off"`
- **Real Loopback Fault-Injection Proxy** (`http://127.0.0.1:18766` -> `http://127.0.0.1:18765`):
  - Injected HTTP `503` on the 1st `POST /v1/memory/search`, then forwarded the 2nd (Retry) to the real SQLite Server.
  - Injected HTTP `503` on the 1st `GET /v1/scopes/{scope_id}/artifacts/atomic-memory/{artifact_id}/revisions/3`, and immediately published **revision 4** (`If-Match: "revision:3"`) directly to the real SQLite Server **before** the user clicked Retry.
  - Forwarded the 2nd `GET .../revisions/3` (Retry) to the real SQLite Server.
- **Native macOS Tauri vs Browser Execution Boundary**:
  - The native macOS arm64 Tauri debug binary (`desktop/src-tauri/target/debug/powercontext-desktop`) was compiled with `--features custom-protocol` embedding `desktop/dist`, launched cleanly on macOS arm64 (verified via CoreGraphics window list, 1280px window), and passed all 13 Rust `tests/memory.rs` tests.
  - Because macOS Accessibility (`AXIsProcessTrusted() == false`) blocks synthetic click/keystroke injection into the native WKWebView, the 4 interactive screenshots below were driven via headless Google Chrome (1280×800 @2x Retina, CDP) rendering the **exact compiled `desktop/dist` production bundle** from commit `be5df5ec9c66c3576b6fd165f47faafba07d6b23` with a loopback Tauri IPC bridge forwarding every read over real HTTP through the fault-injection proxy (`127.0.0.1:18766`) to the real PowerContext Server + SQLite (`127.0.0.1:18765`).

### Proxy Request Log Digest (`proxy-requests.jsonl`)

| Seq | Method | Path | Fault Injected | Status | Note |
| --- | --- | --- | --- | --- | --- |
| 6 | `POST` | `/v1/atomic-memory/list` | — | `200` | Initial inventory load from SQLite |
| 7 | `POST` | `/v1/memory/search` | HTTP `503` (1st search) | `503` | Triggered search Retry UI |
| 8 | `POST` | `/v1/memory/search` | — | `200` | Retry succeeded; returned 2 real SQLite hits (incl. rev 3) |
| 9 | `GET` | `/v1/scopes/scp_6h6wksm5zab30q65wtbst3bznk/artifacts/atomic-memory/art_82de8ffddb5a43d5a75000b5ff28d6da/revisions/3` | HTTP `503` (1st rev 3 read) | `503` | Published **revision 4** on real SQLite server before retry |
| 10 | `GET` | `/v1/scopes/scp_6h6wksm5zab30q65wtbst3bznk/artifacts/atomic-memory/art_82de8ffddb5a43d5a75000b5ff28d6da/revisions/3` | — | `200` | Retry fetched & rendered exact **revision 3** |

### Verified Assertions (`e2e-verification-result.json`)
- `search_calls == 2` (1st: injected `503`, 2nd: `200 OK` from real SQLite Server)
- `detail_rev3_calls == 2` (1st: injected `503` + rev 4 published, 2nd: `200 OK` exact rev 3)
- `state_calls == 0` (`GET .../state` was never called on detail retry)
- `GET .../revisions/4` count `== 0`
- `live_server_head_revision == 4` confirmed directly against `127.0.0.1:18765` after retry
- Detail panel rendered exact rev 3 body + expanded `Revision details` showing `Revision: 3` and excluded rev 4 text

### Captured Screenshots
- `01-search-failure-retry.png` — Failed search (`"Release checklist"`) preserving query input with Retry button
- `02-search-retry-recovered.png` — Recovered search showing 2 real SQLite results and cleared error
- `03-detail-failure-retry.png` — Failed exact-revision detail read preserving search results & selection with Retry button (after rev 4 was published on server)
- `04-detail-retry-exact-revision.png` — Recovered exact revision 3 body with expanded Revision details (`Revision: 3`) even while server head is revision 4
