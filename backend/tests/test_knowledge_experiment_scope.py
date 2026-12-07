"""Named experiments retain their own observations across synthetic books."""
import json
from hashlib import sha256
from types import SimpleNamespace

import pytest

from modules.knowledge.edition import KnowledgeEdition
from modules.knowledge.local_provider import LocalKnowledgeProvider
from modules.knowledge.service import KnowledgeService, UploadPolicy


def make_service(tmp_path, monkeypatch, subject, other_subject, *, nested=False):
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    entries = [
        ("target", 1, subject, "初始观察：探针 K 的标记为等待，表内计数为 0。",
         "完成重新关联后，探针 K 的标记变为接收，表内计数为 5。"),
        ("other", 1, other_subject, "探针 K 在另一个实验里初始标记为接收，表内计数为 9。",
         "探针 K 在另一个实验中重新关联后仍为接收，计数为 9。"),
        ("book2", 2, "探针观察方法", "探针 K 的初始与重新关联标记、计数用于记录实验结果。",
         "各个实验的探针标记、计数不应混淆，需要分别核对初始和重新关联。"),
    ]
    if nested:
        entries.append(("guide", 1, "光学练习目录", "串联与并联的观察记录分开阅读。", "目录自身不提供实验观察。"))
    documents = []

    def write_json(path, value):
        raw = json.dumps(value, ensure_ascii=False).encode()
        path.write_bytes(raw)
        return sha256(raw).hexdigest()

    for ident, book, title, before, after in entries:
        raw = f"# {title}\n\n### PDF 第 3 页\n\n{before}\n\n### PDF 第 4 页\n\n{after}\n".encode()
        (corpus / f"{ident}.md").write_bytes(raw)
        version = sha256(raw).hexdigest()
        pages = f"{ident}.json"
        page_hash = write_json(tmp_path / pages, {"version": version, "doc_id": ident,
            "pages": [{"physical": n, "role": "instruction", "preview": False} for n in (3, 4)]})
        documents.append({"id": ident, "doc_id": ident, "path": f"{ident}.md", "book": book,
            "title": title, "sha256": version, "page_map": pages, "page_map_sha256": page_hash,
            "edition": "V1", "ingest": ident != "guide", "anchor": 1, "page_start": 3, "page_end": 4,
            "subsections": ["target", "other"] if ident == "guide" else [],
            "reading_kind": "guide" if ident == "guide" else "body"})
    legacy = write_json(tmp_path / "legacy-identity.json", [])
    manifest = write_json(tmp_path / "manifest.json", {"version": "synthetic", "documents": documents,
        "legacy_sha256": legacy, "books": [{"book": 1, "title": "光学实验手册"}, {"book": 2, "title": "材料实验手册"}]})
    write_json(tmp_path / "freeze.json", {"status": "FROZEN", "edition": "synthetic",
        "reading_manifest_sha256": manifest, "anythingllm": {"workspace": "local-edition", "documents": {}}})
    edition = KnowledgeEdition(tmp_path)
    service = KnowledgeService(LocalKnowledgeProvider(corpus, corpus_only=True), UploadPolicy([], [], 10, 10))
    monkeypatch.setattr(service, "edition", lambda: edition)
    monkeypatch.setattr("modules.knowledge.service.get_settings", lambda: SimpleNamespace(
        knowledge_top_k=4, knowledge_workspace_slug="local-edition", knowledge_workspace_id="local-edition"))
    return service, edition


@pytest.mark.asyncio
@pytest.mark.parametrize(("subject", "other"), [
    ("串联光谱探针", "并联光谱探针"),
    ("源QSTAR回声", "源QSTAR连续传输"),
])
async def test_named_experiment_preserves_both_stages_without_foreign_records(tmp_path, monkeypatch, subject, other):
    service, _ = make_service(tmp_path, monkeypatch, subject, other)
    hits = await service.search(f"看那个{subject}练习，探针 K 初始和重新关联后的标记、计数分别是什么？", top_k=4)
    assert {hit["document_id"] for hit in hits} == {"target"}
    assert {hit["page"] for hit in hits} == {3, 4}
    assert any("计数为 0" in hit["text"] for hit in hits)
    assert any("计数为 5" in hit["text"] for hit in hits)


