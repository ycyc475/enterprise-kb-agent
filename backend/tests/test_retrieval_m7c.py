"""M7c tests: BM25 tokenizer, semantic chunking, pg_search BM25 + Rerank hybrid retrieval."""

import math
import uuid

from sqlalchemy import select

from app.models import DocumentChunk, User
from app.services.documents import hit_out, tokens, visible_chunks
from app.services.parsing import parse
from app.services.providers.rerank import RerankProvider
from app.services.retrieval import hybrid_search, tokenize_for_bm25
from app.services.retrieval.hybrid import _bm25_recall
from tests.conftest import login
from tests.test_m2 import FakeEmbedder, process, upload


class StubRerankProvider(RerankProvider):
    def __init__(self, target_keyword: str):
        self.target_keyword = target_keyword
        self.calls = 0

    async def rerank(self, query, documents, *, top_n, actor_id=None, run_id=None):
        self.calls += 1
        scored = [
            (idx, 0.99 if self.target_keyword in doc else 0.1 + 0.01 * (len(documents) - idx))
            for idx, doc in enumerate(documents)
        ]
        scored.sort(key=lambda pair: pair[1], reverse=True)
        return scored[:top_n]


def test_bm25_tokenizer_filters_stopwords_and_preserves_domain_terms():
    out = tokenize_for_bm25("请问关于S1职级在北京的差旅补贴和业务招待标准是多少？")
    words = out.split()
    assert "的" not in words
    assert "关于" not in words
    assert "请问" not in words
    assert "s1" in words
    assert "差旅补贴" in words or ("差旅" in words and "补贴" in words)
    assert "业务招待" in words or ("业务" in words and "招待" in words)


def test_semantic_chunking_splits_on_sentence_boundaries_and_sets_parent_content(test_settings):
    sentences = [f"第{i}条：这是差旅费用住宿与报销管理的详细规定条款内容。" for i in range(1, 45)]
    md = ("# 差旅制度\n\n" + "".join(sentences)).encode("utf-8")
    parts, total = parse(md, "md", test_settings)
    assert total > 600
    assert len(parts) >= 2
    assert parts[0].content.endswith("。")
    assert parts[0].parent_content is not None
    assert len(parts[0].parent_content) <= 1500
    assert parts[0].content in parts[0].parent_content


def test_bm25_title_boost_and_rerank_integration(client, records):
    client.app.state.embedder = FakeEmbedder()
    admin = login(client)
    doc_a = upload(
        client,
        records,
        admin,
        title="一般行政公告",
        content=b"# \xe5\x85\xac\xe5\x91\x8a\n\n\xe6\x9c\xac\xe5\x85\xac\xe5\x91\x8a\xe4\xbb\x85\xe9\xa1\xba\xe4\xbe\xbf\xe6\x8f\x90\xe5\x8f\x8a\xe4\xb8\x80\xe6\xac\xa1\xe5\x9f\xb9\xe8\xae\xad\xe6\x8a\xa5\xe9\x94\x80\xe4\xba\x8b\xe9\xa1\xb9\xe3\x80\x82\n",
    )
    doc_b = upload(
        client,
        records,
        admin,
        title="培训报销制度规范",
        content=b"# \xe5\x9f\xb9\xe8\xae\xad\xe6\x8a\xa5\xe9\x94\x80\xe6\xa0\x87\xe5\x87\x86\n\n\xe5\x9f\xb9\xe8\xae\xad\xe6\x8a\xa5\xe9\x94\x80\xe6\xaf\x8f\xe4\xba\xba\xe6\xaf\x8f\xe6\xac\xa1\xe4\xb8\x8a\xe9\x99\x902000\xe5\x85\x83\xef\xbc\x8c\xe6\x8c\x8980%\xe6\xaf\x94\xe4\xbe\x8b\xe6\xa0\xb8\xe7\xae\x97\xe3\x80\x82\n",
    )
    process(client, doc_a)
    process(client, doc_b)

    async def exercise():
        async with client.app.state.sessions() as db:
            chunks = (await db.scalars(select(DocumentChunk))).all()
            assert len(chunks) >= 2
            assert any("培训" in c.bm25_title_heading for c in chunks)
            assert all(c.bm25_body for c in chunks)

            alice = await db.scalar(select(User).where(User.username == "alice"))
            kb_ids = [uuid.UUID(records["common"])]
            base = visible_chunks(alice, kb_ids, client.app.state.settings)
            query = "培训报销上限标准"
            vec = (await client.app.state.embedder.embed([query]))[0]

            # BM25 branch alone must rank title+heading match strictly #1 via 2.0x boost.
            bm25_only = await _bm25_recall(db, base, query, limit=20)
            assert len(bm25_only) == 2
            assert bm25_only[0][2].title == "培训报销制度规范"

            bm25_items = await hybrid_search(
                client.app,
                db,
                base,
                query,
                vec,
                hit_out,
                tokens,
                actor_id=alice.id,
                mode="bm25",
            )
            assert len(bm25_items) == 2
            assert all("keyword" in item["branches"] for item in bm25_items)

            stub = StubRerankProvider("2000元")
            client.app.state.rerank_provider = stub
            rerank_items = await hybrid_search(
                client.app,
                db,
                base,
                query,
                vec,
                hit_out,
                tokens,
                actor_id=alice.id,
                mode="bm25_rerank",
            )
            assert stub.calls == 1
            assert rerank_items[0]["title"] == "培训报销制度规范"
            assert math.isclose(rerank_items[0]["rerank_score"], 0.99)

    client.portal.call(exercise)


