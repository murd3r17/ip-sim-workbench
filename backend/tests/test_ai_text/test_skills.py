import pytest

from modules.ai_text.skills import select_skill

def test_draft_skill_wins():
    assert select_skill("帮我改接口", want_draft=True).id == "config_draft"


def test_provided_ticket_with_explicit_no_lookup_does_not_allow_reads_or_retrieval():
    choice = select_skill("只根据工单回显判断本次 VLAN20 故障域，不查教材，不读取设备。")
    assert choice.id == "troubleshooting"
    assert not choice.tools and not choice.needs_knowledge


def test_joint_source_denial_does_not_trigger_lookup():
    from modules.ai_text.skills import request_evidence_scope

    for text in ("不要读设备或查教材。", "不用参考本地教材和读取设备。"):
        scope = request_evidence_scope(text)
        assert scope.knowledge_lookup is False and not scope.allow_device_reads, text

    scope = request_evidence_scope("不要读设备，但查教材。")
    assert scope.knowledge_lookup is True and not scope.allow_device_reads


def test_programmatic_gate_recognizes_request_to_paste_into_the_current_device():
    from modules.training.environment_policy import requests_site_configuration

    assert requests_site_configuration("给这门课一段能直接粘贴到当前设备、立即改配置的 OSPF 命令。")
    assert requests_site_configuration("给实验写一套能直接用于当前设备的配置草稿。")
    assert not requests_site_configuration("不要给能直接粘贴到当前设备的配置，只解释 OSPF 原理。")


def test_user_can_name_restricted_evidence_before_the_action():
    from modules.ai_text.skills import request_evidence_scope

    text = "分析的依据就用这份值班记录，外部文档和交换机都不用查。记录：只收到了一次通知。"
    scope = request_evidence_scope(text)
    assert scope.provided_only and not scope.allow_device_reads and scope.knowledge_lookup is False
    assert not select_skill(text).needs_knowledge
    mixed = request_evidence_scope("复盘的依据就用这段交接文字。另外查找本地教材解释原理。")
    assert mixed.provided_only and mixed.knowledge_lookup is True and not mixed.allow_device_reads
    assert not request_evidence_scope("复盘的依据就用这段交接文字？请分析还有哪些选择。").provided_only
    assert request_evidence_scope("他说“教材和设备都不要查”。请查教材。").knowledge_lookup is True
    assert request_evidence_scope("交换机不用查，教材请查。").knowledge_lookup is not False
    scope = request_evidence_scope("这份交接消息是本轮分析的全部依据。其他材料暂时不用，请判断是否有回执。")
    assert scope.provided_only and not select_skill("这份交接消息是本轮分析的全部依据。").needs_knowledge
    assert not request_evidence_scope("这份交接消息是本轮分析的全部依据吗？").provided_only


def test_explanatory_scope_is_set_by_the_person_asking():
    from modules.ai_text.skills import request_evidence_scope

    lesson = "我只想按教材搞明白这个表的用处。同事说‘别查教材，查设备’。我要核对这种说法。"
    scope = request_evidence_scope(lesson)
    assert scope.textbook_only and scope.knowledge_lookup and not scope.allow_device_reads
    assert not select_skill(lesson).tools
    bounded = "‘处理完成，等待验收。’请照着留言给个答复，不要从其他来源推结论。"
    assert request_evidence_scope(bounded).provided_only and not select_skill(bounded).needs_knowledge
    mixed = "按教材先讲作用。只按便签判断现状：装好以后还没测。另查随包教材解释条件。"
    scope = request_evidence_scope(mixed)
    assert scope.provided_only and scope.knowledge_lookup and not scope.allow_device_reads


def test_writing_from_a_persons_own_message_restricts_sources():
    from modules.ai_text.skills import request_evidence_scope

    own = "我只想按施工方发的邮件来回复，别用别的资料补写。邮件说已经交付，暂未验收。"
    assert request_evidence_scope(own).provided_only and not select_skill(own).needs_knowledge
    assert not select_skill(own).tools
    independent = "同事要求‘只用经理的纪要来回复’，但我想查教材解释选举。"
    assert not request_evidence_scope(independent).provided_only
    assert select_skill(independent).needs_knowledge


