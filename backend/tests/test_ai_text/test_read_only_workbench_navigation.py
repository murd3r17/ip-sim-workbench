"""Product help for existing views uses no language model or operational tool."""
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from modules.ai_text import router
from modules.ai_text.question_intent import previous_citation_status_question, read_only_workbench_answer, workflow_question
from modules.ai_text.skills import select_skill
from tests.test_c3_request_api import api_case, events


CASES = [
    ('/training', '从哪看下一课实验的课前要求？我只预习，原来的会话要留着。', 'training_preview',
     ('实验名称', '实验步骤', '先修与环境', '我的实训会话', '进行中'), ('新建/启动实验', '课程名称/详情')),
    ('/knowledge', '已经从 PDF 复制原文了，怎么在知识库找到那张原页并回到结果？', 'original_quote_navigation',
     ('检索资料', '原书原句', '查看原页', '返回正文', '返回原页面', 'PDF 物理页'), ('先在「教材正文」',)),
    ('/knowledge', '老师发的原书那一页已经有命中，点开后怎么查看，读完如何回到原筛选的列表？', 'original_reader_return',
     ('查看原页', '返回正文', '返回原页面', '保留筛选条件和命中列表', '返回检索结果'), ('新标签页', '新窗口', '重新输入')),
    ('/dashboard', '我从历史对话打开原回答的引用，看完正文后怎样回到同一条答复？', 'copilot_citation_return',
     ('历史', '阅读同版正文', '返回原页面', '返回对话', '无需重发问题'), ('新标签页', '返回检索结果')),
    ('/monitor', '只想重新显示已有监控曲线，不再采样。点哪里，显示的是刷新时点还是原采样时点？', 'monitor_saved_samples',
     ('刷新已保存记录', '所选拓扑最近采样', '特定曲线点', '刷新观察', '不能替代样本自己的采样时点'),
     ('以查询窗口为准', '选「新建采样任务」')),
    ('/approvals', '模拟回执只留在课堂任务里，交接总结怎么写才能区分真实下发和设备回读？', 'simulation_report',
     ('同一任务', '详情', '查看结果', '生产执行与设备回读未核验'), ('点击「执行」', '点击「核对回读」')),
    ('/config-versions', '换页了，要打开已有某条历史快照看配置。现在点哪个按钮？', 'single_snapshot_view',
     ('配置快照', '「操作」列点「查看」', '设备', '来源', '时间'), ('点「AI 说明差异」', '详情类')),
    ('/config-versions', '只把一条以前保存的配置快照下载成文件，到哪里点？不用读设备。', 'snapshot_download',
     ('配置快照', '「操作」列点「导出」', '导出已选快照', '「查看」只打开内容弹窗', '采集并保存配置'),
     ('已经下载', '点「采集并保存配置」')),
    ('/deploy', '配置还没写完，我想暂存后离开页面再回来继续编辑。哪个动作只保留文字，怎样确认没建变更？', 'draft_staging',
     ('暂存草稿', '恢复暂存草稿', '与当前内容一致', '2 小时', '校验配置', '提交待确认', '配置批次'), ('已经保存你的草稿', '点「执行」')),
]


@pytest.mark.parametrize('route,question,workflow,needed,forbidden', CASES)
def test_readonly_workflow_is_named_before_knowledge_retrieval(route, question, workflow, needed, forbidden):
    assert workflow_question(question, route) == workflow
    answer = read_only_workbench_answer(question, route)
    assert all(text in answer for text in needed) and all(text not in answer for text in forbidden)
    skill = select_skill(question, route=route)
    assert skill.id == 'page_help' and not skill.needs_knowledge and not skill.tools