def test_parent_content_exposed_in_search_and_evidence_window_while_quotes_stay_strict(
    client, records
):
    import pytest

    from app.chat_protocol import Answer, Quote
    from app.core.errors import ApiError
    from app.services.agent.execution import Execution
    from app.services.chat_sources import canonicalize, evidence_window

    client.app.state.embedder = FakeEmbedder()
    admin = login(client)
    sentences = [f"第{i}条：关于企业差旅住宿审批与票据管理的详细条款说明。" for i in range(1, 35)]
    md = ("# 差旅综合规范\n\n" + "".join(sentences)).encode("utf-8")
    doc = upload(client, records, admin, title="差旅综合规范", content=md)
    process(client, doc)

    alice = login(client, "alice")
    resp = client.post(
        "/api/v1/search",
        headers=alice,
        json={"query": "差旅住宿审批", "kb_ids": [records["common"]]},
    )
    assert resp.status_code == 200
    items = resp.json()["data"]["items"]
    assert items
    target = next(i for i in items if i["parent_content"] and i["parent_content"] != i["content"])
    assert target["content"] in target["parent_content"]

    execution = Execution(client.app, uuid.uuid4())
    execution.seen = {target["chunk_id"]: target}
    execution.evidence_order = [target["chunk_id"]]
    window = evidence_window(execution)
    assert window[0]["chunk_id"] == "E1"
    assert "parent_context" in window[0]

    # Quote outside child chunk content (even if inside parent_content) must still be rejected.
    parent_only_part = target["parent_content"].replace(target["content"], "")[:20]
    assert parent_only_part and parent_only_part not in target["content"]
    bad_answer = Answer(
        status="answered",
        basis="documents",
        answer="测试引用校验",
        citations=[Quote(chunk_id="E1", quote=parent_only_part)],
        missing_fields=[],
    )
    with pytest.raises(ApiError) as exc:
        canonicalize(execution, bad_answer)
    assert exc.value.code == "INVALID_CITATION"


def test_bm25_sqlalchemy_error_falls_back_to_tsvector(client, records, monkeypatch):
    from sqlalchemy.exc import OperationalError

    from app.services.retrieval import hybrid as hybrid_mod

    client.app.state.embedder = FakeEmbedder()
    admin = login(client)
    doc = upload(
        client,
        records,
        admin,
        title="降级检索测试制度",
        content=b"# \xe5\xb7\xae\xe6\x97\x85\xe8\xa1\xa5\xe8\xb4\xb4\n\n\xe6\xaf\x8f\xe6\x97\xa5\xe5\xb7\xae\xe6\x97\x85\xe8\xa1\xa5\xe8\xb4\xb4\xe4\xb8\xba80\xe5\x85\x83\xe3\x80\x82\n",
    )
    process(client, doc)

    async def broken_bm25(*args, **kwargs):
        raise OperationalError("SELECT bm25", {}, Exception("pg_search unavailable"))

    monkeypatch.setattr(hybrid_mod, "_bm25_recall", broken_bm25)

    async def exercise():
        async with client.app.state.sessions() as db:
            alice = await db.scalar(select(User).where(User.username == "alice"))
            kb_ids = [uuid.UUID(records["common"])]
            base = visible_chunks(alice, kb_ids, client.app.state.settings)
            query = "每日差旅补贴"
            vec = (await client.app.state.embedder.embed([query]))[0]
            items = await hybrid_search(
                client.app,
                db,
                base,
                query,
                vec,
                hit_out,
                tokens,
                actor_id=alice.id,
                mode="bm25",
            )
            assert items
            assert any("80元" in item["content"] for item in items)
            assert any("keyword" in item["branches"] for item in items)

    client.portal.call(exercise)