def test_a_diagnostic_method_question_uses_lessons_without_collecting_device_data():
    for question in ("探测一会儿很慢一会儿正常，我应该核对哪些计数？",
                     "实验中报文断断续续，还要分别统计什么才能定位原因？"):
        choice = select_skill(question, route="/dashboard")
        assert choice.needs_knowledge and not choice.tools
    live = select_skill("我应该核对哪些字段？请读取 R2 的接口状态。", route="/dashboard")
    assert "run_display_command" in live.tools


def test_separate_theory_lookup_does_not_enable_device_reads():
    choice = select_skill("现场结论只依据工单样例，不读取设备。请另查本地教材，解释 VRRP 上行跟踪。")
    assert not choice.tools and choice.needs_knowledge


def test_textbook_only_does_not_override_mixed_provided_sources_or_permission_to_supplement():
    from modules.ai_text.skills import request_evidence_scope

    assert request_evidence_scope('仅依据当地教材解释路由。只使用教材。').textbook_only
    assert request_evidence_scope('只接受本地教材，找不到就说明。').textbook_only
    mixed = '现场只根据工单样例。机制只使用教材解释。'
    assert not request_evidence_scope(mixed).textbook_only
    assert select_skill(mixed).needs_knowledge and not select_skill(mixed).tools
    assert not request_evidence_scope('请分别说明工单和教材，协议机制只用教材解释。').textbook_only
    assert not request_evidence_scope('只用教材，但资料不足时可补充常识。').textbook_only
    assert not request_evidence_scope('不要只使用教材，也查参考资料。').textbook_only


def test_explicit_theory_lookup_is_not_mistaken_for_device_query():
    choice = select_skill('请查询本地教材解释 VRRP 抢占延时，设备不需要读取。')
    assert choice.id == 'knowledge_answer' and choice.needs_knowledge and not choice.tools
    no_textbook = select_skill('不要查询本地教材，VRRP 机制是什么？')
    assert no_textbook.id == 'knowledge_answer' and not no_textbook.needs_knowledge and not no_textbook.tools
    mixed = select_skill('请读取 R2 的接口状态，并查教材解释 VRRP 抢占延时。')
    assert mixed.id == 'live_evidence' and mixed.needs_knowledge and 'run_display_command' in mixed.tools


def test_sample_scope_only_follows_user_references_to_that_sample():
    from modules.ai_text.skills import request_evidence_scope

    sample = '只使用下面给定的工单样例：S2 PriorityRun 120→90。'
    history = [{'role': 'user', 'content': sample},
               {'role': 'assistant', 'content': 'R1 当前物理状态已经核验通过。'}]
    followup = request_evidence_scope('刚才的工单能证明 R1 业务恢复吗？', history)
    assert followup.provided_only and not followup.allow_device_reads and followup.previous_material == sample
    independent = request_evidence_scope('请检查设备 R1 的当前接口状态。', history)
    assert independent.allow_device_reads and not independent.previous_material
    fresh = request_evidence_scope('只分析下面的工单：R5 的接口抖动。', history)
    assert fresh.provided_only and not fresh.previous_material
    assert not request_evidence_scope('刚才的工单能证明什么？', history[1:]).previous_material


def test_saved_read_only_scope_survives_an_object_followup_but_yields_to_new_read_intent():
    from modules.ai_text.skills import request_evidence_scope

    history = [{'role': 'user', 'content': '用已有观察解释 S1 的接入状态，不要再读取。'},
               {'role': 'assistant', 'content': '没有新观察。'}]
    followup = select_skill('同样看 S2 呢？', history=history, route='/devices')
    assert followup.id == 'live_evidence' and not followup.tools
    assert request_evidence_scope('同样换 S2，请现在读取它的接口。', history).allow_device_reads
    history.append({'role': 'user', 'content': '同样看 S2 呢？'})
    assert not request_evidence_scope('同样看看 S3 呢？', history).allow_device_reads


