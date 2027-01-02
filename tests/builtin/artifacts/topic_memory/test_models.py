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

import pytest
from pydantic import ValidationError

from powercontext.builtin.artifacts.search import analyze_text
from powercontext.builtin.artifacts.topic_memory import (
    MAX_TOPIC_MEMORY_CHANNEL_CANDIDATES,
    MAX_TOPIC_MEMORY_QUERY_LENGTH,
    TopicMemory,
    TopicMemoryChunk,
    TopicMemoryContent,
    TopicMemoryDraft,
    TopicMemoryProjection,
    TopicMemorySearchRequest,
)


def test_topic_memory_content_preserves_progressively_disclosed_sections() -> None:
    content = TopicMemoryContent(
        title="Supervisor recovery",
        summary="Leases fence stale workers.",
        detail="# Recovery\nRetry pending windows.",
    )

    assert content.model_dump() == {
        "title": "Supervisor recovery",
        "summary": "Leases fence stale workers.",
        "detail": "# Recovery\nRetry pending windows.",
    }


@pytest.mark.parametrize("field", ["title", "summary", "detail"])
def test_topic_memory_content_rejects_blank_sections(field: str) -> None:
    payload = {
        "title": "Supervisor recovery",
        "summary": "Leases fence stale workers.",
        "detail": "Full detail.",
    }
    payload[field] = "\n\t"

    with pytest.raises(ValidationError):
        TopicMemoryContent.model_validate(payload)


def test_topic_memory_types_use_the_topic_memory_family() -> None:
    content = TopicMemoryContent(title="Title", summary="Summary", detail="Detail")

    assert TopicMemory(artifact_id="topic-1", revision=1, content=content).as_ref().family == "topic-memory"
    assert TopicMemoryDraft(content=content).family == "topic-memory"


def test_topic_memory_search_request_enforces_query_and_internal_candidate_bounds() -> None:
    with pytest.raises(ValidationError):
        TopicMemorySearchRequest(
            query="x" * (MAX_TOPIC_MEMORY_QUERY_LENGTH + 1),
            candidate_limit=1,
            mode="fts",
        )
    with pytest.raises(ValidationError):
        TopicMemorySearchRequest(
            query="bounded",
            candidate_limit=MAX_TOPIC_MEMORY_CHANNEL_CANDIDATES + 1,
            mode="fts",
        )


def test_topic_memory_projection_chunk_searchable_texts_recomputes_on_copy_and_mutation() -> None:
    detail_v1 = "Alpha cedar detail."
    proj_v1 = TopicMemoryProjection(
        content=TopicMemoryContent(title="Alpha", summary="Summary", detail=detail_v1),
        chunks=(TopicMemoryChunk(ordinal=0, start_offset=0, end_offset=len(detail_v1), text=detail_v1),),
        topic_searchable_text=analyze_text("Alpha\nSummary"),
    )
    texts_v1 = proj_v1.chunk_searchable_texts()
    assert texts_v1 is proj_v1.chunk_searchable_texts()
    assert texts_v1 == (analyze_text(detail_v1),)

    detail_v2 = "Orchid quartz replacement."
    proj_v2 = proj_v1.model_copy(
        update={
            "content": TopicMemoryContent(title="Alpha", summary="Summary", detail=detail_v2),
            "chunks": (TopicMemoryChunk(ordinal=0, start_offset=0, end_offset=len(detail_v2), text=detail_v2),),
        }
    )
    assert proj_v2.chunk_searchable_texts() == (analyze_text(detail_v2),)
    assert proj_v1.chunk_searchable_texts() == (analyze_text(detail_v1),)

    part_a = "First chunk text."
    part_b = "Second chunk text."
    detail_v3 = f"{part_a}\n\n{part_b}"
    start_b = detail_v3.index(part_b)
    proj_v3 = proj_v1.model_copy(
        update={
            "content": TopicMemoryContent(title="Alpha", summary="Summary", detail=detail_v3),
            "chunks": (
                TopicMemoryChunk(ordinal=0, start_offset=0, end_offset=len(part_a), text=part_a),
                TopicMemoryChunk(ordinal=1, start_offset=start_b, end_offset=start_b + len(part_b), text=part_b),
            ),
        }
    )
    texts_v3 = proj_v3.chunk_searchable_texts()
    assert len(texts_v3) == len(proj_v3.chunks) == 2
    assert texts_v3 == (analyze_text(part_a), analyze_text(part_b))
    assert list(zip(proj_v3.chunks, texts_v3, strict=True))

    proj_v2.chunks[0].text = "Mutated in place."
    assert proj_v2.chunk_searchable_texts() == (analyze_text("Mutated in place."),)
