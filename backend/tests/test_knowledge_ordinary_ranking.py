"""Plain questions retain source explanations; no corpus-specific answer fixtures."""
import pytest

from modules.knowledge.local_provider import LocalKnowledgeProvider


@pytest.fixture
def local_documents(tmp_path):
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    documents = {
        "mechanism.md": (
            "# QSTAR 同步\n\n## QSTAR 队列复位\n\n"
            "复位会清空尚未投递的元素；复位后需要重新建立游标。"
        ),
        "exercise.md": (
            "# QSTAR 实验任务\n\n我看到任务 45 已确认。为什么这个样本现在没有收到？\n\n"
            "```text\nQSTAR sample 45 reset queue\nQSTAR sample 45 reset queue\n```"
        ),
        "other.md": "# PXNET 工作机制\n\n我看到两个任务在一边。现在已经确认为什么没有收到。",
        "address.md": "# QSTAR 输出\n\n```text\nQSTAR sample 73 address 192.0.2.73\n```",
    }
    for name, body in documents.items():
        (corpus / name).write_text(body, encoding="utf-8")
    return LocalKnowledgeProvider(corpus, tmp_path / "uploads", corpus_only=True), documents


@pytest.mark.parametrize("question", [
    "我看到 QSTAR 队列复位在样本 45 发生，现在没有收到，为什么？",
    "QSTAR 队列复位是什么？为什么我看到这个样本 45 现在已经确认，却没有收到？",
    "我看到 QSTAR 队列复位，现在没有收到样本 45，是这个任务吗？",
])
def test_plain_question_prefers_mechanism_to_repeated_narrative_and_lab_values(local_documents, question):
    provider, documents = local_documents
    hits = provider._search(question, 4)
    assert hits[0]["filename"] == "mechanism.md"
    # Ranking must not rewrite, fabricate, or concatenate source paragraphs.
    assert all(hit["text"] == documents[hit["filename"]] for hit in hits)


@pytest.mark.parametrize(("question", "expected"), [
    ("QSTAR 配置命令 sample 45", "exercise.md"),
    ("QSTAR 输出中 sample 73", "address.md"),
    ("QSTAR 192.0.2.73", "address.md"),
    ("QSTAR 实验任务", "exercise.md"),
    ("QSTAR sample 45 怎么计算？", "exercise.md"),
])
def test_command_address_and_exercise_lookups_remain_literal(local_documents, question, expected):
    provider, _ = local_documents
    assert provider._search(question, 1)[0]["filename"] == expected


def test_negative_command_preference_keeps_explanatory_ranking(local_documents):
    provider, _ = local_documents
    question = "QSTAR 队列复位是什么？我看到样本 45 现在已确认却没有收到，不要配置命令。"
    assert provider._search(question, 1)[0]["filename"] == "mechanism.md"