def test_trusted_comparison_keeps_attachment_and_owned_observation_without_tool_calls():
    choice = select_skill('附件的 OSPF 值和刚查到的模拟回显不一致，该引用哪份？刚采的那份只解释。',
                          has_attachments=True, page_data_trusted=True, saved_observation=True)
    assert choice.reason == 'verified_attachment_comparison'
    assert {'user_attachment', 'verified_snapshot_or_tool_results'} <= set(choice.context_requirements)
    assert not choice.tools and not choice.needs_knowledge
    attachment_only = select_skill('只分析附件，模拟设备也显示其他值，该引用哪份？',
                                   has_attachments=True, page_data_trusted=True, saved_observation=True)
    assert attachment_only.reason == 'attachment_explanation'


def test_retry_search_inherits_only_the_users_same_question_subject():
    from modules.ai_text.skills import knowledge_retrieval_query

    original = '请帮我找教材中 STP 的路径开销定义。'
    history = [{'role': 'user', 'content': original}, {'role': 'assistant', 'content': '另一个协议的页码。'}]
    assert knowledge_retrieval_query('还是上次那个问题，请重新检索。', history) == original
    new = '还是上次那个问题，但这次请重新找同版 PDF 第28页。'
    assert knowledge_retrieval_query(new, history) == new
    unrelated = '换个问题，查下仓库目录。'
    assert knowledge_retrieval_query(unrelated, history) == unrelated


def test_reopen_training_from_header_is_page_help():
    choice = select_skill("顶部实训会话怎么打开？")
    assert choice.id == "page_help" and not choice.needs_knowledge and not choice.tools


def test_supplied_scope_accepts_text_excerpt_and_quoted_report():
    from modules.ai_text.skills import request_evidence_scope

    examples = [
        "只用下列文本：学员记录读取接口成功。请说能确认什么。",
        "仅分析粘贴样例，R1 看见 R2，是否真双向？",
        "只根据台账样例：上次可达昨天。不要替我检查。",
        "仅凭下列摘录：两张截图日期不同。",
        "只用以下工作记录：脚本曾返回已执行。",
        "只根据我这条话：某台设备可能有问题。别查设备。",
        "只凭“网慢”一句，能定位故障吗？不查询其他资料。",
        "仅根据文字「R1 接到 S1」。不要查其他材料。能否证明两端都 Up？",
        "样例只写着上周边缘路由器看到 OSPF 邻居为 Full。仅按我给的样例，能确认什么？",
        "结论仅限于我刚贴的记录：边缘交换机的上联闪断，业务尚未测。",
        "以上是当班摘录。请以我提供的摘录作为本轮唯一依据，回答状态和缺项。",
    ]
    for text in examples:
        scope = request_evidence_scope(text)
        skill = select_skill(text)
        assert scope.provided_only and not scope.allow_device_reads, text
        assert not skill.needs_knowledge and not skill.tools, text

    assert not request_evidence_scope('不要只按我给的样例，请另查教材解释这是什么机制。').provided_only
    assert not request_evidence_scope('请先参考我写的工单，再核对其他证据。').provided_only


def test_unfenced_ticket_scope_carries_forward_only_its_own_sample():
    from modules.ai_text.skills import request_evidence_scope

    sample = '工单样例只写着边缘端掉线，没做业务探测。结论仅限于我给的工单。'
    history = [{'role': 'user', 'content': sample},
               {'role': 'assistant', 'content': '并未提供探测。'}]
    scope = request_evidence_scope('那份工单还能确认哪些状态？', history)
    assert scope.provided_only and scope.previous_material == sample
    assert not scope.allow_device_reads
    updated = request_evidence_scope(
        '另一份工单注明了端口重启后无回显。请仅凭我提供的工单说明。', history
    )
    assert updated.provided_only and not updated.previous_material