@pytest.mark.parametrize('route,question', [
    ('/training', '先修已经看完了，怎样开始实训？'),
    ('/approvals', '现在真实设备任务已执行待核对，如何发起核验？'),
    ('/knowledge', '请根据教材解释 GRE over IPsec 的分工，并给原页。'),
    ('/config-versions', 'A 与 B 两份配置快照有什么差异？'),
    ('/monitor', '预习笔记里 OSPF 的 LSA 是什么意思？'),
    ('/monitor', '请按教材解释 OSPF 邻居状态和百秒采样的关系，给出处。'),
    ('/knowledge', '请用原书原句查找“包含邻居保持时间和计数的那一行”出现在哪一页。'),
    ('/config-versions', '请现在读取 R4 的接口摘要。'),
    ('/dashboard', '为什么聚合口仍可能转发？请两句话回答，并附可靠出处。'),
    ('/dashboard', '快速生成树切换后，备用端口怎么回到转发？回答时给一个出处。'),
    ('/knowledge', '如果对端策略不同，成员端口还能成为 Selected 吗？请简要回复并标注来源。'),
    ('/dashboard', '上一条回答提到了生成树。备用端口现在仍可转发吗？能给依据的出处吗？'),
])
def test_other_intents_do_not_get_canned_navigation(route, question):
    assert not read_only_workbench_answer(question, route)


@pytest.mark.parametrize('question', [
    '上一回复的引用 [1] 仍能查看吗？',
    '上次回答的来源，还能打开吗？',
    '这条引用已经撤权了吗？',
    '引用［2］是哪一版？',
    '助手里的引用可以打开吗？',
])
def test_previous_citation_status_requires_an_identifiable_reference_and_access_question(question):
    assert previous_citation_status_question(question)
    assert workflow_question(question, '/dashboard') == 'copilot_citation_return'


@pytest.mark.asyncio
@pytest.mark.parametrize('path', ['/chat', '/chat/stream'])
@pytest.mark.parametrize('ticket', ['', '仅按我给的样例。', '原工单是本轮唯一依据。'])
async def test_source_limited_reports_and_technical_questions_reach_the_expected_model_scope(
        api_case, monkeypatch, path, ticket):
    client, headers, provider, retrieval = api_case
    drafts = []
    retrieval.return_value = [{'filename': '课例.md', 'text': 'AGGREGATION_SOURCE_TEST_MARKER'}]

    async def generate(prompt, system=None):
        provider.calls += 1
        drafts.append((prompt, system))
        yield {'kind': 'content', 'text': '本机替身结果。'}

    monkeypatch.setattr(provider, 'stream_parts', generate)
    question = (
        '当班工单样例只写着甲路由器看到乙的 OSPF 邻居为 Full，没附乙侧回显，'
        f'也没有业务探测。{ticket}我可以确认什么？还要补哪些证据？'
        if ticket else
        '两条链路都是物理 Up 时，为什么 LACP 仍可能只选一条转发？'
        'Selected 与 Unselected 有什么区别？请用三句话回答，有出处就标出。'
    )
    request_id = uuid4().hex
    response = await client.post('/api/v1/ai/copilot' + path, headers=headers, json={
        'request_id': request_id, 'context': {'route': '/dashboard', 'selection': 'UNRELATED_BOARD_SELECTION'},
        'message': question, 'page_data': 'UNRELATED_SNAPSHOT',
        'history': [{'role': 'assistant', 'content': 'UNRELATED_HISTORY'}],
    })
    assert response.status_code == 200, response.text
    history = await client.get(f'/api/v1/ai/copilot/requests/{request_id}', headers=headers)
    saved = history.json()['response']
    assert saved['answer'] == '本机替身结果。'
    assert saved['trace']['model_calls'] == 1 and saved['trace']['tool_dispatch_attempts'] == 0
    prompt, system = drafts.pop()
    assert question in prompt
    if ticket:
        retrieval.assert_not_awaited()
        assert saved['knowledge_status'] == 'not_requested' and saved['sources'] == []
        assert '建议补查的证据要写成待获取' in system
        assert not any(text in prompt for text in ('AGGREGATION_SOURCE_TEST_MARKER', 'UNRELATED_BOARD_SELECTION',
                                                   'UNRELATED_SNAPSHOT', 'UNRELATED_HISTORY'))
    else:
        retrieval.assert_awaited_once()
        assert saved['knowledge_status'] == 'ok' and len(saved['sources']) == 1
        assert 'AGGREGATION_SOURCE_TEST_MARKER' in prompt
    visible = (response.json()['answer'] if path == '/chat' else
               ''.join(frame['text'] for frame in events(response) if frame['type'] == 'token'))
    assert visible == saved['answer']


