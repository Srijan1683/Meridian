from datetime import UTC, datetime
from uuid import uuid4

import pytest

from app.models.research import TokenBudget
from app.models.sources import SearchResponse, SearchResult, SourceType
from app.agents import tools as agent_tools
from app.db import chromadb as chromadb_db
from app.memory import embeddings, summarizer
from app.search import tavily
from app.services import research_service


@pytest.fixture
def research_state():
    return {
        "sessions": {},
        "messages": [],
        "sources": [],
        "citations": [],
        "search_queries": [],
        "short_term_memories": [],
        "long_term_memories": [],
        "memory_jobs": [],
        "completed_jobs": [],
    }


@pytest.fixture
def patch_research(monkeypatch, research_state):
    async def fake_create_session(session_id=None, title=None):
        sid = session_id or uuid4()
        row = {
            "session_id": sid,
            "title": title,
            "status": "active",
            "created_at": datetime.now(UTC),
            "updated_at": datetime.now(UTC),
            "ended_at": None,
        }
        research_state["sessions"][sid] = row
        return row

    async def fake_create_message(session_id, role, content, token_count=0):
        row = {
            "message_id": uuid4(),
            "session_id": session_id,
            "role": role.value if hasattr(role, "value") else role,
            "content": content,
            "token_count": token_count,
            "created_at": datetime.now(UTC),
        }
        research_state["messages"].append(row)
        return row

    async def fake_create_sources_for_search(session_id, sources, search_query):
        rows = []
        for source in sources:
            row = {
                "source_id": uuid4(),
                "session_id": session_id,
                "url": source.url,
                "title": source.title,
                "snippet": source.snippet,
                "source_type": source.source_type.value,
                "search_query": search_query,
                "retrieved_at": datetime.now(UTC),
                "credibility_note": None,
            }
            rows.append(row)
            research_state["sources"].append(row)
        return rows

    async def fake_create_source_citations(message_id, citations):
        rows = []
        for citation in citations:
            row = {
                "citation_id": uuid4(),
                "message_id": message_id,
                **citation,
            }
            rows.append(row)
            research_state["citations"].append(row)
        return rows

    async def fake_search_web(query, *, deep=False):
        research_state["search_queries"].append({"query": query, "deep": deep})

        if "rate limit" in query.lower():
            raise RuntimeError("Perplexity rate limit: retry later")

        index = len(research_state["search_queries"])
        return SearchResponse(
            answer=f"Finding {index} for {query}.",
            sources=[
                SearchResult(
                    title=f"Source {index}",
                    url=f"https://example.com/source-{index}",
                    snippet=f"Snippet {index} about {query}",
                    source_type=SourceType.WEB,
                )
            ],
            citations=[f"https://example.com/source-{index}"],
        )

    async def fake_synthesize_response(
        user_query,
        mode,
        search_answers,
        sources,
        long_term_context,
        short_term_context="",
    ):
        prior = ""
        if long_term_context:
            prior = " Prior research says quantum computing needs error correction."

        conflict = ""
        if "contradict" in user_query.lower():
            conflict = (
                " Sources disagree on timing; one expects near-term progress "
                "while another is cautious."
            )

        text = f"Answer to {user_query}.{prior}{conflict} Evidence comes from [1]."
        if len(sources) > 1:
            text += " Additional context is available in [2]."

        return text, TokenBudget(
            prompt_tokens=10,
            completion_tokens=20,
            total_tokens=30,
        )

    async def fake_build_long_term_context(query):
        matches = [
            memory
            for memory in research_state["long_term_memories"]
            if "quantum" in query.lower()
        ]

        if not matches:
            return "", 0

        context = "Relevant context from previous sessions:\n" + "\n".join(
            memory["summary"] for memory in matches
        )
        return context, len(matches)

    async def fake_retrieve_session_memories(
        session_id,
        query,
        limit=5,
        min_similarity=0.7,
    ):
        return [
            memory
            for memory in research_state["short_term_memories"]
            if memory["metadata"]["session_id"] == str(session_id)
        ][:limit]

    def fake_format_session_memory_context(memories):
        if not memories:
            return ""

        return "Relevant context from this session:\n" + "\n".join(
            memory["content"] for memory in memories
        )

    async def fake_store_interaction_memory(
        session_id,
        query,
        response,
        message_id=None,
        topic_tags=None,
    ):
        memory_id = str(uuid4())

        research_state["short_term_memories"].append(
            {
                "memory_id": memory_id,
                "content": f"User: {query}\n\nAssistant: {response}",
                "metadata": {
                    "session_id": str(session_id),
                    "message_id": str(message_id) if message_id else "",
                    "topic_tags": ",".join(topic_tags or []),
                    "memory_type": "short_term",
                },
                "similarity_score": 0.95,
            }
        )

        return memory_id

    monkeypatch.setattr(research_service, "create_session", fake_create_session)
    monkeypatch.setattr(research_service, "create_message", fake_create_message)
    monkeypatch.setattr(
        research_service,
        "create_sources_for_search",
        fake_create_sources_for_search,
    )
    monkeypatch.setattr(
        research_service,
        "create_source_citations",
        fake_create_source_citations,
    )
    monkeypatch.setattr(research_service, "search_web", fake_search_web)
    monkeypatch.setattr(
        research_service, "synthesize_response", fake_synthesize_response
    )
    monkeypatch.setattr(
        research_service,
        "build_long_term_context",
        fake_build_long_term_context,
    )
    monkeypatch.setattr(
        research_service,
        "retrieve_session_memories",
        fake_retrieve_session_memories,
    )
    monkeypatch.setattr(
        research_service,
        "format_session_memory_context",
        fake_format_session_memory_context,
    )
    monkeypatch.setattr(
        research_service,
        "store_interaction_memory",
        fake_store_interaction_memory,
    )

    return research_state


@pytest.fixture(autouse=True)
def forbid_unmocked_external_calls(monkeypatch):
    async def unexpected_async_call(*args, **kwargs):
        raise AssertionError("A test attempted an unmocked external API call.")

    def unexpected_sync_call(*args, **kwargs):
        raise AssertionError("A test attempted an unmocked Chroma client call.")

    # Existing OpenAI guards
    monkeypatch.setattr(
        research_service.client.chat.completions,
        "create",
        unexpected_async_call,
    )
    monkeypatch.setattr(
        embeddings.client.embeddings,
        "create",
        unexpected_async_call,
    )
    monkeypatch.setattr(
        summarizer.client.chat.completions,
        "create",
        unexpected_async_call,
    )

    # Tavily: guard both the original module and the imported alias.
    monkeypatch.setattr(tavily, "search_web", unexpected_async_call)
    monkeypatch.setattr(research_service, "search_web", unexpected_async_call)
    monkeypatch.setattr(agent_tools, "search_web", unexpected_async_call)

    # Chroma: no real local or cloud client may be created in tests.
    monkeypatch.setattr(
        chromadb_db,
        "get_chroma_client",
        unexpected_sync_call,
    )


@pytest.fixture
def fake_chroma(monkeypatch):
    class FakeCollection:
        def add(self, **kwargs):
            return None

        def query(self, **kwargs):
            return {"ids": [[]], "documents": [[]], "metadatas": [[]]}

    class FakeChromaClient:
        def get_or_create_collection(self, name, **kwargs):
            return FakeCollection()

    monkeypatch.setattr(
        chromadb_db,
        "get_chroma_client",
        lambda: FakeChromaClient(),
    )