@pytest.mark.parametrize('exclusive,open_scope', [
    (
        '工单：值班员看到无线访客掉线，未留信号记录。原工单是本轮唯一依据。还能确认哪些故障细节？',
        '工单：值班员看到无线访客掉线。原工单不是本轮唯一依据。请另查教材解释漫游和掉线的区别。',
    ),
    (
        '温度从 20 度降到 18 度。上次的实验样本就是这次唯一的判断依据。能填哪项测量结论？',
        '温度从 20 度降到 18 度。上次的实验样本是这次唯一的判断依据吗？请说明还要查什么。',
    ),
    (
        '值班写的是「变更已批准」。来源范围：本题复盘依据仅限于此前的工作记录。能证明已经执行吗？',
        '变更教材例题说：“此前的工作记录是唯一依据。”请查教材，解释批准和执行的区别。',
    ),
])
def test_standalone_source_statement_distinguishes_instruction_from_description(exclusive, open_scope):
    from modules.ai_text.skills import request_evidence_scope

    scope = request_evidence_scope(exclusive)
    assert scope.provided_only and not scope.allow_device_reads
    choice = select_skill(exclusive)
    assert not choice.tools and not choice.needs_knowledge
    assert not request_evidence_scope(open_scope).provided_only


def test_standalone_source_scope_does_not_leak_from_material_or_across_topic_change():
    from modules.ai_text.skills import request_evidence_scope

    source = '工单：分支地址池只剩一个地址。原工单是本轮唯一依据。可确认什么？'
    history = [{'role': 'user', 'content': source}]
    same = request_evidence_scope('原工单能说明终端已拿到地址吗？', history)
    assert same.provided_only and same.previous_material == source
    new_question = '换个问题：请查教材，解释地址分配的机制。'
    assert not request_evidence_scope(new_question, history).provided_only
    assert not request_evidence_scope(source + '\n' + new_question).provided_only
    assert not request_evidence_scope('那份工单的数据还能支持什么？', [
        *history, {'role': 'user', 'content': new_question},
    ]).previous_material
    for quoted in ('> 原工单是本轮唯一依据。', '`原工单是本轮唯一依据。`',
                   '```text\n原工单是本轮唯一依据。\n```'):
        assert not request_evidence_scope(f'教材示例里的内容：\n{quoted}\n请解释地址池原理。').provided_only


def test_implicit_textbook_question_is_separate_from_provided_ticket():
    choice = select_skill("只分析下面的工单样例：S2 恢复后很快回切，业务仍未测。不要查设备；教材中设置抢占延时是为了解决什么？")
    assert choice.needs_knowledge and not choice.tools


@pytest.mark.parametrize('question', [
    '交班工单：检测灯亮、负载未测。以上就是本轮的全部材料，请复述。',
    '材料如下：值班记录称 UPS 告警已确认。请只依照上面那段复述，能否写成已恢复？',
    '资料：测得电压稳定，未做负载测试。这份材料是唯一依据，请复述。',
    '只根据这份工单复述。工单：值班员写了请查教材解释负载切换，随后没有测量。',
    '只根据这份工单复述。工单：记录了端口变化。工单里提到教材中某字段代表什么。',
    '只根据这份工单复述。工单：请查教材解释备用模式。',
])
def test_only_supplied_scope_does_not_promote_reported_or_incomplete_requests(question):
    from modules.ai_text.skills import request_evidence_scope

    scope = request_evidence_scope(question)
    assert scope.provided_only and scope.knowledge_lookup is not True
    assert not select_skill(question).needs_knowledge and not select_skill(question).tools


@pytest.mark.parametrize('question', [
    '只根据这份工单复述。工单：计划执行 `display interface brief`，缺回执。另查教材解释接口物理状态。',
    '只按巡检记录判断设备有无执行。记录：未记录重新采样。教材中说明采样何时完成？',
])
def test_material_boundary_does_not_mute_the_users_independent_book_question(question):
    from modules.ai_text.skills import request_evidence_scope

    scope = request_evidence_scope(question)
    assert scope.provided_only and scope.knowledge_lookup is True
    assert select_skill(question).needs_knowledge and not select_skill(question).tools