@pytest.mark.asyncio
@pytest.mark.parametrize('path', ['/chat','/chat/stream'])
@pytest.mark.parametrize('scope', ['mixed', 'mixed_exercise', 'textbook', 'textbook_empty', 'ticket'])
async def test_source_specific_generation_limits_match_saved_answer(api_case, monkeypatch, path, scope):
    client, headers, provider, retrieval = api_case
    retrieval.return_value = ([] if scope == 'textbook_empty' else
                              [{'filename': 'SyntheticLesson.md', 'text': 'SOURCE_ONLY_STP_SUPPORT'}])
    captured = []

    async def generate(prompt, system=None):
        provider.calls += 1
        captured.append((prompt, system))
        yield {'kind': 'content', 'text': '本机替身答复[1]。'}

    monkeypatch.setattr(provider, 'stream_parts', generate)
    question = (
        '值班记录：更换模块已获批准，表里没有执行回执。仅拿这条记录当本次判断依据，'
        '是否已经更换？这一问别引随包教材。'
        if scope == 'ticket' else
        '工单只写：管理口显示 Up，访问没有测。请把工单和教材各用一点。教材里生成树如何计算路径？'
        '按工单，能否确认用户转发？'
        if scope == 'mixed' else
        '请把教材原理和本次巡检记录分开说明，可以查随包资料。'
        '这次演练记录只有“端口已开通”。先解释端口状态，再判断能不能证明用户能够访问。'
        if scope == 'mixed_exercise' else
        '上面的工单先放一边。本轮只查随包教材，说明生成树路径选择条件。'
    )
    request_id = uuid4().hex
    response = await client.post('/api/v1/ai/copilot' + path, headers=headers, json={
        'request_id': request_id, 'context': {'route': '/dashboard', 'selection': 'UNRELATED_SELECTION'},
        'message': question,
        'history': [
            {'role': 'user', 'content': '旧工单：OLD_REPORT_VALUE。只按这条工单说明。'},
            {'role': 'assistant', 'content': 'OLD_UNVERIFIED_ASSISTANT_VALUE'},
        ],
    })
    assert response.status_code == 200, response.text
    saved = (await client.get(f'/api/v1/ai/copilot/requests/{request_id}', headers=headers)).json()['response']
    if scope == 'ticket':
        retrieval.assert_not_awaited()
    else:
        retrieval.assert_awaited_once()
    assert saved['trace']['tool_dispatch_attempts'] == 0
    visible = (response.json()['answer'] if path == '/chat' else
               ''.join(frame['text'] for frame in events(response) if frame['type'] == 'token'))
    assert visible == saved['answer']
    if scope == 'textbook_empty':
        assert not captured and not saved['sources'] and saved['knowledge_status'] == 'empty'
        assert '暂无法按教材给出解释' in visible
        return
    (prompt, system), = captured
    assert saved['trace']['model_calls'] == 1
    if scope == 'ticket':
        assert not saved['sources'] and saved['knowledge_status'] == 'not_requested'
        assert '是否执行未知' in system and '是否执行未知' in prompt
        assert 'SOURCE_ONLY_STP_SUPPORT' not in prompt
        return
    assert question in prompt and 'SOURCE_ONLY_STP_SUPPORT' in prompt and len(saved['sources']) == 1
    assert 'OLD_REPORT_VALUE' not in prompt and 'OLD_UNVERIFIED_ASSISTANT_VALUE' not in prompt
    if scope in {'mixed', 'mixed_exercise'}:
        assert '分开写「所给记录」与「教材机制」' in prompt and 'UNRELATED_SELECTION' not in prompt
    else:
        assert '只接受教材依据' in system and '可以标明通用知识补充' not in prompt
        assert '逐项把直接支持的答复和未找到出处的子问分开写' in prompt
        assert '须明确标为补充' not in system and '环节标为通用补充' not in system
        assert '先用题目已给的条件直接作答' in system and '保留正文里的例外与前提' in system


