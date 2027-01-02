# PR #3655 Visual & Runtime Evidence (`feat/dashboard-skill-package-preview`)

- **PR**: #3655 (`feat/dashboard-skill-package-preview`)
- **Final Commit SHA**: `859e19709202d1d618df33630479b2bd8db44de1`
- **Runtime**: Real authenticated SQLite-backed PowerContext Server (`AccessControlConfig(mode="enforced")`, `BearerAuthConfig`, Dashboard HttpOnly session cookie sign-in)
- **Browser**: Real headless Google Chrome via CDP (`1440×900`, `2× DPR`)

## Screenshots

1. **`01-revision-2-preview.png`**
   - Skill detail view on Revision 2 (`release-verification`) showing metadata-only package preview (`4` files, archive size `945 B`, total unpacked size `633 B`), directory grouping (`Package root` `SKILL.md`, `docs/指南.md`, `references/checklist.md`, and executable `scripts/verify-release.sh`), and the `Download ZIP` control.
2. **`02-revision-1-verified-download.png`**
   - After switching to Revision 1 via Revision History `Preview files` and clicking `Download ZIP`: shows Revision 1's 3-file manifest (`SKILL.md`, nested Unicode `docs/指南.md`, `references/checklist.md` with Revision 2's `scripts/verify-release.sh` absent) and verified Web Crypto SHA-256 download feedback (`Verified and started download: release-verification-r1.zip`). Verified on disk that `release-verification-r1.zip` contains exact entries `["SKILL.md", "docs/指南.md", "references/checklist.md"]`.
3. **`03-access-denied-cleared.png`**
   - After navigating Revision 2 → Revision 1, expiring the Dashboard session cookie (HTTP 401), and triggering real browser Back (`history.back()` → HTMX `htmx:historyCacheMiss` → HTTP 401 `htmx:historyCacheMissLoadError`): previous manifest summary, file list, card `Download ZIP` button, and revision-history `Download ZIP` links are all cleared/hidden while Skill instructions remain readable and the unauthorized warning (`Sign in required to inspect or download this Skill package.`) with `Reload` control is displayed.
