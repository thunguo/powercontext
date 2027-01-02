# PR #3660 Visual Evidence Manifest

- **Branch:** `feat/dashboard-similar-memory-compare`
- **Commit SHA:** `83cc68133313fbdea26556405a112953b393d90f`
- **Capture Setup:** Real local authenticated SQLite-backed PowerContext Server (`access.mode="enforced"`, `auth=BearerAuthConfig`, Dashboard session login cookie via `/dashboard/login`) exercised with real headless Google Chrome (CDP, DPR 2).
- **Seeded Records (Scope: `Runtime Environment Standards`):**
  - `art_b8261cdd117d473b8496cf89d3acac6b` (`fact`, Revision 2 current head, `CRLF` line endings, Python `3.11`, `us-east-1`)
  - `art_62bd59497d8542d1ab257040ae02a681` (`decision`, Revision 2 current head, `LF` line endings, Python `3.12`, `full pytest`, `eu-west-1`)
  - `art_ae6cfc1cf2c7404ba652480a5515feb0` (`preference`, Revision 1, identical text under distinct artifact ID)

## Screenshots

1. `01-similar-suggestions.png` (1440×900)
   - Desktop Notes view for the selected `Fact` memory (`Revision 2 · Current revision`) after explicitly clicking **Find similar memories**.
   - Displays bounded full-text search suggestions in the current Scope (`Preference` rev 1 and `Decision` rev 2) with exact lowercase artifact IDs, **Open revision** links, and **Compare** triggers while excluding the starting memory itself.

2. `02-side-by-side-exact-revision-diff.png` (1440×900)
   - Expanded **Side-by-side text comparison** panel comparing exact revisions (`art_b8261cdd117d473b8496cf89d3acac6b` Revision 2 vs `art_62bd59497d8542d1ab257040ae02a681` Revision 2).
   - Confirms preserved lowercase artifact IDs (`text-transform: none` overriding Tabler table headers), compact `3.5rem` diff gutters (`- 1` / `+ 1`), non-color-only inline diff markers (`3.11` vs `3.12`, `full `, `us-east-1` vs `eu-west-1`), and visible `CRLF` / `LF` line-ending diff badges.

3. `03-narrow-layout-compare.png` (900×900)
   - Narrow accordion layout (`< 1200px` xl breakpoint, `#note-reading` hidden and accordion `[data-memory-compare]` active) showing the same exact-revision side-by-side diff rendered cleanly inside the expanded accordion without clipping or layout collapse.
