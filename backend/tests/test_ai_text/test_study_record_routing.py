"""Authored observations and current device requests have different evidence owners."""
import pytest

from modules.ai_text.skills import select_skill


@pytest.mark.parametrize(("route", "question"), [
    ("/knowledge", "地址代理那组，R7 开始只记住网关，后来学到了 R8 的地址。这个条目对应谁的标记，哪台的回显能说明？"),
    ("/dashboard", "还是那本分组交换实验，S7 的两组终端分别接在哪个口？书上真正测过哪些方向，我的记录该怎么写？"),
    ("/knowledge", "选举那次 R7 改了优先级。两次接口表的标记怎么变，第二列是否也变了？别把前面查看邻居的结果当这次结论。"),
    ("/dashboard", "优先级练习里，R7 两个步骤的数值方向不同，怎么分清哪组字段代表哪个步骤？"),
    ("/knowledge", "重传那一页说 R7 已收到，可前面的 R8 表里没有。能把两条写成同一时刻吗，哪些事实需要分别保留？"),
])
def test_interpreting_an_authored_record_uses_sources_without_device_tools(route, question):
    skill = select_skill(question, route=route)
    assert skill.id == "knowledge_answer"
    assert skill.needs_knowledge
    assert skill.tools == []


@pytest.mark.parametrize("question", [
    "R7 当前接口是什么状态？",
    "请读取 R7 的接口状态，再对照书上的练习解释。",
    "练习里两个步骤不同。现在查询 R7 的邻居表。",
    "我刚做的实验里 R7 开始正常，后来没有收到，核对接口回显。",
    "现场那次 R7 开始正常，后来没有收到，哪台的回显能说明？",
    "我的设备 R7 在那组实验里刚采到计数 9，两次表怎么比较？",
])
def test_knowledge_page_does_not_turn_current_or_owned_observations_into_textbook_evidence(question):
    skill = select_skill(question, route="/knowledge")
    assert skill.id == "live_evidence"
    assert "run_display_command" in skill.tools


def test_unbound_retrospective_reference_outside_knowledge_page_keeps_existing_live_route():
    skill = select_skill("地址代理那组，R7 开始正常后来变了，回显能说明什么？", route="/devices")
    assert skill.id == "live_evidence"


def test_supplied_and_verified_records_remain_authoritative():
    question = "只根据我贴的记录：练习里 R7 开始正常后来变了。能说明什么？不要查教材或设备。"
    provided = select_skill(question, route="/knowledge")
    assert provided.id == "troubleshooting" and not provided.needs_knowledge and not provided.tools
    saved = select_skill("只解释这份已保存观察，练习里 R7 两次接口表怎么变？不要再读取。",
                         route="/knowledge", saved_observation=True)
    assert saved.id == "live_evidence" and not saved.needs_knowledge and not saved.tools


def test_active_training_session_does_not_fall_back_to_an_unbound_book_record():
    skill = select_skill("这个实验的下一步，R7 两次表有什么不同？", route="/training", lab_steps=[{"title": "观察"}])
    assert skill.id == "lab_coach"


def test_previous_device_request_is_not_rebound_to_a_book_by_switching_pages():
    history = [{"role": "user", "content": "请读取 R7 的接口状态。"},
               {"role": "assistant", "content": "读取结果未核验。"}]
    skill = select_skill("那次 R7 开始正常后来变了，回显对应什么？", route="/knowledge", history=history)
    assert skill.id == "live_evidence"