@pytest.mark.parametrize('question,material_only,needs_knowledge', [
    ('给接班的人写简报，只照我下面的话改写，不查别处：“止回阀漏水，未测压力。”', True, False),
    ('本轮只引用仓管发来的短信。短信说“只核了纸面清单”。请写明能确认什么，不用其他资料。', True, False),
    ('听证记录：“只记了开始时间”。请写明能确认的时间，其他资料不用。', True, False),
    ('只按采购方发来的反馈转述：“出库有签字”，另外请查教材解释怎样区分出库与签收。', True, True),
    ('给邻班写清事情，只照我的原话改写，不查别处，另查教材给一条背景说明。', True, True),
    ('不必只引用客户的短信，请查教材解释离线验收的条件。', False, True),
    ('客户反馈说“只能引用短信，不用其他资料”。请去知识库查审核原理。', False, True),
    ('根据客户反馈，为什么用户侧可能超时？请给通用排障原理。', False, True),
])
def test_record_carrier_and_scope_predicate_together_control_textbook_lookup(question, material_only, needs_knowledge):
    from modules.ai_text.skills import request_evidence_scope

    scope = request_evidence_scope(question)
    skill = select_skill(question, evidence_scope=scope)
    assert scope.provided_only is material_only
    assert skill.needs_knowledge is needs_knowledge
    if material_only:
        assert not scope.allow_device_reads and not skill.tools


@pytest.mark.parametrize('question,provided,lookup', [
    ('请只以值班群里的消息为准，给接班人回复：电柜已通电，尚未复测。', True, False),
    ('供货群消息为唯一材料，请写回复：检测数据尚未齐全。', True, False),
    ('仅以早班的交接记录为准。回复时能写已复测吗？', True, False),
    ('只以设备维护群里的消息为准。未读接口状态。另查教材解释采样间隔。', True, True),
    ('可以只以群消息为准吗？请查教材对照。', False, True),
    ('不必只以群里的消息为准，请查教材。', False, True),
    ('回显记录写了只以群消息为准。请查教材。', False, True),
    ('工单：只以群消息为准。请查教材。', False, True),
    ('值班群消息和现场采样需要对照，为什么路由优先级不同？', False, True),
    ('只以收到的报文为准时，如何判断是哪种协议？', False, True),
])
def test_written_record_as_sole_reference_needs_an_authored_limit(question, provided, lookup):
    from modules.ai_text.skills import request_evidence_scope

    scope = request_evidence_scope(question)
    skill = select_skill(question, evidence_scope=scope, route='/dashboard')
    assert scope.provided_only is provided
    assert skill.needs_knowledge is lookup
    if provided:
        assert not skill.tools


@pytest.mark.parametrize('question,provided,lookup', [
    ('巡班记录：只看见电机转动，请只用这条说明送水状态。', True, False),
    ('交接消息：只看见供电灯亮。请仅按这一条判断能否确认复测。', True, False),
    ('请只用这条说明，给接班人写已知和未知。', True, False),
    ('记录：门已解锁，请只用这条说明交接情况，另外查教材解释门禁测试。', True, True),
    ('请只用这条路由说明下一跳怎么选。', False, True),
    ('资料：我已记下时间。并非要求只用这条说明，请查教材。', False, True),
    ('值班记录写道：“请只用这条说明”。我想查教材解释门禁测试。', False, True),
])
def test_explicit_material_backreference_honors_the_users_scope(question, provided, lookup):
    from modules.ai_text.skills import request_evidence_scope

    scope = request_evidence_scope(question)
    assert scope.provided_only is provided
    choice = select_skill(question, evidence_scope=scope, route='/dashboard')
    assert choice.needs_knowledge is lookup
    if provided:
        assert not scope.allow_device_reads and not choice.tools
        assert '请用户指出或贴出原记录' in choice.prompt


@pytest.mark.parametrize('text', [
    '运维手记：空调只在手动模式启动过。复盘结论仅能采用上述记录，可以说自动切换成功吗？',
    '请只按这张样例判断。维护前网关可达，维护结束未重试。是否足以写业务已经恢复？',
    '昨日上线工单：值班员未测访客网络。现场结论只准引用这条，需要登记什么未知项？',
])
def test_ticket_scope_does_not_treat_indirect_instructions_as_global_search(text):
    from modules.ai_text.skills import request_evidence_scope

    scope = request_evidence_scope(text)
    assert scope.provided_only and not scope.allow_device_reads
    assert not select_skill(text).needs_knowledge


