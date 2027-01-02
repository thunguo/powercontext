# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Local FastEmbed model selection, default compatibility, and strict profile isolation."""

from __future__ import annotations

import asyncio
import importlib.metadata
import math
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest
from sqlalchemy import select, text

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugins" / "knowledge-base"))
from pc_knowledge_base.content import ContentError, Snapshots, chunk_document, parser_for
from pc_knowledge_base.embedding import (
    DEFAULT_MODEL,
    PINNED_MODELS,
    SUPPORTED_MODELS,
    Embedding,
    _fit_input,
)
from pc_knowledge_base.models import Chunking, KBCreate, Reprocess, Retrieve, RetryImport, Settings, identity
from pc_knowledge_base.service import KnowledgeBase, setup
from pc_knowledge_base.store import EmbeddingProfileMismatchError, Store, chunks, doc_index, resources

from powercontext.builtin.plugins.storage import SQLitePluginStorage
from powercontext.plugins import ApiError

_ROOT = Path(__file__).resolve().parents[2]
_ZH_MODEL = "BAAI/bge-small-zh-v1.5"
_ZH_REVISION = "46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59"
_EN_MODEL = "BAAI/bge-small-en-v1.5"
_EN_REVISION = "aa8f8b060edb00e03bfdd08813a2949946c8ba55"


def _expected_profile(model: str, dimension: int, revision: str) -> str:
    return identity(
        "fastembed-v1",
        model,
        dimension,
        revision,
        importlib.metadata.version("fastembed"),
        "passage_embed/query_embed;reject-overlong",
    )


def _deterministic_vector(text: str, dimension: int) -> list[float]:
    lower = text.lower()
    vec = [0.0] * dimension
    if any(term in lower for term in ("backup", "snapshot", "restore", "checkpoint")):
        vec[0] = 1.0
    if any(term in lower for term in ("failover", "replica", "quorum", "switchover")):
        vec[1] = 1.0
    if vec[0] == 0.0 and vec[1] == 0.0:
        vec[2] = 1.0
    norm = math.sqrt(sum(v * v for v in vec))
    return [v / norm for v in vec]


class _StubEmbedding:
    def __init__(
        self,
        *,
        dimension: int,
        profile: str,
        model_name: str | None = None,
        fail_on_embed: bool = False,
    ):
        self.dimension = dimension
        self.profile = profile
        if model_name is not None:
            self.model_name = model_name
        self.fail_on_embed = fail_on_embed
        self.embed_calls: list[tuple[list[str], bool]] = []

    async def embed(self, values, query=False):
        self.embed_calls.append((list(values), query))
        assert not self.fail_on_embed, "Unexpected embedding call"
        return [_deterministic_vector(value, self.dimension) for value in values]

    async def embed_passages(self, values, bodies):
        return await self.embed(values, query=False)


class _StubSnapshots:
    def save(self, data: bytes) -> tuple[str, str]:
        digest = identity(data.decode("utf-8", errors="replace"))
        return f"snap-{digest[:12]}", digest

    def read(self, snapshot: str, digest: str) -> bytes:
        message = f"Unexpected snapshot read: {snapshot}"
        raise AssertionError(message)


class _FakeArtifact:
    def __init__(self, artifact_id: str, revision: int, content: dict[str, object], lifecycle_state: str = "active"):
        self.ref = SimpleNamespace(
            artifact_id=artifact_id,
            revision=revision,
            model_dump=lambda mode="json": {"artifact_id": artifact_id, "revision": revision},
        )
        self.content = content
        self.lifecycle_state = lifecycle_state
        self.lineage = SimpleNamespace(sources=[])


class _InMemoryHost:
    def __init__(self, principal_id: str = "user:admin"):
        self.caller = SimpleNamespace(principal_id=principal_id)
        self._scopes: dict[str, SimpleNamespace] = {}
        self._artifacts: dict[tuple[str, str], list[_FakeArtifact]] = {}
        self._source_seq = 0
        self.scopes = SimpleNamespace(create=self._create_scope)
        self.sources = SimpleNamespace(submit=self._submit_source)

    async def require(self, permission: str, scope: str | None = None, **kwargs):
        return None

    async def allowed(self, permission: str, scope: str | None = None, **kwargs) -> bool:
        return True

    async def _create_scope(self, *, title: str, summary: str, idempotency_key: str):
        scope_id = self._scopes.setdefault(
            idempotency_key, SimpleNamespace(scope_id="scope-" + identity(idempotency_key)[:12])
        ).scope_id
        return SimpleNamespace(scope_id=scope_id)

    async def _submit_source(self, scope: str, source_type: str, evidence):
        self._source_seq += 1
        ref = {"source_type": source_type, "source_id": f"src-{self._source_seq}", "key": evidence.key}
        return SimpleNamespace(model_dump=lambda mode="json": ref)

    def put_artifact(self, scope: str, artifact_id: str, content: dict[str, object]) -> _FakeArtifact:
        history = self._artifacts.setdefault((scope, artifact_id), [])
        artifact = _FakeArtifact(artifact_id, len(history) + 1, content)
        history.append(artifact)
        return artifact

    def reads(self, scope: str):
        host = self

        class _Reader:
            async def get(self, document_id: str, revision: int | None = None):
                history = host._artifacts.get((scope, document_id), [])
                if not history:
                    return None
                if revision is None:
                    return history[-1]
                return history[revision - 1] if 1 <= revision <= len(history) else None

            async def list(self, *, states=("active",), cursor=None, limit=50):
                items = [
                    history[-1]
                    for (item_scope, _), history in host._artifacts.items()
                    if item_scope == scope and history and history[-1].lifecycle_state in states
                ]
                return SimpleNamespace(items=items[:limit], next_cursor=None)

        return _Reader()


async def _publish_document(kb: KnowledgeBase, host: _InMemoryHost, scope: str, path: str, body: str) -> _FakeArtifact:
    adapter = parser_for(path)
    profile = adapter.profile()
    parsed = adapter.parse_document(body.encode("utf-8"), profile=profile)
    blocks = chunk_document(parsed, Chunking().model_dump(), structured=False)
    document_id = identity("document-v1", scope, "docs", path)
    original_source = {"source_type": "knowledge-base-file", "source_id": f"file-{path}", "relative_path": path}
    manifest = await kb.prepare(
        scope,
        document_id,
        {
            "document_id": document_id,
            "relative_path": path,
            "collection_id": "docs",
            "origin_kind": "browser_upload",
            "original_source": original_source,
            "chunking": Chunking().model_dump(),
            "manually_modified": False,
        },
        blocks,
    )
    return host.put_artifact(scope, document_id, manifest)


