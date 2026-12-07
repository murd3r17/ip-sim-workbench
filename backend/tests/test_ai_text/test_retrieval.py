import pytest
from modules.ai_text.retrieval import rerank, protocol_context


def test_local_query_expansion_uses_only_named_protocol_and_whole_acronyms():
    from modules.ai_text.retrieval import expand_query, secondary_local_query

    assert "ExStart" not in expand_query("聚合接口的状态能说明什么？")
    assert "ExStart" in expand_query("OSPF 邻居状态怎么变化？")
    assert "SSH Telnet" not in expand_query("如何看 sshd 的运行状态？")
    question = "一边是 P2P，一边是 Broadcast，OSPF 能建邻接吗？"
    assert secondary_local_query(question, expand_query(question)) == expand_query(question)
    assert not secondary_local_query("OSPF 是什么，OSPF 有什么用？", "OSPF LSA")


def test_original_and_expanded_preserve_distinct_passages_without_padding():
    from modules.ai_text.retrieval import merge_local_passages

    def source(doc, text, score):
        return {"document_id": doc, "text": text, "score": score}

    field = source("A", "两端端口的 Selected 字段和 LACP 协商", 1)
    mechanism = source("A", "链路聚合模式和成员协商", 1)
    example = source("B", "本实验的 Selected 成员", .6)
    question = "LACP 的 Selected 字段说明什么？"
    hits = merge_local_passages([field, example], [mechanism, dict(field)], question, 2)
    assert hits == [field, mechanism]
    assert merge_local_passages([], [field], question, 6) == [field]
    assert merge_local_passages([], [], question, 6) == []


def test_separate_technical_question_keeps_its_own_terms():
    from modules.ai_text.retrieval import secondary_local_query

    question = "上游启用了 XLink。YPath 的计数怎么判读？随后还有 ZSync 的状态。"
    assert secondary_local_query(question, question) == "YPath 的计数怎么判读"
    question = "XLink 和 YPath 有何区别？"
    assert not secondary_local_query(question, question)
    assert not secondary_local_query("XLink 和 YPath。怎么查《ZSync 实验手册》？", "其他")


def test_followup_condition_requires_a_complete_source_sentence():
    from modules.ai_text.retrieval import merge_local_passages

    def hit(text, score):
        return {"document_id": text[:3], "text": text, "score": score}

    primary = hit("YPath 标志说明来源。", 1)
    loose = hit("YPath 还有其他模式。不同接口缺省隔离。", .75)
    absent = hit("其他默认接口与 YPath 边界有关。", .5)
    condition = hit("不同接口缺省不共享 YPath 标志。", .12)
    question = "YPath 标志有什么作用？在不同接口上默认共享 YPath 吗？"
    sources = merge_local_passages([primary, loose, absent, condition], [loose, absent], question, 2)
    assert sources == [primary, condition]
    assert merge_local_passages([primary, loose, absent], [loose], question, 2) == [primary, loose]

def test_rerank_prefers_lexical_overlap():
    hits = [
        {"filename": "a", "score": 0.9, "content": "无关的云安全内容"},
        {"filename": "b", "score": 0.5, "content": "VRRP Master 通告间隔与切换"},
    ]
    out = rerank(hits, "VRRP Master 通告间隔", 2)
    assert out[0]["filename"] == "b"

def test_rerank_empty_returns_empty():
    assert rerank([], "x", 5) == []
    assert rerank(None, "x", 5) == []

def test_rerank_limits_topk():
    hits = [{"filename": str(i), "score": 1 - i / 10, "content": "x"} for i in range(5)]
    assert len(rerank(hits, "x", 3)) == 3


def test_same_state_name_is_not_evidence_for_another_protocol():
    bfd = {"score": 1, "content": "# BFD 会话\n\nDown 表示会话尚未建立。"}
    ospf = {"score": .8, "content": "# OSPF 邻居\n\nDown：尚未收到邻居信息。"}
    assert rerank([bfd, ospf], "OSPF Down 状态", 5) == [ospf]
    assert protocol_context([bfd, ospf], "BFD Down 状态") == [bfd]
    assert protocol_context([bfd], "OSPF Down 状态") == []


def test_generic_comparison_and_cross_protocol_material_are_retained():
    generic = {"content": "# 网络故障\n\n只有协议信息不能确定物理故障。"}
    cross = {"content": "# BFD\n\nBFD 可以配合 OSPF 检测故障。"}
    bfd = {"content": "# BFD\n\nDown 与 Init。"}
    hits = [generic, cross, bfd]
    assert protocol_context(hits, "状态是什么意思") == hits
    assert protocol_context(hits, "比较 OSPF 和 BFD 的 Down") == hits
    assert protocol_context(hits, "OSPF Down") == [generic, cross]
    # Expansion's incidental vocabulary must not change the user's scope.
    assert len(rerank(hits, "状态 OSPF", 5, original_query="状态")) == 3


def test_protocol_families_and_fences_do_not_create_false_heading_context():
    stp = {"content": "# STP\n\n生成树基本原理。"}
    assert protocol_context([stp], "MSTP 原理") == [stp]
    cli = {"content": "```cli\n# BFD\nreturn\n```\n\n一般性说明。"}
    assert protocol_context([cli], "OSPF 原理") == [cli]
    assert protocol_context([{"text": "# OSPFv3\n\nIPv6"}], "OSPFv2")
    assert protocol_context([{"text": "# IS-IS\n\n链路状态"}], "ISIS")