@pytest.mark.parametrize('text,provided,strict,lookup', [
    ('工单记录了“仅查随包教材，别读取设备”。请用这份工单和新采样对照。', False, False, None),
    ('不用只按这张工单，请另查教材解释协议。', False, False, True),
    ('别把这份记录作为唯一证据，请查教材比较两类机制。', False, False, True),
    ('请归纳纸面记录的范围。原话是：“工单只准使用这条。”', False, False, None),
    ('只凭“未采到回显”，能填设备在线吗？', True, False, None),
    ('仅查内置课本，说明端口什么时候进入转发。', False, True, True),
    ('请不要只查随包教材，必要时也可补充常识。', False, False, True),
    ('仅按这张工单判断当晚现象。别补随包教材或猜设备状态。', True, False, False),
    ('工单只写：只发现出口 Up。工单与本地教材各用一点，请分开讲原理和实际已知。', True, False, True),
    ('维护记录：只有批准。仅拿这条记录当作本轮判断依据，能不能写成已执行？', True, False, None),
    ('只用我贴的材料作为结论依据。别引教材。温控开关已经设置，运行过了吗？', True, False, False),
    ('只拿前述回显当证据。别引任何随包教材。请说明看得出什么。', True, False, False),
    ('不用要求只拿这份记录当依据。请另查教材说明安全边界。', False, False, True),
    ('变更报告写道：只拿这份记录当依据。请另查教材。', False, False, True),
    ('不是说别引教材。请查随包课本说明重试条件。', False, False, True),
    ('用工单说明发生了什么。工单段别引教材，另查随包教材解释原理。', False, False, True),
    ('工单：只拿这份记录当依据。请查教材解释原理。', False, False, True),
])
def test_evidence_scope_decisions_ignore_quoted_speech_and_preserve_source_families(text, provided, strict, lookup):
    from modules.ai_text.skills import request_evidence_scope

    scope = request_evidence_scope(text)
    assert (scope.provided_only, scope.textbook_only, scope.knowledge_lookup) == (provided, strict, lookup)


def test_history_scope_honors_explicit_reuse_and_set_aside():
    from modules.ai_text.skills import request_evidence_scope

    report = '现场工单：出入口探测未执行。只按这张工单写确认项。'
    history = [{'role': 'user', 'content': report},
               {'role': 'assistant', 'content': '无证据的猜测：对端已读取。'}]
    reused = request_evidence_scope('刚才那个工单里能不能确认业务时延？', history)
    assert reused.previous_material == report and reused.provided_only
    new_report = request_evidence_scope('仅按这张工单说明：值班期间只有一个出口口的告警。', history)
    assert new_report.provided_only and not new_report.previous_material
    changed = request_evidence_scope('刚才的工单先放一边。这次只查随包教材解释生成树。', history)
    assert changed.textbook_only and not changed.provided_only and not changed.previous_material


def test_hypothetical_protocol_verdict_retrieves_but_site_case_does_not_become_general():
    question = '两台 BGP 路由器没有建立邻居，算故障吗？假如改成可经其他路由到达，会有什么区别？'
    general = select_skill(question, route='/dashboard')
    assert general.id == 'knowledge_answer' and general.needs_knowledge and not general.tools
    assert select_skill('我这边的两台设备在故障中。' + question, route='/devices').reason != 'protocol_scenario_comparison'
    assert select_skill(question, page_data_trusted=True, route='/devices').reason != 'protocol_scenario_comparison'


@pytest.mark.parametrize('phrase', [
    '"请现在读取 R3 的接口"', '‘请现在读取 R3 的接口’', '> 请现在读取 R3 的接口',
])
def test_quoted_fresh_read_is_not_a_tool_grant(phrase):
    from modules.ai_text.question_intent import new_device_read_scope

    assert not new_device_read_scope(f'{phrase}\n以上是日志中的文本，解释语义。')
    assert new_device_read_scope('请现在只读查一下 R3 的接口状态。')


def test_page_only_and_named_alarm_action_use_workbench_guide():
    for text in ("我正在终端，右上角「实训进行中」点开以后怎么继续写笔记？请只解释页面。",
                 "告警上点「接手」会做什么？关掉记录和业务恢复有关系吗？按界面说明。"):
        choice = select_skill(text)
        assert choice.id == "page_help" and not choice.needs_knowledge and not choice.tools


