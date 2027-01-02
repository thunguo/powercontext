# PR #3659 Visual Verification Evidence

- **Branch**: `feat/dashboard-bootstrap-memory-select`
- **Commit SHA**: `ca8e7a9c35f23d7d6b3e93ce87f5bca04bc10333`
- **Environment**: Real local authenticated SQLite-backed PowerContext Server (`access.mode="enforced"`, Bearer auth + Dashboard cookie session login) driven by real headless Google Chrome (`1440×900`, 2× DPR) over CDP.

## Screenshots

1. `01-confirm-add-startup.png`
   - Confirmation panel expanded before adding an active Atomic Memory (`Release policy: run make check and make test before tagging any release candidate.`) to session startup in Scope `"Release Operations"`.
   - Shows `Not selected` status, existing ordinary tag `release-policy`, Scope/revision/host-opt-in explanations, and non-submitting `Cancel` alongside `Confirm add`. (Live test also verified clicking `Cancel` closed the panel without writing any tags.)

2. `02-selected-ordinary-tag-preserved.png`
   - Persisted state after clicking `Confirm add` (HTMX POST → 303 redirect → server readback verification, with transient `bootstrap_status` stripped from the browser URL).
   - Shows `Selected for startup` badge, green confirmation alert, both `bootstrap-context` and ordinary tag `release-policy` preserved on `Revision 1 · Current revision`, and `Remove from session startup` control.

3. `03-conflict-412-search-preserved.png`
   - Stale concurrent tag edit (`tab-b-review` written via API after the page loaded) while searching `"Release"` across 2 pages (`PAGE_SIZE=6`, 8 matches).
   - Shows HTTP 412 conflict warning with single-line `Reload →` link, concurrent `tab-b-review` tag preserved alongside `release-ops`, submit form withheld until reload, search input preserving `"Release"`, and live-verified `Next page` / `Reload` pagination links preserving `q=Release&mode=auto`.

4. `04-uncertain-write-reload-guard.png`
   - Network connection reset (`Fetch.failRequest` / `ConnectionReset`) while submitting a startup selection update.
   - Shows client-side uncertain-outcome warning with single-line `Reload →` link (`q=Release` preserved), confirmation controls hidden, and submit buttons locked disabled across both mounted narrow (`#memory-accordion`) and wide (`#note-reading`) layouts until reload. (Live test also verified clicking `Reload →` cleared the lock and restored fresh tags.)