@pytest.mark.asyncio
async def test_open_concept_and_explicit_no_experiment_keep_cross_document_search(tmp_path, monkeypatch):
    service, _ = make_service(tmp_path, monkeypatch, "串联光谱探针", "并联光谱探针")
    for query in ["探针的标记和计数是什么？", "只讲原理，不套某个实验，串联光谱探针的标记和计数怎么理解？"]:
        hits = await service.search(query, top_k=6)
        assert len({hit["document_id"] for hit in hits}) > 1


@pytest.mark.asyncio
async def test_two_named_experiments_are_not_collapsed_to_one(tmp_path, monkeypatch):
    service, _ = make_service(tmp_path, monkeypatch, "串联光谱探针", "并联光谱探针")
    hits = await service.search("比较串联光谱探针和并联光谱探针两组练习，初始与重新关联后的记录有什么区别？", top_k=6)
    assert {"target", "other"} <= {hit["document_id"] for hit in hits}


@pytest.mark.asyncio
async def test_explicit_book_and_page_remain_authoritative(tmp_path, monkeypatch):
    service, _ = make_service(tmp_path, monkeypatch, "串联光谱探针", "并联光谱探针")
    hits = await service.search("在《材料实验手册》PDF 第 3 页查串联光谱探针练习，计数是什么？", top_k=4)
    assert hits and {hit["document_id"] for hit in hits} == {"book2"}
    assert {hit["page"] for hit in hits} == {3}


@pytest.mark.asyncio
async def test_observation_words_after_lab_reference_do_not_invent_a_title_scope(tmp_path, monkeypatch):
    service, edition = make_service(tmp_path, monkeypatch, "串联光谱探针", "并联光谱探针")
    query = "我做了一个实验，想问探针观察方法，初始与重新关联的计数怎么记录？"
    assert edition.named_experiment_scope(query) is None
    assert len({hit["document_id"] for hit in await service.search(query, top_k=6)}) > 1


def test_repeated_title_in_two_books_does_not_guess_an_edition_location(tmp_path, monkeypatch):
    _, edition = make_service(tmp_path, monkeypatch, "串联光谱探针", "并联光谱探针")
    edition.documents["book2"]["title"] = "串联光谱探针"
    assert edition.named_experiment_scope("那个串联光谱探针练习，初始标记是什么？") is None


def test_comparison_with_unequal_title_lengths_is_ambiguous(tmp_path, monkeypatch):
    _, edition = make_service(tmp_path, monkeypatch, "串联光谱探针", "材料透光率")
    assert edition.named_experiment_scope("比较串联光谱探针和材料透光率两个练习的记录。") is None


def test_different_identifier_does_not_match_shared_chinese_title(tmp_path, monkeypatch):
    _, edition = make_service(tmp_path, monkeypatch, "QSTAR多级折射", "材料透光率")
    assert edition.named_experiment_scope("那个JSTAR多级折射练习，初始与重新关联的计数是什么？") is None


@pytest.mark.asyncio
async def test_http_search_honors_named_experiment_and_existing_chapter_hierarchy(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from core.dependencies import get_current_user
    from modules.ai_text import router

    service, _ = make_service(tmp_path, monkeypatch, "串联光谱探针", "并联光谱探针", nested=True)
    monkeypatch.setattr(router, "_get_knowledge_service", lambda: service)
    app = FastAPI()
    app.include_router(router.router)
    app.dependency_overrides[get_current_user] = lambda: {"user_id": 1, "role": "user"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://local-test") as client:
        selected = await client.post("/ai/knowledge/search", json={
            "question": "那个串联光谱探针练习，初始与重新关联后标记和计数各是什么？", "top_k": 6})
        assert selected.status_code == 200
        assert {hit["document_id"] for hit in selected.json()} == {"target"}
        assert {hit["page"] for hit in selected.json()} == {3, 4}
        assert any("计数为 0" in hit["content"] for hit in selected.json())
        assert any("计数为 5" in hit["content"] for hit in selected.json())

        opened = await client.post("/ai/knowledge/search", json={
            "question": "只讲原理，不套某个实验，探针的标记和计数怎么理解？", "top_k": 6})
        assert opened.status_code == 200
        assert {"target", "other", "book2"} <= {hit["document_id"] for hit in opened.json()}

        chapter = await client.post("/ai/knowledge/search", json={
            "question": "《光学练习目录》探针的初始与重新关联计数", "top_k": 6})
        assert chapter.status_code == 200
        assert {hit["document_id"] for hit in chapter.json()} == {"target", "other"}