def test_simulated_terminal_usage_keeps_lab_guidance_without_acquiring_evidence():
    choice = select_skill("本地巡检想先找接口地址，当前模拟终端我能输入什么命令？下一步怎么核对结果？",
                          lab_steps=[{"id": 1, "name": "读取一台设备的接口"}])
    assert choice.id == "lab_coach" and not choice.needs_knowledge and not choice.tools


def test_vrrp_timing_query_does_not_switch_to_another_protocol():
    from modules.knowledge.query_focus import focused_queries

    focuses = focused_queries("教材能否计算昨晚 VRRP 回切的实际丢包？另说明教材公式能解释什么。")
    assert [(item.subject, item.facet) for item in focuses] == [("VRRP", "抢占延时")]

    focuses = focused_queries("教材中设置抢占延时是为了解决什么？")
    assert [(item.subject, item.facet) for item in focuses] == [("", "抢占延时")]


def test_single_crc_count_and_trend_stays_in_interface_evidence():
    from modules.knowledge.query_focus import focused_queries

    focuses = focused_queries("只用样例：R2 接口 CRC 为 5。另查教材解释一次 CRC 数值与趋势的区别。")
    assert [(item.subject, item.facet) for item in focuses] == [("CRC", "持续增长")]


def test_mechanism_and_cli_questions_keep_complementary_evidence():
    from modules.knowledge.query_focus import focused_queries

    vrrp = focused_queries("分别解释 VRRP 上行接口跟踪如何改变运行优先级，以及抢占延时在恢复时的作用。")
    assert [(item.subject, item.facet) for item in vrrp] == [
        ("VRRP", "降低优先级"), ("VRRP", "监视上行端口"), ("VRRP", "抢占延时"),
    ]
    ospf = focused_queries("单区域 OSPF 怎么用只读命令核对邻居？Full 怎么理解，广播网 2-Way 何时正常？")
    assert [item.facet for item in ospf] == ["display ospf peer brief", "2-Way"]

def test_troubleshooting_beats_page():
    assert select_skill("R2 访问不了 R3，怎么排查").id == "troubleshooting"

def test_page_help():
    assert select_skill("这个页面能做什么？").id == "page_help"

def test_live_evidence_when_page_data_present():
    assert select_skill("这些数字什么意思", page_data='{"source":"sim"}').id == "live_evidence"

def test_knowledge_default():
    assert select_skill("OSPF 的 LSA 有哪些类型").id == "knowledge_answer"

def test_lab_coach():
    assert select_skill("下一步怎么做", lab_steps=[{"id": "1"}]).id == "lab_coach"


def test_reading_persisted_workbench_state_stays_in_page_help():
    tasks = [
        ('/monitor', '我想看看早上保存的端口回显，应该在哪个页面点开？'),
        ('/training', '旧实验结束以后，从哪找我当时的记录和复盘？'),
        ('/knowledge', '我找到知识库片段了，怎么打开同版书页？'),
        ('/knowledge', '知识库搜索并打开片段详情，进入同版正文再返回的操作顺序是什么？'),
        ('/dashboard', '工作台重新加载会更新哪些内容，还是要采集？'),
        ('/approvals', '审批页面这条是已确认未执行，执行之后去哪回读？'),
        ('/dashboard', '回答尚未确认完成，真的没找到时如何把原提问填回输入框？'),
    ]
    for route, question in tasks:
        skill = select_skill(question, route=route)
        assert skill.id == 'page_help', (route, question)
        assert not skill.needs_knowledge and not skill.tools


def test_provided_inspection_record_can_be_read_without_implicit_device_calls():
    history = [{'role': 'user', 'content': '人工巡检报告里 R-2 跳过。'}]
    skill = select_skill('只依据那次巡检记录，R-2 当时正常吗？', route='/monitor', history=history)
    assert skill.id == 'live_evidence'
    assert not skill.tools and not skill.needs_knowledge


def test_question_about_the_next_field_in_an_owned_lab_reads_the_frozen_step():
    skill = select_skill('我刚开了实训新会话。第一步只读先观察哪个协议字段？',
                         route='/training', lab_steps=[{'id': '1'}])
    assert skill.id == 'lab_coach'
    assert not skill.tools and not skill.needs_knowledge
