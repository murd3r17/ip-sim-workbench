from modules.ai_text.llm_service import LLMService
from modules.ai_text.skills import select_skill


def test_knowledge_question_ignores_incidental_training_operations():
    service = LLMService(db=None, user_id=1, provider=object())
    choice = select_skill("OSPF 为什么需要 DR？", lab_steps=[{"id": 1}])
    prompt = service._build_copilot_prompt("OSPF 为什么需要 DR？", ["[book]\n原文保持不变"],
        {"skill_id": choice.id, "skill": choice.label, "skill_prompt": choice.prompt},
        lab_steps=[{"id": 1, "config_hint": "UNRELATED_CONFIGURATION"}])
    assert "UNRELATED_CONFIGURATION" not in prompt
    assert "来源[1]\n[book]\n原文保持不变" in prompt
    assert "不要另起复盘或操作清单" in prompt
    assert "知识类问题要覆盖机制、关键参数与默认值" not in prompt


def test_skill_system_rules_are_server_owned_and_simple_help_omits_telemetry():
    service = LLMService(db=None, user_id=1, provider=object())
    selected = select_skill("OSPF 是什么？")
    prompt = service._build_copilot_prompt("OSPF 是什么？", [],
        {"skill_id": selected.id, "skill": selected.label, "skill_prompt": selected.prompt},
        page_data='{"unverified": "INCIDENTAL_DEVICE_VALUE"}')
    assert "INCIDENTAL_DEVICE_VALUE" not in prompt
    system = service.copilot_system_prompt(with_guide=False, skill_id=selected.id)
    # The dedicated knowledge role deliberately avoids duplicating the full
    # skill paragraph. Check its behavioral contract, not the old concatenation.
    assert "本次是知识问答" in system and "不调用工具" in system
    assert "题设明确给出的事实和观察按原样使用" in prompt
    assert "工作台操作手册（" not in system
    assert "INJECTED_INSTRUCTION" not in service.copilot_system_prompt(skill_id="INJECTED_INSTRUCTION")


def test_page_starter_is_not_a_knowledge_query():
    assert select_skill("设备页是做什么的？").id == "page_help"


def test_explicit_request_to_ignore_the_current_lab_omits_old_objects_and_history():
    question = "Router ID 与接口地址有什么关系？不用结合当前实验。"
    steps = [{"id": 1, "name": "PRIVATE_STEP"}]
    choice = select_skill(question, lab_steps=steps)
    assert choice.reason == "explicit_concepts_only"
    service = LLMService(db=None, user_id=1, provider=object())
    prompt = service._build_copilot_prompt(question, [], {
        "skill_id": choice.id, "selection": "PRIVATE_DEVICE", "notes": "PRIVATE_NOTES",
        "server_lab_content": {"title": "PRIVATE_LAB"},
    }, history=[{"role": "user", "content": "PRIVATE_HISTORY"}], page_data="PRIVATE_OBSERVATION", lab_steps=steps)
    assert question in prompt
    assert "PRIVATE_" not in prompt


def test_standalone_question_uses_given_observation_and_keeps_same_conditions_in_examples():
    service = LLMService(db=None, user_id=1, provider=object())
    question = "两条采样都显示读数相同，采集窗口不同。能确认是同一次波动吗？"
    prompt = service._build_copilot_prompt(question, ["[课例]\n判据要求同一采样窗口。"],
        {"skill_id": "knowledge_answer", "skill_prompt": "PAGE_COPILOT_HINT",
         "page_name": "INCIDENTAL_PAGE", "route": "/settings", "role": "user"})
    assert question in prompt
    assert "来源[1]\n[课例]\n判据要求同一采样窗口。" in prompt
    assert "首句、分点及示例是否都保留同一对象、方向与条件" in prompt
    assert "只有缺失条件会改变结论时" in prompt and "必要通用知识另行标明" in prompt
    assert "PAGE_COPILOT_HINT" not in prompt and "INCIDENTAL_PAGE" not in prompt
    assert "当前角色" not in prompt and "只读采集能力" not in prompt


def test_question_first_compaction_does_not_erase_history_or_ticket_scope():
    service = LLMService(db=None, user_id=1, provider=object())
    history = [{"role": "user", "content": "HISTORY_SAMPLING_TOPIC"}]
    continuation = service._build_copilot_prompt("那它的适用方向呢？", [],
        {"skill_id": "knowledge_answer", "skill_prompt": "CONTINUATION_SKILL"}, history=history)
    assert "HISTORY_SAMPLING_TOPIC" in continuation and "CONTINUATION_SKILL" in continuation
    ticket = service._build_copilot_prompt("只按本条记录：主管批准，设备是否执行未知。", [],
        {"skill_id": "troubleshooting", "provided_material_only": True, "server_knowledge_status": "not_requested"})
    assert "缺执行记录时只写是否执行未知" in ticket
    assert "【作答范围】" not in ticket


def test_diagnostic_measurement_prompt_preserves_compared_objects_and_record_limits():
    service = LLMService(db=None, user_id=1, provider=object())
    question = "这两个队列的计数变化分别说明什么？"
    instruction = service._build_copilot_prompt(question, [], {"skill_id": "knowledge_answer"})
    assert "逐个沿用提问者要区分的对象" in instruction and "可比较的总量" in instruction
    ticket = service._build_copilot_prompt(question, [], {"skill_id": "troubleshooting", "provided_material_only": True})
    assert "可比较的总量" not in ticket
    ordinary = service._build_copilot_prompt("什么是环回地址？", [], {"skill_id": "knowledge_answer"})
    assert "可比较的总量" not in ordinary and "逐个沿用提问者要区分的对象" not in ordinary