def test_default_model_profile_identity_is_preserved_verbatim(tmp_path, monkeypatch):
    pytest.importorskip("fastembed")

    emb_default = Embedding(DEFAULT_MODEL, str(tmp_path / "models"))
    expected = _expected_profile(_ZH_MODEL, 512, _ZH_REVISION)
    assert emb_default.model_name == _ZH_MODEL
    assert emb_default.repo_id == "Qdrant/bge-small-zh-v1.5"
    assert emb_default.revision == _ZH_REVISION
    assert emb_default.dimension == 512
    assert emb_default.profile == expected

    async def run_setup(env_value: str | None) -> tuple[str, int, str, str]:
        monkeypatch.setenv("POWERCONTEXT_KB_DATA_DIR", str(tmp_path / "data"))
        if env_value is None:
            monkeypatch.delenv("POWERCONTEXT_KB_MODEL", raising=False)
        else:
            monkeypatch.setenv("POWERCONTEXT_KB_MODEL", env_value)
        storage = SQLitePluginStorage(tmp_path / f"plugin-{env_value or 'unset'}.db")
        try:
            kb = await setup(SimpleNamespace(storage=storage))
            return (
                kb.embedding.model_name,
                kb.embedding.dimension,
                kb.embedding.revision,
                kb.embedding.profile,
            )
        finally:
            await storage.aclose()

    unset_result = asyncio.run(run_setup(None))
    explicit_result = asyncio.run(run_setup(_ZH_MODEL))
    assert unset_result == (_ZH_MODEL, 512, _ZH_REVISION, expected)
    assert explicit_result == unset_result


