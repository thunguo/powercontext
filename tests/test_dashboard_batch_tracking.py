# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Verify Atomic Memory fixed-batch tracking state machine, templates, and SQLite rendering."""

import asyncio
import json
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest

from powercontext.builtin.persistence.cursors import SourceCursorRepository
from powercontext.builtin.runtime import CaptureSource
from powercontext.builtin.runtime.family_processing import FAMILY_BINDINGS
from powercontext.builtin.sources.journal import SourceCursor
from powercontext.server.app import create_app
from powercontext.server.dashboard.routes import router
from tests.builtin.test_processing_status import _runtime
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard

DASHBOARD_DIR = Path(__file__).resolve().parents[1] / "src" / "powercontext" / "server" / "dashboard"
BATCH_TRACKER_JS = DASHBOARD_DIR / "static" / "batch-tracker.js"
ARTIFACT_PROCESSING_JS = DASHBOARD_DIR / "static" / "artifact-processing.js"


def _run_node(script: str) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required to execute dashboard JavaScript checks")
    completed = subprocess.run(
        [node, "-e", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"


def test_dashboard_js_files_have_valid_syntax():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required to check dashboard JavaScript syntax")
    for path in (BATCH_TRACKER_JS, ARTIFACT_PROCESSING_JS):
        completed = subprocess.run([node, "--check", str(path)], capture_output=True, text=True, check=False)
        assert completed.returncode == 0, f"{path}: {completed.stderr}"


def test_batch_tracker_state_machine_demo_sequence_and_edge_cases():
    script = f"""
const assert = require('node:assert/strict');
const trackerApi = require({json.dumps(str(BATCH_TRACKER_JS))});

const {{ createBatchTracker, parseProgressSnapshot, isSameAtomicMemorySwap }} = trackerApi;

// 1. Core demo sequence: 40/60 -> start -> 50/70 -> 60/70 -> reset to 70 -> 70/70.
const tracker = createBatchTracker('scope-a', 'atomic-memory');
assert.equal(tracker.getView().canStart, false);
assert.equal(tracker.start(), false);

let view = tracker.applySnapshot({{ scope: 'scope-a', family: 'atomic-memory', availability: 'available', cursor: '40', head: '60' }});
assert.equal(view.canStart, true);
assert.equal(view.active, false);

assert.equal(tracker.start(), true);
view = tracker.getView();
assert.deepEqual([view.cursor, view.target, view.head], [40, 60, 60]);
assert.equal(view.phase, 'in_progress');
assert.equal(view.completed, false);
assert.equal(view.hasNewerInputs, false);
assert.equal(view.canReset, true);
assert.equal(view.canCancel, true);

// Refresh at 50/70: target stays fixed at 60 while newer inputs arrive.
view = tracker.applySnapshot({{ scope: 'scope-a', family: 'atomic-memory', availability: 'available', cursor: 50, head: 70 }});
assert.deepEqual([view.cursor, view.target, view.head], [50, 60, 70]);
assert.equal(view.phase, 'in_progress_with_newer');
assert.equal(view.completed, false);
assert.equal(view.hasNewerInputs, true);

// Refresh at 60/70: original batch complete while newer inputs remain beyond target.
view = tracker.applySnapshot({{ scope: 'scope-a', family: 'atomic-memory', availability: 'available', cursor: 60, head: 70 }});
assert.deepEqual([view.cursor, view.target, view.head], [60, 60, 70]);
assert.equal(view.phase, 'complete_with_newer');
assert.equal(view.completed, true);
assert.equal(view.hasNewerInputs, true);

// Cursor passing target (65/70) also remains complete with newer inputs.
view = tracker.applySnapshot({{ scope: 'scope-a', family: 'atomic-memory', availability: 'available', cursor: 65, head: 70 }});
assert.deepEqual([view.cursor, view.target, view.head], [65, 60, 70]);
assert.equal(view.phase, 'complete_with_newer');
assert.equal(view.completed, true);

// Reset uses the most recent valid head (70).
assert.equal(tracker.reset(), true);
view = tracker.getView();
assert.deepEqual([view.cursor, view.target, view.head], [65, 70, 70]);
assert.equal(view.phase, 'in_progress');
assert.equal(view.completed, false);
assert.equal(view.hasNewerInputs, false);

// Failed refresh keeps target and marks retained values as last known, preventing reset and new completion.
view = tracker.applyRefreshFailure();
assert.deepEqual([view.cursor, view.target, view.head], [65, 70, 70]);
assert.equal(view.fresh, false);
assert.equal(view.retained, true);
assert.equal(view.staleReason, 'failed');
assert.equal(view.completed, false);
assert.equal(view.canReset, false);
assert.equal(tracker.reset(), false);

// Inconsistent snapshot (cursor 80 > head 70) must NOT trigger completion or overwrite last known values.
view = tracker.applySnapshot({{ scope: 'scope-a', family: 'atomic-memory', availability: 'available', cursor: 80, head: 70 }});
assert.deepEqual([view.cursor, view.target, view.head], [65, 70, 70]);
assert.equal(view.completed, false);
assert.equal(view.retained, true);
assert.equal(view.staleReason, 'inconsistent');

// Missing or unavailable progress also preserves last known values without completion.
view = tracker.applySnapshot({{ scope: 'scope-a', family: 'atomic-memory', availability: 'unavailable', cursor: 70, head: 70 }});
assert.deepEqual([view.cursor, view.target, view.head], [65, 70, 70]);
assert.equal(view.completed, false);
assert.equal(view.staleReason, 'unavailable');

view = tracker.applySnapshot({{ scope: 'scope-a', family: 'atomic-memory', availability: 'available' }});
assert.deepEqual([view.cursor, view.target, view.head], [65, 70, 70]);
assert.equal(view.completed, false);
assert.equal(view.staleReason, 'missing');

// Recovery with a fresh valid reading restores live status and completion.
view = tracker.applySnapshot({{ scope: 'scope-a', family: 'atomic-memory', availability: 'available', cursor: 70, head: 75 }});
assert.deepEqual([view.cursor, view.target, view.head], [70, 70, 75]);
assert.equal(view.fresh, true);
assert.equal(view.retained, false);
assert.equal(view.phase, 'complete_with_newer');
assert.equal(view.canReset, true);

// 2. Stale reading cannot start tracking before start OR after cancel (including zero readings).
const zeroTracker = createBatchTracker('scope-z', 'atomic-memory');
zeroTracker.applySnapshot({{ scope: 'scope-z', family: 'atomic-memory', availability: 'available', cursor: 0, head: 0 }});
assert.equal(zeroTracker.getView().canStart, true);
zeroTracker.applyRefreshFailure();
assert.equal(zeroTracker.getView().canStart, false);
assert.equal(zeroTracker.start(), false);

// Good refresh restores starting; starting when already caught up shows completion immediately.
zeroTracker.applySnapshot({{ scope: 'scope-z', family: 'atomic-memory', availability: 'available', cursor: 0, head: 0 }});
assert.equal(zeroTracker.start(), true);
assert.equal(zeroTracker.getView().phase, 'complete');
assert.equal(zeroTracker.getView().completed, true);

// Failed refresh followed by cancel must STILL prevent starting from the stale snapshot.
zeroTracker.applyRefreshFailure();
zeroTracker.cancel();
assert.equal(zeroTracker.getView().active, false);
assert.equal(zeroTracker.getView().canStart, false);
assert.equal(zeroTracker.start(), false);

// Late valid snapshot after cancel must NOT restart canceled tracking.
zeroTracker.applySnapshot({{ scope: 'scope-z', family: 'atomic-memory', availability: 'available', cursor: 2, head: 5 }});
assert.equal(zeroTracker.getView().active, false);
assert.equal(zeroTracker.getView().target, null);
assert.equal(zeroTracker.getView().canStart, true);

// 3. Foreign Scope / family snapshot is ignored.
const scoped = createBatchTracker('scope-1', 'atomic-memory');
scoped.applySnapshot({{ scope: 'scope-1', family: 'atomic-memory', availability: 'available', cursor: 1, head: 2 }});
scoped.start();
scoped.applySnapshot({{ scope: 'scope-2', family: 'atomic-memory', availability: 'available', cursor: 99, head: 99 }});
scoped.applySnapshot({{ scope: 'scope-1', family: 'topic-memory', availability: 'available', cursor: 99, head: 99 }});
assert.deepEqual([scoped.getView().cursor, scoped.getView().target, scoped.getView().head], [1, 2, 2]);
assert.equal(scoped.getView().completed, false);

// 4. Access loss clears both target and prior progress.
scoped.applyAccessLoss();
assert.deepEqual([scoped.getView().active, scoped.getView().cursor, scoped.getView().target, scoped.getView().head, scoped.getView().retained], [false, null, null, null, false]);
assert.equal(scoped.getView().canStart, false);

// 5. Same-page swap handoff carries ONLY target and obtains fresh progress separately.
const handoff = createBatchTracker('scope-1', 'atomic-memory', 2);
assert.equal(handoff.getView().active, true);
assert.equal(handoff.getView().phase, 'pending_reading');
assert.deepEqual([handoff.getView().cursor, handoff.getView().target, handoff.getView().head], [null, 2, null]);
assert.equal(handoff.getView().completed, false);
assert.equal(handoff.getView().canReset, false);
handoff.applySnapshot({{ scope: 'scope-1', family: 'atomic-memory', availability: 'available', cursor: 1, head: 3 }});
assert.deepEqual([handoff.getView().cursor, handoff.getView().target, handoff.getView().head], [1, 2, 3]);
assert.equal(handoff.getView().phase, 'in_progress_with_newer');

// 6. Strict integer parsing and swap classification.
assert.equal(parseProgressSnapshot({{ availability: 'available', cursor: '-1', head: '2' }}).valid, false);
assert.equal(parseProgressSnapshot({{ availability: 'available', cursor: '1.5', head: '2' }}).valid, false);
assert.equal(parseProgressSnapshot({{ availability: 'available', cursor: '01', head: '2' }}).valid, false);
assert.equal(parseProgressSnapshot({{ availability: 'available', cursor: '0', head: '0' }}).valid, true);

assert.equal(isSameAtomicMemorySwap('http://127.0.0.1:8000/dashboard/notes?scope=s1', '/dashboard/notes?scope=s1&artifact=a2', 's1', 'atomic-memory'), true);
assert.equal(isSameAtomicMemorySwap('http://127.0.0.1:8000/dashboard/notes?scope=s1', '/dashboard/notes?scope=s1&q=hello', 's1', 'atomic-memory'), true);
assert.equal(isSameAtomicMemorySwap('http://127.0.0.1:8000/dashboard/notes?scope=s1', '/dashboard/notes?scope=s2', 's1', 'atomic-memory'), false);
assert.equal(isSameAtomicMemorySwap('http://127.0.0.1:8000/dashboard/notes?scope=s1', '/dashboard/notes?scope=', 's1', 'atomic-memory'), false);
assert.equal(isSameAtomicMemorySwap('http://127.0.0.1:8000/dashboard/notes?scope=s1', '/dashboard/topics?scope=s1', 's1', 'atomic-memory'), false);
assert.equal(isSameAtomicMemorySwap('http://127.0.0.1:8000/dashboard/notes?scope=s1', '/dashboard/login', 's1', 'atomic-memory'), false);
assert.equal(isSameAtomicMemorySwap('http://127.0.0.1:8000/dashboard/topics?scope=s1', '/dashboard/topics?scope=s1', 's1', 'topic-memory'), false);

// 7. Independent tabs (separate instances) track independent targets.
const tab1 = createBatchTracker('scope-shared', 'atomic-memory');
const tab2 = createBatchTracker('scope-shared', 'atomic-memory');
tab1.applySnapshot({{ scope: 'scope-shared', family: 'atomic-memory', availability: 'available', cursor: 40, head: 60 }});
tab2.applySnapshot({{ scope: 'scope-shared', family: 'atomic-memory', availability: 'available', cursor: 50, head: 70 }});
assert.equal(tab1.start(), true);
assert.equal(tab2.start(), true);
assert.equal(tab1.getView().target, 60);
assert.equal(tab2.getView().target, 70);
tab1.cancel();
assert.equal(tab1.getView().active, false);
assert.equal(tab2.getView().target, 70);
"""
    _run_node(script)


def test_labels_en_and_zh_keep_identical_batch_tracking_keys():
    en = json.loads((DASHBOARD_DIR / "labels.en.json").read_text(encoding="utf-8"))
    zh = json.loads((DASHBOARD_DIR / "labels.json").read_text(encoding="utf-8"))
    assert set(en) == set(zh)
    batch_keys = {key for key in en if key.startswith("ps_batch_")}
    assert {
        "ps_batch_start",
        "ps_batch_reset",
        "ps_batch_cancel",
        "ps_batch_title",
        "ps_batch_cursor",
        "ps_batch_target",
        "ps_batch_head",
        "ps_batch_last_known",
    } <= batch_keys


def test_atomic_memory_page_renders_batch_controls_in_en_and_zh_only(dashboard):
    scope = create_scope(dashboard, "Batch tracking scope")["scope_id"]
    en = dashboard.get("/dashboard/notes", params={"scope": scope, "lang": "en"})
    assert en.status_code == 200, en.text
    assert 'data-batch-tracking="true"' in en.text
    assert "data-batch-start" in en.text and "Track up to here" in en.text
    assert "data-batch-reset" in en.text and "Reset" in en.text
    assert "data-batch-cancel" in en.text and "Cancel" in en.text
    assert "Current cursor" in en.text and "Fixed target" in en.text and "Latest input position" in en.text
    assert "/dashboard/static/batch-tracker.js" in en.text

    zh = dashboard.get("/dashboard/notes", params={"scope": scope, "lang": "zh"})
    assert zh.status_code == 200, zh.text
    assert "跟踪到此处" in zh.text and "重置目标" in zh.text and "取消" in zh.text
    assert "当前游标" in zh.text and "固定目标" in zh.text and "最新输入位置" in zh.text

    static_js = dashboard.get("/dashboard/static/batch-tracker.js")
    assert static_js.status_code == 200
    assert "PowerContextBatchTracker" in static_js.text

    for page, params in [
        ("topics", {}),
        ("methods", {"kind": "experience"}),
        ("methods", {"kind": "skill"}),
        ("profile", {}),
        ("handoff", {}),
        ("prompts", {}),
    ]:
        other = dashboard.get(f"/dashboard/{page}", params={"scope": scope, "lang": "en", **params})
        assert other.status_code == 200, other.text
        assert "data-batch-tracking" not in other.text
        assert "data-batch-start" not in other.text


def test_processing_status_fragment_exposes_real_sqlite_positions_and_inconsistency(tmp_path):
    async def scenario():
        async with _runtime(tmp_path) as (runtime, (scope, _)):
            sources = runtime.sources.for_scope(scope)
            for idx in (1, 2, 3):
                await sources.capture(CaptureSource(source_id=f"src-{idx}", content=f"Turn {idx}", metadata={}))
            async with runtime.primary_database.transaction() as connection:
                await SourceCursorRepository().save(
                    connection,
                    scope,
                    FAMILY_BINDINGS["memory"],
                    SourceCursor(sequence=2),
                    expected_generation=None,
                )
            app = create_app(application=runtime)
            app.include_router(router, prefix="/dashboard")
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                valid = await client.get(
                    "/dashboard/artifact-processing-status",
                    params={"scope": scope, "family": "atomic-memory", "lang": "en"},
                )
                assert valid.status_code == 200, valid.text
                assert 'data-progress-availability="available"' in valid.text
                assert 'data-source-cursor="2"' in valid.text
                assert 'data-source-head="3"' in valid.text

            # Now set cursor ahead of head (5 > 3) to verify unavailable progress marking.
            async with runtime.primary_database.transaction() as connection:
                await SourceCursorRepository().save(
                    connection,
                    scope,
                    FAMILY_BINDINGS["memory"],
                    SourceCursor(sequence=5),
                    expected_generation=1,
                )
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                invalid = await client.get(
                    "/dashboard/artifact-processing-status",
                    params={"scope": scope, "family": "atomic-memory", "lang": "en"},
                )
                assert invalid.status_code == 200, invalid.text
                assert 'data-progress-availability="unavailable"' in invalid.text
                assert 'data-source-cursor="5"' in invalid.text
                assert 'data-source-head="3"' in invalid.text

    asyncio.run(scenario())
