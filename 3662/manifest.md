# PR #3662 UI Verification Evidence (`feat/kb-retrieval-mode-compare`)

- **Commit SHA**: `116a489dc` (`feat(knowledge-base): compare full-text, vector, and hybrid retrieval side by side`)
- **Environment**: Real local PowerContext Server (`powercontext==1.6.5.dev86+g116a489dc` from `/Users/macbook/powercontext-feat-kb-retrieval-compare`) with SQLite storage, unmodified `plugins/knowledge-base` (including checked-in `ui/app.js`, `ui/app.css`, `ui/index.html`), real local FastEmbed (`BAAI/bge-small-zh-v1.5`) indexing and retrieval, rendered inside `/dashboard/plugins/knowledge-base` in headless Google Chrome at `1440×900`.
- **Synthetic test corpus**: Four public technical Markdown documents uploaded into a local library (`数据库运维手册`): `runbooks/restart-checklist.md` (updated to `v2`, preserving `v1` in revision history), `architecture/disaster-recovery.md` (`v1`), `runbooks/backup-retention.md` (`v1`), and `runbooks/connection-pool.md` (`v1`). Query: `数据库重启前需要核对哪些备份与健康状态？`.

## Captured Screenshots

1. **[01-mode-comparison.png](./01-mode-comparison.png)** (`1440×900` PNG)
   - Shows all three retrieval columns (**全文检索**, **向量检索**, **混合检索**) side by side (`Top 5` each) for the same query and selected library.
   - Demonstrates real cross-mode rank differences (e.g., `restart-checklist.md` `v2` chunk `#3` ranks `全文 #2 · 向量 #4 · 混合 #2`, while `disaster-recovery.md` `v1` ranks `全文 #5 · 向量 #2 · 混合 #4`), shared-hit badges (`三路命中`), revision labels (`v2` / `v1`), heading paths, and `定位分块` actions.

2. **[02-vector-error-partial-retry.png](./02-vector-error-partial-retry.png)** (`1440×900` PNG)
   - Simulated HTTP `503 Service Unavailable` injected solely on the `mode: "vector"` `/dashboard/plugins/knowledge-base/api/retrieve` request while `fts` and `hybrid` continue against the real local server.
   - Shows the top partial-failure warning banner, isolated `503：向量检索服务暂时不可用，请稍后重试` alert and **重试向量检索** button inside the **向量检索** column, and full continued usability of the **全文检索** and **混合检索** columns (displaying `共同命中（全文 + 混合）` while correctly withholding exclusive-hit badges until all three modes succeed).

3. **[03-reader-exact-revision.png](./03-reader-exact-revision.png)** (`1440×900` PNG)
   - Captured after clearing the 503 fault, clicking **重试向量检索** to verify full recovery of the vector column, and clicking **定位分块** on the `#2` full-text hit (`restart-checklist.md`, `v2`, `服务健康与副本检查`).
   - Confirms the Reader opens directly to the exact revision (`v2 · 当前版本` in the version selector) and exact non-first chunk (`03 · 服务健康与副本检查`, `#3`, `出处：原文第 7–9 行 · 75 字符`) in both the left chunk directory and the right Markdown preview pane.