def test_additional_pinned_english_model_resolves_metadata_and_distinct_profile(tmp_path, monkeypatch):
    pytest.importorskip("fastembed")

    zh = Embedding(_ZH_MODEL, str(tmp_path / "models"))
    en = Embedding(_EN_MODEL, str(tmp_path / "models"))
    assert en.model_name == _EN_MODEL
    assert en.repo_id == "Qdrant/bge-small-en-v1.5-onnx-Q"
    assert en.revision == _EN_REVISION
    assert en.dimension == 384
    assert en.profile == _expected_profile(_EN_MODEL, 384, _EN_REVISION)
    assert en.profile != zh.profile

    async def run_setup():
        monkeypatch.setenv("POWERCONTEXT_KB_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setenv("POWERCONTEXT_KB_MODEL", _EN_MODEL)
        storage = SQLitePluginStorage(tmp_path / "plugin-en.db")
        try:
            kb = await setup(SimpleNamespace(storage=storage))
            assert kb.embedding.model_name == _EN_MODEL
            assert kb.embedding.dimension == 384
            assert kb.embedding.revision == _EN_REVISION
            assert kb.embedding.profile == en.profile
            assert kb.store.dimension == 384
        finally:
            await storage.aclose()

    asyncio.run(run_setup())


@pytest.mark.parametrize(
    ("fastembed_version", "metadata_repo"),
    [
        ("0.7.0", "qdrant/bge-small-en-v1.5-onnx-q"),
        ("0.9.1", "Qdrant/bge-small-en-v1.5-onnx-Q"),
    ],
)
def test_english_embedding_accepts_fastembed_repo_casing_variants(
    tmp_path, monkeypatch, fastembed_version: str, metadata_repo: str
):
    class _FakeTextEmbedding:
        @staticmethod
        def list_supported_models():
            return [
                {
                    "model": _EN_MODEL,
                    "dim": 384,
                    "sources": {"hf": metadata_repo},
                    "model_file": "model_optimized.onnx",
                }
            ]

    orig_version = importlib.metadata.version
    monkeypatch.setitem(sys.modules, "fastembed", SimpleNamespace(TextEmbedding=_FakeTextEmbedding))
    monkeypatch.setattr(
        importlib.metadata,
        "version",
        lambda name: fastembed_version if name == "fastembed" else orig_version(name),
    )

    emb = Embedding(_EN_MODEL, str(tmp_path / "models"))
    assert emb.model_name == _EN_MODEL
    assert emb.repo_id == "Qdrant/bge-small-en-v1.5-onnx-Q"
    assert emb.revision == _EN_REVISION
    assert emb.dimension == 384
    assert emb.profile == identity(
        "fastembed-v1",
        _EN_MODEL,
        384,
        _EN_REVISION,
        fastembed_version,
        "passage_embed/query_embed;reject-overlong",
    )


@pytest.mark.parametrize("bad_repo", ["Qdrant/bge-small-en-v1.5-onnx", None, 123])
def test_english_embedding_rejects_mismatched_or_missing_fastembed_repo(tmp_path, monkeypatch, bad_repo: object):
    class _FakeTextEmbedding:
        @staticmethod
        def list_supported_models():
            return [
                {
                    "model": _EN_MODEL,
                    "dim": 384,
                    "sources": {"hf": bad_repo},
                    "model_file": "model_optimized.onnx",
                }
            ]

    monkeypatch.setitem(sys.modules, "fastembed", SimpleNamespace(TextEmbedding=_FakeTextEmbedding))

    with pytest.raises(RuntimeError, match="Pinned repository"):
        Embedding(_EN_MODEL, str(tmp_path / "models"))


@pytest.mark.parametrize("bad_model", ["", "unknown/model", "BAAI/bge-large-en-v1.5"])
def test_unknown_or_unpinned_model_raises_actionable_error_listing_supported_models(tmp_path, bad_model):
    with pytest.raises(ValueError, match="Unsupported embedding model") as exc_info:
        Embedding(bad_model, str(tmp_path / "models"))
    message = str(exc_info.value)
    assert "POWERCONTEXT_KB_MODEL" in message
    for supported in SUPPORTED_MODELS:
        assert supported in message


class _FakeTokenizer:
    def __init__(self, max_length: int = 6):
        self.truncation = {"max_length": max_length}

    def to_str(self) -> str:
        return "fake"

    def no_truncation(self) -> None:
        return None

    def encode(self, text: str):
        return SimpleNamespace(ids=text.split())


def test_embedding_downloads_pinned_repo_validates_dimension_and_token_limits(tmp_path, monkeypatch):
    fastembed = pytest.importorskip("fastembed")
    onnx_embedding = pytest.importorskip("fastembed.text.onnx_embedding")
    huggingface_hub = pytest.importorskip("huggingface_hub")
    tokenizers = pytest.importorskip("tokenizers")

    spec = PINNED_MODELS[_EN_MODEL]
    downloaded_calls: list[tuple[str, str, str, list[str]]] = []
    cached_snapshot = tmp_path / "models" / spec.cache_dir_name / "snapshots" / spec.revision

    def fake_snapshot_download(repo_id, *, revision, cache_dir, allow_patterns):
        downloaded_calls.append((repo_id, revision, cache_dir, list(allow_patterns)))
        cached_snapshot.mkdir(parents=True, exist_ok=True)
        for name in allow_patterns:
            (cached_snapshot / name).write_bytes(b"ok")
        return str(cached_snapshot)

    class _FakeInner(onnx_embedding.OnnxTextEmbedding):
        def __init__(self):
            self.tokenizer = cast(Any, _FakeTokenizer())

    returned_dim = 384

    class _FakeTextEmbedding:
        list_supported_models = staticmethod(fastembed.TextEmbedding.list_supported_models)

        def __init__(self, *, model_name, specific_model_path, threads):
            assert model_name == _EN_MODEL
            assert specific_model_path == str(cached_snapshot)
            assert threads == 2
            self.model = _FakeInner()

        def passage_embed(self, values):
            return [np.ones(returned_dim, dtype=np.float32) for _ in values]

        def query_embed(self, values):
            return [np.ones(returned_dim, dtype=np.float32) for _ in values]

    monkeypatch.setattr(huggingface_hub, "snapshot_download", fake_snapshot_download)
    monkeypatch.setattr(fastembed, "TextEmbedding", _FakeTextEmbedding)
    monkeypatch.setattr(tokenizers.Tokenizer, "from_str", staticmethod(lambda _: _FakeTokenizer()))

    emb = Embedding(_EN_MODEL, str(tmp_path / "models"))
    vectors = asyncio.run(emb.embed(["short query text"], query=True))
    assert len(vectors) == 1 and len(vectors[0]) == 384
    assert downloaded_calls == [(spec.repo_id, spec.revision, str(tmp_path / "models"), list(spec.files))]

    # Second instance reuses the local snapshot without calling snapshot_download again.
    emb_cached = Embedding(_EN_MODEL, str(tmp_path / "models"))
    vectors_cached = asyncio.run(emb_cached.embed_passages(["h1 h2 h3\nbody text"], ["body text"]))
    assert len(vectors_cached) == 1 and len(vectors_cached[0]) == 384
    assert len(downloaded_calls) == 1

    # Overlong query text must fail rather than silently truncate.
    with pytest.raises(ContentError, match="token limit"):
        asyncio.run(emb_cached.embed(["one two three four five six seven"], query=True))

    # Overlong passage body must fail rather than drop body text.
    with pytest.raises(ContentError, match="token limit"):
        asyncio.run(
            emb_cached.embed_passages(
                ["title\none two three four five six seven"], ["one two three four five six seven"]
            )
        )

    # Output vector dimension mismatch against pinned profile must fail.
    returned_dim = 512
    with pytest.raises(RuntimeError, match="Embedding dimension does not match"):
        asyncio.run(emb_cached.embed(["short query"], query=True))


def test_fit_input_trims_only_metadata_prefix_and_accounts_for_input_prefix():
    tok = _FakeTokenizer(max_length=6)
    fitted = _fit_input(tok, 6, "alpha beta gamma delta\nkeep body", "keep body", input_prefix="query: ")
    assert fitted.endswith("keep body")
    assert len(tok.encode("query: " + fitted).ids) <= 6
    with pytest.raises(ContentError, match="token limit"):
        _fit_input(tok, 6, "one two three four five six", None, input_prefix="query: ")


def test_additional_model_fresh_storage_index_restart_and_retrieval(tmp_path):
    pytest.importorskip("fastembed")
    pytest.importorskip("opendal")

    en_profile = _expected_profile(_EN_MODEL, 384, _EN_REVISION)
    db_path = tmp_path / "fresh-en-plugin.db"
    snapshots_dir = tmp_path / "snapshots"
    host = _InMemoryHost()

    async def scenario():
        # 1. Fresh storage: create KB and index two distinct English documents under the additional model.
        storage1 = SQLitePluginStorage(db_path)
        try:
            store1 = Store(storage1, 384)
            await store1.initialize()
            emb1 = _StubEmbedding(dimension=384, profile=en_profile)
            kb1 = KnowledgeBase(host, store1, Snapshots(snapshots_dir, []), emb1)
            default_space = (await kb1.default())["space_scope_id"]
            created = await kb1.kb_create(
                SimpleNamespace(
                    body=KBCreate(
                        space_scope_id=default_space,
                        title="English manuals",
                        idempotency_key="en-kb-1",
                    )
                )
            )
            scope = created["scope_id"]
            doc_backup = await _publish_document(
                kb1,
                host,
                scope,
                "manuals/backup.md",
                "# Backup Runbook\n\nVerify the nightly snapshot checksum before restoring a cluster.",
            )
            doc_failover = await _publish_document(
                kb1,
                host,
                scope,
                "manuals/failover.md",
                "# Failover Guide\n\nPromote the standby replica only after quorum health checks pass.",
            )
            assert len(emb1.embed_calls) == 2
        finally:
            await storage1.aclose()

        # 2. Restart plugin on the same persistent storage with the same configuration.
        storage2 = SQLitePluginStorage(db_path)
        try:
            store2 = Store(storage2, 384)
            await store2.initialize()
            emb2 = _StubEmbedding(dimension=384, profile=en_profile)
            kb2 = KnowledgeBase(host, store2, Snapshots(snapshots_dir, []), emb2)

            vector_res = await kb2.retrieve(
                SimpleNamespace(
                    scope_id=scope,
                    body=Retrieve(query="standby replica quorum", mode="vector", limit=5),
                )
            )
            assert vector_res["hits"]
            assert vector_res["hits"][0]["document"]["artifact_id"] == doc_failover.ref.artifact_id
            assert vector_res["hits"][0]["relative_path"] == "manuals/failover.md"
            assert vector_res["hits"][0]["source"]["relative_path"] == "manuals/failover.md"

            hybrid_res = await kb2.retrieve(
                SimpleNamespace(
                    scope_id=scope,
                    body=Retrieve(query="nightly snapshot checksum", mode="hybrid", limit=5),
                )
            )
            assert hybrid_res["hits"]
            assert hybrid_res["hits"][0]["document"]["artifact_id"] == doc_backup.ref.artifact_id
            assert hybrid_res["hits"][0]["relative_path"] == "manuals/backup.md"
            assert hybrid_res["hits"][0]["source"]["relative_path"] == "manuals/backup.md"

            # 3. With a matching profile, full-text search must work with ZERO embedding calls.
            emb_no_call = _StubEmbedding(dimension=384, profile=en_profile, fail_on_embed=True)
            kb_fts = KnowledgeBase(host, store2, Snapshots(snapshots_dir, []), emb_no_call)
            fts_res = await kb_fts.retrieve(
                SimpleNamespace(
                    scope_id=scope,
                    body=Retrieve(query="standby replica", mode="fts", limit=5),
                )
            )
            assert fts_res["hits"]
            assert fts_res["hits"][0]["document"]["artifact_id"] == doc_failover.ref.artifact_id
            assert fts_res["hits"][0]["source"]["relative_path"] == "manuals/failover.md"
            assert emb_no_call.embed_calls == []
        finally:
            await storage2.aclose()

    asyncio.run(scenario())


def test_profile_matching_same_dim_mismatch_and_dim_mismatch_with_restore(tmp_path):
    pytest.importorskip("fastembed")
    pytest.importorskip("opendal")

    profile_a = _expected_profile(_ZH_MODEL, 512, _ZH_REVISION)
    profile_b_same_dim = identity("fastembed-v1", "custom/other-512-model", 512, "deadbeef", "0.9.1", "rules")
    profile_c_diff_dim = _expected_profile(_EN_MODEL, 384, _EN_REVISION)

    db_path = tmp_path / "profile-cases.db"
    snapshots_dir = tmp_path / "snapshots"
    host = _InMemoryHost()

    async def snapshot_db_state(
        store: Store,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        async with store.engine.connect() as c:
            chunk_rows = [dict(r) for r in (await c.execute(select(chunks).order_by(chunks.c.row_id))).mappings()]
            doc_rows = [
                dict(r) for r in (await c.execute(select(doc_index).order_by(doc_index.c.result_id))).mappings()
            ]
            res_rows = [
                dict(r)
                for r in (
                    await c.execute(
                        select(resources).order_by(
                            resources.c.scope_id, resources.c.resource_kind, resources.c.resource_key
                        )
                    )
                ).mappings()
            ]
        return chunk_rows, doc_rows, res_rows

    async def scenario():
        # Populate storage with Profile A (512-dim).
        storage1 = SQLitePluginStorage(db_path)
        try:
            store1 = Store(storage1, 512)
            await store1.initialize()
            emb1 = _StubEmbedding(dimension=512, profile=profile_a)
            kb1 = KnowledgeBase(host, store1, Snapshots(snapshots_dir, []), emb1)
            space = (await kb1.default())["space_scope_id"]
            created = await kb1.kb_create(
                SimpleNamespace(body=KBCreate(space_scope_id=space, title="Default KB", idempotency_key="kb-a"))
            )
            scope = created["scope_id"]
            doc = await _publish_document(
                kb1, host, scope, "ops/backup.md", "# Backup\n\nCheck backup snapshots before restart."
            )
            doc_id = doc.ref.artifact_id
            result_id = doc.content["result_id"]
            original_state = await snapshot_db_state(store1)
        finally:
            await storage1.aclose()

        # Case (a): Matching profile (same model & dimension).
        storage_match = SQLitePluginStorage(db_path)
        try:
            store_match = Store(storage_match, 512)
            await store_match.initialize()
            emb_match = _StubEmbedding(dimension=512, profile=profile_a)
            kb_match = KnowledgeBase(host, store_match, Snapshots(snapshots_dir, []), emb_match)
            res_vec = await kb_match.retrieve(
                SimpleNamespace(scope_id=scope, body=Retrieve(query="backup snapshots", mode="vector", limit=5))
            )
            assert [h["document"]["artifact_id"] for h in res_vec["hits"]] == [doc_id]
            cached = await store_match.cached_vectors(scope, doc_id, result_id, embedding_profile=profile_a)
            assert len(cached) == 1 and len(next(iter(cached.values()))) == 512
        finally:
            await storage_match.aclose()

        # Case (b): Different profile with the SAME dimension (512 != 512-other)
        # Case (c): Dimension mismatch (512 vs 384)
        for label, dim, mismatched_profile in (
            ("same-dimension", 512, profile_b_same_dim),
            ("dimension-mismatch", 384, profile_c_diff_dim),
        ):
            storage_bad = SQLitePluginStorage(db_path)
            try:
                store_bad = Store(storage_bad, dim)
                await store_bad.initialize()
                emb_bad = _StubEmbedding(dimension=dim, profile=mismatched_profile, fail_on_embed=True)
                kb_bad = KnowledgeBase(host, store_bad, Snapshots(snapshots_dir, []), emb_bad)

                # All retrieval modes (vector, hybrid, fts) fail closed without calling embedding.
                for mode in ("vector", "hybrid", "fts"):
                    with pytest.raises(ApiError, match="Embedding profile changed") as exc_info:
                        await kb_bad.retrieve(
                            SimpleNamespace(scope_id=scope, body=Retrieve(query="backup", mode=mode, limit=5))
                        )
                    assert exc_info.value.status == 409, label

                # Generic Artifact search also fails closed.
                with pytest.raises(ApiError, match="Embedding profile changed"):
                    await kb_bad.search_artifacts(
                        SimpleNamespace(scope_id=scope, search={"query": "backup", "mode": "hybrid"}, max_bytes=None)
                    )

                # Direct search_with_signals never surfaces hits from a different profile.
                emb_bad_callable = _StubEmbedding(dimension=dim, profile=mismatched_profile)
                kb_bad_direct = KnowledgeBase(host, store_bad, Snapshots(snapshots_dir, []), emb_bad_callable)
                if dim == 512:
                    direct_hits, _ = await kb_bad_direct.search_with_signals([scope], "backup", "vector", 5)
                    assert direct_hits == []
                else:
                    # Direct store validation rejects mismatched vector/query dimensions.
                    with pytest.raises(ValueError, match="dimension"):
                        await store_bad.candidates([scope], "backup", [0.0] * 512, "vector", 5)
                    with pytest.raises(ValueError, match="dimension"):
                        await store_bad.prepare(
                            scope,
                            "other-doc",
                            "other-res",
                            [
                                {
                                    "chunk_id": "c1",
                                    "text": "x",
                                    "heading_path": [],
                                    "locator": {},
                                    "manually_modified": False,
                                }
                            ],
                            [[0.0] * 512],
                        )

                # Cached vector reuse is blocked even when dimensions match.
                assert (
                    await store_bad.cached_vectors(scope, doc_id, result_id, embedding_profile=mismatched_profile) == {}
                )

                # New publications, imports, reprocess, retry, edits, and creating a new KB all fail closed.
                with pytest.raises(ApiError, match="Embedding profile changed"):
                    await kb_bad.accept(scope, f"imp-{label}", b"new body", "new.md", "docs", "browser_upload")
                with pytest.raises(ApiError, match="Embedding profile changed"):
                    await kb_bad.reprocess(
                        SimpleNamespace(
                            scope_id=scope,
                            path_params={"document_id": doc_id},
                            body=Reprocess(idempotency_key=f"rep-{label}"),
                        )
                    )
                with pytest.raises(ApiError, match="Embedding profile changed"):
                    await kb_bad.retry_import(
                        SimpleNamespace(
                            scope_id=scope,
                            path_params={"request_id": "req-1"},
                            body=RetryImport(idempotency_key=f"ret-{label}"),
                        )
                    )
                with pytest.raises(ApiError, match="Embedding profile changed"):
                    await kb_bad.generate(SimpleNamespace(scope_id=scope, sources=[]), MagicMock())
                with pytest.raises(ApiError, match="Embedding profile changed"):
                    await kb_bad.update_artifact(
                        SimpleNamespace(scope_id=scope, artifact_id=doc_id, expected_revision=1, content={}),
                        MagicMock(),
                    )
                with pytest.raises(ApiError, match=r"Embedding (profile|dimension) changed"):
                    await kb_bad.kb_create(
                        SimpleNamespace(
                            body=KBCreate(
                                space_scope_id=space,
                                title=f"Mixed {label}",
                                idempotency_key=f"kb-mixed-{label}",
                            )
                        )
                    )
                assert emb_bad.embed_calls == []
                # Stored data must remain untouched.
                assert await snapshot_db_state(store_bad) == original_state
            finally:
                await storage_bad.aclose()

        # Restore original configuration: original index is usable again with unaltered contents.
        storage_restored = SQLitePluginStorage(db_path)
        try:
            store_restored = Store(storage_restored, 512)
            await store_restored.initialize()
            assert await snapshot_db_state(store_restored) == original_state
            emb_restored = _StubEmbedding(dimension=512, profile=profile_a)
            kb_restored = KnowledgeBase(host, store_restored, Snapshots(snapshots_dir, []), emb_restored)
            res = await kb_restored.retrieve(
                SimpleNamespace(scope_id=scope, body=Retrieve(query="backup snapshots", mode="hybrid", limit=5))
            )
            assert [h["document"]["artifact_id"] for h in res["hits"]] == [doc_id]
            cached_restored = await store_restored.cached_vectors(scope, doc_id, result_id, embedding_profile=profile_a)
            assert len(cached_restored) == 1
        finally:
            await storage_restored.aclose()

    asyncio.run(scenario())


class _FakeMappings:
    def __init__(self, rows: list[dict[str, Any]]):
        self._rows = rows

    def first(self) -> dict[str, Any] | None:
        return self._rows[0] if self._rows else None

    def __iter__(self):
        return iter(self._rows)


class _FakeNativeResult:
    def __init__(self, *, first=None, mappings=None):
        self._first = first
        self._mappings = mappings or []

    def first(self):
        return self._first

    def mappings(self):
        return _FakeMappings(self._mappings)


def _make_fake_native_storage(
    executed_sql: list[str],
    existing_column_type: tuple[str, str],
    *,
    binding_row: dict[str, Any] | None = None,
):
    class _FakeConn:
        async def execute(self, stmt, params=None):
            sql = str(stmt)
            executed_sql.append(sql)
            if "TABLE_NAME = 'kb_search' AND COLUMN_NAME = 'embedding'" in sql:
                return _FakeNativeResult(first=existing_column_type)
            if binding_row is not None and "FROM pc_knowledge_base_resources" in sql and "scope_id" in sql:
                return _FakeNativeResult(mappings=[binding_row])
            return _FakeNativeResult()

        async def scalar(self, stmt, params=None):
            sql = str(stmt)
            executed_sql.append(sql)
            return 263 if "CHARACTER_MAXIMUM_LENGTH" in sql else None

        async def run_sync(self, fn):
            return True

    class _FakeEngine:
        @asynccontextmanager
        async def begin(self):
            yield _FakeConn()

        @asynccontextmanager
        async def connect(self):
            yield _FakeConn()

    return SimpleNamespace(engine=lambda: _FakeEngine(), backend="oceanbase")


def test_native_store_initialize_rejects_existing_kb_search_dimension_mismatch_without_altering_column():
    executed_sql: list[str] = []
    storage = _make_fake_native_storage(executed_sql, ("vector(512)", "vector(512)"))

    async def scenario():
        store_mismatch = Store(storage, 384)
        with pytest.raises(RuntimeError, match=r"vector\(512\).*VECTOR\(384\)"):
            await store_mismatch.initialize()
        assert not any("ALTER TABLE kb_search" in sql for sql in executed_sql)
        assert not any("DROP INDEX" in sql for sql in executed_sql)
        assert not any("CREATE FULLTEXT INDEX" in sql for sql in executed_sql)

        # Restoring matching dimension succeeds without altering kb_search.
        executed_sql.clear()
        store_ok = Store(storage, 512)
        store_ok._upgrade_lexical_index = AsyncMock()
        await store_ok.initialize()
        assert not any("ALTER TABLE kb_search" in sql for sql in executed_sql)

    asyncio.run(scenario())


@pytest.mark.parametrize("locale", ("en", "zh"))
def test_docs_document_local_embedding_models_in_both_locales(locale: str):
    guide = (_ROOT / "docs" / locale / "docs" / "workflows" / "knowledge-base.md").read_text(encoding="utf-8")
    for token in (
        "POWERCONTEXT_KB_MODEL",
        _ZH_MODEL,
        "Qdrant/bge-small-zh-v1.5",
        _ZH_REVISION,
        "512",
        _EN_MODEL,
        "Qdrant/bge-small-en-v1.5-onnx-Q",
        _EN_REVISION,
        "384",
        "embedding_model",
    ):
        assert token in guide, f"{token!r} missing from {locale} guide"

    rfc = (_ROOT / "docs" / locale / "rfcs" / "2570-knowledge-base.md").read_text(encoding="utf-8")
    for token in (
        "POWERCONTEXT_KB_MODEL",
        _ZH_MODEL,
        "Qdrant/bge-small-zh-v1.5",
        "512",
        _EN_MODEL,
        "Qdrant/bge-small-en-v1.5-onnx-Q",
        "384",
        "pc_knowledge_base_resources",
        "kb_search",
        "embedding_model",
    ):
        assert token in rfc, f"{token!r} missing from {locale} RFC"


def test_pinned_model_catalog_includes_token_limits():
    for model_name in (_ZH_MODEL, _EN_MODEL):
        spec = PINNED_MODELS[model_name]
        assert spec.max_tokens == 512
        assert spec.files


def test_store_deployment_profile_binding_rejects_same_width_384_conflict_and_preserves_storage(tmp_path):
    profile_en_a = identity("fastembed-v1", _EN_MODEL, 384, _EN_REVISION, "test-ver", "rules")
    profile_en_b_same_width = identity("fastembed-v1", "BAAI/other-384-model", 384, "cafebabe", "test-ver", "rules")
    profile_zh_512 = identity("fastembed-v1", _ZH_MODEL, 512, _ZH_REVISION, "test-ver", "rules")

    db_path = tmp_path / "bound-384.db"
    host = _InMemoryHost()

    async def snapshot_tables(store: Store):
        async with store.engine.connect() as c:
            return (
                [dict(r) for r in (await c.execute(select(chunks).order_by(chunks.c.row_id))).mappings()],
                [dict(r) for r in (await c.execute(select(doc_index).order_by(doc_index.c.result_id))).mappings()],
                [
                    dict(r)
                    for r in (
                        await c.execute(
                            select(resources).order_by(
                                resources.c.scope_id, resources.c.resource_kind, resources.c.resource_key
                            )
                        )
                    ).mappings()
                ],
            )

    async def scenario():
        storage1 = SQLitePluginStorage(db_path)
        try:
            store1 = Store(storage1, 384, embedding_profile=profile_en_a, embedding_model=_EN_MODEL)
            await store1.initialize()
            binding = await store1.deployment_embedding_binding()
            assert binding == {"embedding_profile": profile_en_a, "dimension": 384, "model": _EN_MODEL}

            emb1 = _StubEmbedding(dimension=384, profile=profile_en_a, model_name=_EN_MODEL)
            kb1 = KnowledgeBase(host, store1, _StubSnapshots(), emb1)
            space = (await kb1.default())["space_scope_id"]
            created = await kb1.kb_create(
                SimpleNamespace(body=KBCreate(space_scope_id=space, title="EN Docs", idempotency_key="en-1"))
            )
            scope = created["scope_id"]
            doc = await _publish_document(
                kb1,
                host,
                scope,
                "guides/failover.md",
                "# Failover\n\nVerify replica quorum before promoting a standby.",
            )
            doc_id = doc.ref.artifact_id
            result_id = doc.content["result_id"]
            original_state = await snapshot_tables(store1)
        finally:
            await storage1.aclose()

        # Startup with a different 384-dim model (same width, different profile) fails closed.
        storage_same_dim = SQLitePluginStorage(db_path)
        try:
            store_same_dim = Store(
                storage_same_dim,
                384,
                embedding_profile=profile_en_b_same_width,
                embedding_model="BAAI/other-384-model",
            )
            with pytest.raises(EmbeddingProfileMismatchError, match="Embedding profile changed"):
                await store_same_dim.initialize()
            assert await snapshot_tables(store_same_dim) == original_state

            # Even without startup binding check, runtime reads/writes and cache reuse reject same-width mismatch.
            store_runtime = Store(storage_same_dim, 384)
            await store_runtime.initialize()
            emb_wrong = _StubEmbedding(
                dimension=384,
                profile=profile_en_b_same_width,
                model_name="BAAI/other-384-model",
                fail_on_embed=True,
            )
            kb_wrong = KnowledgeBase(host, store_runtime, _StubSnapshots(), emb_wrong)
            for mode in ("vector", "hybrid", "fts"):
                with pytest.raises(ApiError, match="Embedding profile changed") as exc_info:
                    await kb_wrong.retrieve(
                        SimpleNamespace(scope_id=scope, body=Retrieve(query="replica quorum", mode=mode, limit=5))
                    )
                assert exc_info.value.status == 409
            with pytest.raises(ApiError, match="Embedding profile changed"):
                await kb_wrong.kb_create(
                    SimpleNamespace(body=KBCreate(space_scope_id=space, title="Wrong 384", idempotency_key="wrong-384"))
                )
            with pytest.raises(ApiError, match="Embedding profile changed"):
                await kb_wrong.accept(scope, "imp-wrong-384", b"body", "new.md", "docs", "browser_upload")
            assert (
                await store_runtime.cached_vectors(scope, doc_id, result_id, embedding_profile=profile_en_b_same_width)
                == {}
            )
            assert emb_wrong.embed_calls == []
            assert await snapshot_tables(store_runtime) == original_state
        finally:
            await storage_same_dim.aclose()

        # Startup with a different width (512-dim) also fails closed without mutating storage.
        storage_diff_dim = SQLitePluginStorage(db_path)
        try:
            store_diff_dim = Store(storage_diff_dim, 512, embedding_profile=profile_zh_512, embedding_model=_ZH_MODEL)
            with pytest.raises(EmbeddingProfileMismatchError, match=r"Embedding dimension changed"):
                await store_diff_dim.initialize()
            assert await snapshot_tables(store_diff_dim) == original_state
        finally:
            await storage_diff_dim.aclose()

        # Restoring the original 384-dim profile succeeds cleanly and retrieves the indexed document.
        storage_restored = SQLitePluginStorage(db_path)
        try:
            store_restored = Store(storage_restored, 384, embedding_profile=profile_en_a, embedding_model=_EN_MODEL)
            await store_restored.initialize()
            assert await snapshot_tables(store_restored) == original_state
            emb_restored = _StubEmbedding(dimension=384, profile=profile_en_a, model_name=_EN_MODEL)
            kb_restored = KnowledgeBase(host, store_restored, _StubSnapshots(), emb_restored)
            res = await kb_restored.retrieve(
                SimpleNamespace(scope_id=scope, body=Retrieve(query="replica quorum", mode="hybrid", limit=5))
            )
            assert [hit["document"]["artifact_id"] for hit in res["hits"]] == [doc_id]
        finally:
            await storage_restored.aclose()

    asyncio.run(scenario())


def test_concurrent_startup_and_registration_bind_single_profile_safely(tmp_path):
    profile_a = identity("fastembed-v1", _EN_MODEL, 384, _EN_REVISION, "test-ver", "rules")
    profile_b = identity("fastembed-v1", "BAAI/other-384-model", 384, "deadbeef", "test-ver", "rules")

    async def scenario():
        # 1. Concurrent startup with the SAME profile binds once cleanly and supports reader restart under writer lock.
        same_db = tmp_path / "concurrent-same.db"
        s1, s2 = SQLitePluginStorage(same_db), SQLitePluginStorage(same_db)
        try:
            a = Store(s1, 384, embedding_profile=profile_a, embedding_model=_EN_MODEL)
            b = Store(s2, 384, embedding_profile=profile_a, embedding_model=_EN_MODEL)
            await asyncio.gather(a.initialize(), b.initialize())
            assert await a.deployment_embedding_binding() == {
                "embedding_profile": profile_a,
                "dimension": 384,
                "model": _EN_MODEL,
            }
            # Already-bound SQLite database must still initialize while another instance holds BEGIN IMMEDIATE.
            async with a.engine.begin() as writer:
                await writer.execute(text("BEGIN IMMEDIATE"))
                async with b.engine.connect() as reader:
                    await reader.execute(text("PRAGMA busy_timeout=50"))
                await b.initialize()
        finally:
            await s1.aclose()
            await s2.aclose()

        # 2. Concurrent startup with TWO DIFFERENT 384-dim profiles binds exactly one winner and rejects the other.
        race_db = tmp_path / "concurrent-conflict.db"
        r1, r2 = SQLitePluginStorage(race_db), SQLitePluginStorage(race_db)
        try:
            store_a = Store(r1, 384, embedding_profile=profile_a, embedding_model=_EN_MODEL)
            store_b = Store(r2, 384, embedding_profile=profile_b, embedding_model="BAAI/other-384-model")
            outcomes = await asyncio.gather(store_a.initialize(), store_b.initialize(), return_exceptions=True)
            successes = [o for o in outcomes if o is None]
            errors = [o for o in outcomes if isinstance(o, EmbeddingProfileMismatchError)]
            assert len(successes) == 1 and len(errors) == 1, outcomes
            binding = await store_a.deployment_embedding_binding()
            assert binding is not None
            assert binding["embedding_profile"] in {profile_a, profile_b}
            assert binding["dimension"] == 384
        finally:
            await r1.aclose()
            await r2.aclose()

        # 3. Concurrent kb_create registration with conflicting same-width profiles binds one and rejects the other.
        reg_db = tmp_path / "concurrent-kb-create.db"
        k1, k2 = SQLitePluginStorage(reg_db), SQLitePluginStorage(reg_db)
        try:
            st1, st2 = Store(k1, 384), Store(k2, 384)
            await asyncio.gather(st1.initialize(), st2.initialize())
            host = _InMemoryHost()
            kb_a = KnowledgeBase(
                host, st1, _StubSnapshots(), _StubEmbedding(dimension=384, profile=profile_a, model_name=_EN_MODEL)
            )
            kb_b = KnowledgeBase(
                host,
                st2,
                _StubSnapshots(),
                _StubEmbedding(dimension=384, profile=profile_b, model_name="BAAI/other-384-model"),
            )
            space = (await kb_a.default())["space_scope_id"]
            results = await asyncio.gather(
                kb_a.kb_create(
                    SimpleNamespace(body=KBCreate(space_scope_id=space, title="KB A", idempotency_key="race-a"))
                ),
                kb_b.kb_create(
                    SimpleNamespace(body=KBCreate(space_scope_id=space, title="KB B", idempotency_key="race-b"))
                ),
                return_exceptions=True,
            )
            created_rows = [r for r in results if isinstance(r, dict)]
            api_errors = [r for r in results if isinstance(r, ApiError)]
            assert len(created_rows) == 1 and len(api_errors) == 1, results
            assert api_errors[0].status == 409
            binding = await st1.deployment_embedding_binding()
            assert binding is not None
            assert binding["embedding_profile"] == created_rows[0]["value"]["embedding_profile"]
        finally:
            await k1.aclose()
            await k2.aclose()

    asyncio.run(scenario())


def test_legacy_populated_chinese_index_survives_mismatched_startup_and_recovers_on_restore(tmp_path):
    zh_profile = identity("fastembed-v1", _ZH_MODEL, 512, _ZH_REVISION, "test-ver", "rules")
    zh_other_same_width = identity("fastembed-v1", "BAAI/other-512-model", 512, "12345678", "test-ver", "rules")
    en_profile = identity("fastembed-v1", _EN_MODEL, 384, _EN_REVISION, "test-ver", "rules")

    db_path = tmp_path / "legacy-zh.db"
    host = _InMemoryHost()

    async def scenario():
        # Create a populated legacy 512-dim Chinese index WITHOUT a deployment binding row and WITHOUT lexical_version.
        storage_legacy = SQLitePluginStorage(db_path)
        try:
            store_legacy = Store(storage_legacy, 512)
            await store_legacy.initialize()
            emb_zh = _StubEmbedding(dimension=512, profile=zh_profile, model_name=_ZH_MODEL)
            kb_legacy = KnowledgeBase(host, store_legacy, _StubSnapshots(), emb_zh)
            space = (await kb_legacy.default())["space_scope_id"]
            created = await kb_legacy.kb_create(
                SimpleNamespace(body=KBCreate(space_scope_id=space, title="中文运维库", idempotency_key="zh-legacy"))
            )
            scope = created["scope_id"]
            doc = await _publish_document(
                kb_legacy,
                host,
                scope,
                "ops/backup_zh.md",
                "# 备份手册\n\n重启前请核对夜间 backup snapshot 校验和。",
            )
            doc_id = doc.ref.artifact_id
            # Remove deployment binding (simulating a pre-binding release) and drop lexical_version (interrupted upgrade).
            async with store_legacy.engine.begin() as c:
                await c.execute(
                    text(
                        "DELETE FROM pc_knowledge_base_resources "
                        "WHERE scope_id = '__deployment__' AND resource_kind = 'deployment'"
                    )
                )
                await c.execute(text("DROP INDEX kb_doc_index_lexical"))
                await c.execute(text("ALTER TABLE pc_knowledge_base_doc_index DROP COLUMN lexical_version"))
            async with store_legacy.engine.connect() as c:
                original_chunks = [
                    dict(r) for r in (await c.execute(select(chunks).order_by(chunks.c.row_id))).mappings()
                ]
        finally:
            await storage_legacy.aclose()

        # Mismatched startups (384-dim English OR 512-dim different model) must fail BEFORE schema upgrade or binding.
        for dim, bad_profile, bad_model in (
            (384, en_profile, _EN_MODEL),
            (512, zh_other_same_width, "BAAI/other-512-model"),
        ):
            storage_bad = SQLitePluginStorage(db_path)
            try:
                store_bad = Store(storage_bad, dim, embedding_profile=bad_profile, embedding_model=bad_model)
                with pytest.raises(EmbeddingProfileMismatchError):
                    await store_bad.initialize()
                assert await store_bad.deployment_embedding_binding() is None
                async with store_bad.engine.connect() as c:
                    cols = [
                        r[1] for r in (await c.execute(text("PRAGMA table_info(pc_knowledge_base_doc_index)"))).all()
                    ]
                    assert "lexical_version" not in cols
                    current_chunks = [
                        dict(r) for r in (await c.execute(select(chunks).order_by(chunks.c.row_id))).mappings()
                    ]
                    assert current_chunks == original_chunks
            finally:
                await storage_bad.aclose()

        # Restoring the default 512-dim Chinese profile completes upgrade, binds profile, and serves legacy index.
        storage_restore = SQLitePluginStorage(db_path)
        try:
            store_restore = Store(storage_restore, 512, embedding_profile=zh_profile, embedding_model=_ZH_MODEL)
            await store_restore.initialize()
            assert await store_restore.deployment_embedding_binding() == {
                "embedding_profile": zh_profile,
                "dimension": 512,
                "model": _ZH_MODEL,
            }
            emb_restore = _StubEmbedding(dimension=512, profile=zh_profile, model_name=_ZH_MODEL)
            kb_restore = KnowledgeBase(host, store_restore, _StubSnapshots(), emb_restore)
            for mode in ("vector", "hybrid", "fts"):
                res = await kb_restore.retrieve(
                    SimpleNamespace(scope_id=scope, body=Retrieve(query="backup snapshot", mode=mode, limit=5))
                )
                assert [hit["document"]["artifact_id"] for hit in res["hits"]] == [doc_id], mode
        finally:
            await storage_restore.aclose()

    asyncio.run(scenario())


def test_native_store_initialize_rejects_same_width_profile_conflict_without_mutating_indexes():
    executed_sql: list[str] = []
    profile_a = identity("fastembed-v1", _EN_MODEL, 384, _EN_REVISION, "test-ver", "rules")
    profile_b = identity("fastembed-v1", "BAAI/other-384-model", 384, "cafebabe", "test-ver", "rules")
    binding_row = {
        "scope_id": "__deployment__",
        "resource_kind": "deployment",
        "resource_key": "embedding",
        "value": {"embedding_profile": profile_a, "dimension": 384, "model": _EN_MODEL},
    }
    storage = _make_fake_native_storage(executed_sql, ("vector(384)", "vector(384)"), binding_row=binding_row)

    async def scenario():
        store_bad = Store(storage, 384, embedding_profile=profile_b, embedding_model="BAAI/other-384-model")
        with pytest.raises(EmbeddingProfileMismatchError, match="Embedding profile changed"):
            await store_bad.initialize()
        assert not any("ALTER TABLE kb_search" in sql for sql in executed_sql)
        assert not any("DROP INDEX" in sql for sql in executed_sql)
        assert not any("CREATE FULLTEXT INDEX" in sql for sql in executed_sql)
        assert not any("ALTER TABLE pc_knowledge_base_doc_index" in sql for sql in executed_sql)

    asyncio.run(scenario())


def test_settings_endpoints_and_ui_reflect_configured_english_model(tmp_path):
    en_profile = identity("fastembed-v1", _EN_MODEL, 384, _EN_REVISION, "test-ver", "rules")
    db_path = tmp_path / "settings-en.db"
    host = _InMemoryHost()

    async def scenario():
        storage = SQLitePluginStorage(db_path)
        try:
            store = Store(storage, 384, embedding_profile=en_profile, embedding_model=_EN_MODEL)
            await store.initialize()
            emb = _StubEmbedding(dimension=384, profile=en_profile, model_name=_EN_MODEL)
            kb = KnowledgeBase(host, store, _StubSnapshots(), emb)
            space = (await kb.default())["space_scope_id"]
            created = await kb.kb_create(
                SimpleNamespace(body=KBCreate(space_scope_id=space, title="EN Settings", idempotency_key="set-1"))
            )
            scope = created["scope_id"]
            assert created["value"]["embedding_model"] == _EN_MODEL

            listed = await kb.kb_list(SimpleNamespace(query={"space_scope_id": [space]}))
            assert len(listed["items"]) == 1
            assert listed["items"][0]["value"]["embedding_model"] == _EN_MODEL

            fetched = await kb.settings_get(SimpleNamespace(scope_id=scope))
            assert fetched["value"]["embedding_model"] == _EN_MODEL

            updated = await kb.settings_update(
                SimpleNamespace(
                    scope_id=scope,
                    body=Settings(version=fetched["version"], chunking=Chunking(max_chars=480, overlap=60)),
                )
            )
            assert updated["value"]["chunking"]["max_chars"] == 480
            assert updated["value"]["embedding_model"] == _EN_MODEL

            # Persisted scope settings row remains backwards-compatible (does not require embedding_model in DB JSON).
            raw = await store.resource(scope, "scope", "settings")
            assert raw is not None and raw["value"]["embedding_profile"] == en_profile
        finally:
            await storage.aclose()

    asyncio.run(scenario())

    settings_tsx = (_ROOT / "plugins" / "knowledge-base" / "frontend" / "src" / "pages" / "Settings.tsx").read_text(
        encoding="utf-8"
    )
    assert "BAAI/bge-small-zh-v1.5" not in settings_tsx
    assert "embedding_model" in settings_tsx

    compiled_ui = (_ROOT / "plugins" / "knowledge-base" / "ui" / "app.js").read_text(encoding="utf-8")
    assert "BAAI/bge-small-zh-v1.5" not in compiled_ui
    assert "embedding_model" in compiled_ui