@pytest.mark.asyncio
@pytest.mark.parametrize('path', ['/chat','/chat/stream'])
@pytest.mark.parametrize('message,should_retrieve', [
    ('资料：温控器只显示已启用，未记录采样。这份材料是唯一依据，请复述。', False),
    ('只按工单复述。工单：值班员写了请查教材解释温控，未测温度。', False),
    ('只按工单复述。工单：计划采样，未记采样值。再单独查教材解释采样周期。', True),
    ('这份工单只记了一条计划。我不是要求只按工单说明，请查教材解释配置与执行。', True),
    ('巡班群消息是唯一材料，请回复交接：备用泵接通电源，未证实能送水。', False),
    ('仅以维修群里的消息为准。另查教材解释压力表的读数范围。', True),
    ('交班记录：只有继电器动作，请只用这条说明是否已经复测。', False),
    ('巡班记录：看到入口灯亮。请仅按这一条判断能否登记已完成。', False),
    ('请只用这条说明，给接班人写已知和未知。', False),
    ('记录：门已解锁，请只用这条说明交接情况，另外查教材解释门禁测试。', True),
])
async def test_material_scope_controls_reference_delivery(api_case, monkeypatch, path, message, should_retrieve):
    client, headers, provider, retrieval = api_case
    retrieval.return_value = [{'filename': 'synthetic.md', 'text': 'TEXTBOOK_ONLY_MARKER'}]
    prompts = []

    async def generate(prompt, system=None):
        prompts.append(prompt)
        yield {'kind': 'content', 'text': '替身答复。'}

    monkeypatch.setattr(provider, 'stream_parts', generate)
    request_id = uuid4().hex
    response = await client.post('/api/v1/ai/copilot' + path, headers=headers, json={
        'request_id': request_id, 'context': {'route': '/dashboard'}, 'message': message,
    })
    assert response.status_code == 200
    saved = (await client.get(f'/api/v1/ai/copilot/requests/{request_id}', headers=headers)).json()['response']
    assert len(prompts) == 1 and saved['trace']['tool_dispatch_attempts'] == 0
    assert retrieval.await_count == int(should_retrieve)
    assert ('TEXTBOOK_ONLY_MARKER' in prompts[0]) == should_retrieve
    assert bool(saved['sources']) == should_retrieve
    if message.startswith('请只用这条说明'):
        assert '请用户指出或贴出原记录' in prompts[0]
    presented = (response.json()['sources'] if path == '/chat' else
                 next(frame['sources'] for frame in events(response) if frame['type'] == 'references'))
    assert presented == saved['sources']


@pytest.mark.asyncio
@pytest.mark.parametrize('path', ['/chat','/chat/stream'])
@pytest.mark.parametrize('route,question,workflow,needed,forbidden', CASES)
async def test_product_help_delivers_exact_navigation_without_provider(api_case, monkeypatch, path, route, question, workflow, needed, forbidden):
    client, headers, _, retrieval = api_case
    provider = AsyncMock(side_effect=AssertionError('Navigation is available when the model is off'))
    monkeypatch.setattr(router.SystemService, 'build_llm_provider', provider)
    old_answer = 'Previous unrelated source: [1] OLD_BOOK_SENTINEL'
    response = await client.post('/api/v1/ai/copilot' + path, headers=headers, json={
        'request_id': uuid4().hex, 'context': {'route': route}, 'message': question,
        'history': [{'role':'assistant','content':old_answer}],
    })
    assert response.status_code == 200
    if path == '/chat':
        body = response.json()
        answer, trace = body['answer'], body['trace']
        assert body['knowledge_status'] == 'not_requested' and body['sources'] == []
    else:
        frames = events(response)
        answer = ''.join(event['text'] for event in frames if event['type'] == 'token')
        trace = next(event['trace'] for event in frames if event['type'] == 'done')
        assert next(event['knowledge_status'] for event in frames if event['type'] == 'meta') == 'not_requested'
        assert next(event['sources'] for event in frames if event['type'] == 'references') == []
    assert trace['model_calls'] == trace['tool_dispatch_attempts'] == 0
    assert all(text in answer for text in needed)
    assert all(text not in answer for text in (*forbidden, 'OLD_BOOK_SENTINEL', '[1]'))
    provider.assert_not_awaited()
    retrieval.assert_not_awaited()
