"""Source-local subject anchors: synthetic mechanisms, no textbook answers."""
import pytest
from hashlib import sha256

from modules.knowledge.local_provider import LocalKnowledgeProvider


def provider_for(tmp_path, heading, body):
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    distractors = {
        "background.md": "# QFLOW 系统介绍\n\n## 设备任务与标记\n\n"
        "QFLOW 设备任务的标记和记录都由入口处理。设备入口把任务记录与标记返回到设备，"
        "管理员通过页面查看设备任务的当前记录以及标记。",
        "another.md": "# QFLOW 设备\n\n## 记录管理\n\n"
        "QFLOW 设备通过管理入口处理任务记录。设备任务的标记、记录和页面相互关联。",
    }
    for filename, text in {**distractors, "evidence.md": f"# 技术说明\n\n## {heading}\n\n{body}"}.items():
        (corpus / filename).write_text(text, encoding="utf8")
    return LocalKnowledgeProvider(corpus, corpus_only=True)


@pytest.mark.parametrize(("heading", "body", "query"), [
    ("纤维回收的方式",
     "| 方式 | 说明 |\n| --- | --- |\n"
     "| 并行 | 是一种由设备主动交接材料的方法，接收方负责留存交接凭据，"
     "此项操作与外观检查分别完成。 |",
     "QFLOW 设备上的纤维回收要怎样处理？检查了任务标记之后，设备就能拿到回收记录吗？"),
    ("源QFLOW处理流程示例",
     "背景说明：先完成材料筛选，依次经过清洗、包装、登记、复核和搬运阶段。\n\n"
     "设备将输入材料交给独立通道，保留交接映射；当材料返回时，通过交接映射找到原来的位置。",
     "设备在处理源 QFLOW，我想分清发出去和返回来的任务。两段任务各改哪个标记？设备怎么还给最初的记录？"),
])
def test_literal_leaf_subject_keeps_coherent_source_passage(tmp_path, heading, body, query):
    provider = provider_for(tmp_path, heading, body)
    hit = provider._search(query, 1)[0]
    assert hit["filename"] == "evidence.md"
    assert body in hit["text"]


@pytest.mark.parametrize(("heading", "body", "query"), [
    ("纤维回收场景中异常入口和设备调度之间的问题", "设备通过材料接收流程来执行任务，并保留独立的交接记录。" * 3,
     "QFLOW 设备的纤维回收是什么？任务标记和记录由谁处理？"),
    ("纤维回收的方式", "这里介绍海洋生物的迁移与栖息环境，内容涉及潮汐、季节与不同海域的自然景观。" * 2,
     "QFLOW 设备的纤维回收是什么？任务标记和记录由谁处理？"),
    ("纤维回收学习目标", "设备通过学习目标介绍任务记录和标记的使用，并列出全部考核要求。" * 3,
     "QFLOW 设备的纤维回收是什么？任务标记和记录由谁处理？"),
    ("纤维回收的方式", "```text\n设备通过任务记录定位材料的标记，任务已经完成。\n```",
     "QFLOW 设备的纤维回收是什么？任务标记和记录由谁处理？"),
])
def test_unrelated_long_outline_or_code_heading_does_not_override(tmp_path, heading, body, query):
    provider = provider_for(tmp_path, heading, body)
    assert provider._search(query, 1)[0]["filename"] != "evidence.md"


def test_parent_chapter_is_not_the_subject_of_each_leaf(tmp_path):
    provider = provider_for(tmp_path, "纤维回收\n\n### 背景介绍", "设备通过材料接收流程来执行任务，并保留独立的交接记录。" * 3)
    assert provider._search("QFLOW 设备的纤维回收是什么？任务标记和记录由谁处理？", 1)[0]["filename"] != "evidence.md"


@pytest.mark.parametrize("query", [
    "QFLOW 设备的纤维回收怎么配？任务标记和记录由谁处理？",
    "《QFLOW》设备的纤维回收是什么？任务标记和记录由谁处理？",
    'QFLOW 设备的“纤维回收”原文是什么？任务标记和记录由谁处理？',
])
def test_commands_and_literal_source_requests_keep_original_order(tmp_path, query):
    provider = provider_for(tmp_path, "纤维回收的方式", "设备通过材料接收流程来执行任务，并保留独立的交接记录。" * 3)
    assert provider._search(query, 1)[0]["filename"] != "evidence.md"


def test_multiple_leaf_subjects_do_not_silently_select_one(tmp_path, monkeypatch):
    provider = provider_for(tmp_path, "纤维回收的方式", "设备通过材料接收流程来执行任务，并保留独立的交接记录。" * 3)
    (provider.corpus_dir / "second.md").write_text(
        "# 材料交接的方式\n\n设备通过分组通道处理材料，每组单独登记任务并保存交接记录，经过校验后才能移交。", encoding="utf8")
    query = "QFLOW 设备的纤维回收和材料交接有什么区别？任务标记和记录由谁处理？"
    actual = provider._search(query, 4)
    monkeypatch.setattr(provider, "_heading_passage_rank", lambda ranked, *_: ranked)
    assert actual == provider._search(query, 4)


@pytest.mark.asyncio
async def test_frozen_pages_never_use_bundled_heading_promotion(tmp_path, monkeypatch):
    text = "# 冻结材料\n\n### PDF 第 7 页\n\n#### 纤维回收的方式\n\n设备通过单独记录处理纤维回收，材料交接后必须独立验证。"
    path = tmp_path / "frozen.md"
    path.write_text(text, encoding="utf8")
    provider = LocalKnowledgeProvider(tmp_path, corpus_only=True, frozen_documents={path.name: {
        "path": path.name, "id": "frozen", "book": 1, "title": "冻结材料", "sha256": sha256(path.read_bytes()).hexdigest(),
    }})

    def unexpected(*args):
        raise AssertionError("Bundled heading promotion must not reorder frozen pages")

    monkeypatch.setattr(provider, "_heading_passage_rank", unexpected)
    available, hits = await provider.search_pages("纤维回收的方式是什么，设备记录能证明什么？", 2)
    assert available and hits[0]["page"] == 7
