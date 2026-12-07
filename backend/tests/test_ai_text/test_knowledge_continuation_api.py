"""Fresh textbook references after a page change, using the product request endpoints."""
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from core.security import decode_access_token
from modules.ai_text import router
from modules.ai_text.knowledge_continuation import refers_to_previous_source, wants_same_source
from modules.ai_text.skills import knowledge_retrieval_query, request_evidence_scope
from modules.ai_text.models import CopilotConversation, CopilotRequest
from modules.ai_text.request_store import digest
from modules.ai_text.schemas import CopilotChatRequest
from tests.test_c3_request_api import api_case, events
from tests.test_copilot_session_idor import _make_user, auth_header


FOLLOWUP = '切到工作台了。继续刚才那条教材引用，同一个要点再解释一下，带上本轮出处。'
SENTINEL = 'CLIENT_AND_OLD_ANSWER_NOT_EVIDENCE'


@pytest.mark.parametrize('message,expected', [
    ('接着刚才讲，条件变了以后会发生什么？', False),
    ('继续上一轮的排障思路，答案请注明出处。', False),
    ('接着刚才那张图，解释第二条链路。', True),
    ('上次回答里引用的那本教材是怎么说明的？', True),
    ('继续只用上一页，解释其中的限制。', True),
])
def test_discussion_continuation_requires_explicit_material_to_reopen(message, expected):
    assert refers_to_previous_source(message) is expected


@pytest.mark.parametrize('suffix,expected', [
    ('不要用另一本代替。', True),
    ('我想另一本。', False),
])
def test_source_change_respects_negation(suffix, expected):
    data = CopilotChatRequest(message='继续用刚才的教材，' + suffix, context={'route': '/dashboard'})
    assert wants_same_source(data) is expected


@pytest.mark.parametrize('question,only_supplied', [
    ('只凭我写下的交接文字判断。', True),
    ('只根据我提供的线索查教材原文。', False),
    ('不需要只用我提供的备注内容。', False),
])
def test_delivered_text_and_requested_lookup_are_distinct(question, only_supplied):
    assert request_evidence_scope(question).provided_only is only_supplied


def test_simulated_protocol_carries_into_unnamed_followup_only():
    history = [{'role': 'user', 'content': '我用模拟器练 OSPF，邻居会经过好几个状态。'}]
    followup = '如果没收到消息会怎样？接着刚才讲一下。'
    assert knowledge_retrieval_query(followup, history) == 'OSPF ' + followup
    fresh = '换个题，解释 BGP 的邻居关系。'
    assert knowledge_retrieval_query(fresh, history) == fresh


def test_unnamed_simulation_search_uses_last_user_setup_and_ignores_assistant_claims():
    history = [{'role': 'user', 'content': '课堂练习中配置了两条代价相同的路径。'},
               {'role': 'assistant', 'content': 'UNVERIFIED_EXAMPLE'}]
    followup = '还是按上次的场景讲，为什么一次连接没走到另一侧？'
    assert knowledge_retrieval_query(followup, history) == f"{followup} {history[0]['content']}"
    changed = '接着上次的话题，但换个题，解释新场景。'
    assert knowledge_retrieval_query(changed, history) == changed
    limited = [{'role': 'user', 'content': '只根据我贴的记录：模拟器已掉线。'}]
    assert knowledge_retrieval_query(followup, limited) == followup


class MiniEdition:
    version = 'test-edition'
    documents = {'synthetic-chapter': {'id': 'synthetic-chapter', 'sha256': 'chapter-v1', 'ingest': True},
                 'other-chapter': {'id': 'other-chapter', 'sha256': 'other-v1', 'ingest': True}}

    def __init__(self):
        self.reads = []
        self.keyword_index = SimpleNamespace(search_pages=AsyncMock(return_value=(True, [self.hit('other-chapter', 21)])))

    def has_search_scope(self, question):
        return False

    def hit(self, doc, page, text=None):
        return {'title': f'{doc}.md', 'document_id': doc, 'document_version': self.documents[doc]['sha256'],
                'edition_version': self.version, 'section_id': f'p{page}', 'book_title': 'Synthetic manual',
                'page': page, 'text': text or f'### PDF 第 {page} 页\n\n当前受控教材正文 {doc} 的页位 {page}。'}

    def read(self, doc, version, *, include_original_status=False):
        self.reads.append((doc, version))
        assert self.documents[doc]['sha256'] == version
        return {'content': '### PDF 第 21 页\n\n当前独立页 21 的帧选择说明。\n### PDF 第 24 页\n\n当前独立页 24 的端口练习。',
                'sections': [{'id': 'p21', 'line': 1, 'level': 3, 'title': 'PDF 第 21 页'},
                             {'id': 'p24', 'line': 4, 'level': 3, 'title': 'PDF 第 24 页'}],
                'original_pages': [{'physical': page, 'section_id': f'p{page}', 'evidence_eligible': True}
                                   for page in (21, 24)]}

    def _bound_hit(self, extra, record, text, section, page):
        return {**self.hit(record['id'], page, text), **extra}

    def resolve_hits(self, hits, *_args, **_kwargs):
        return hits


async def conversation(factory, headers, id_=None):
    owner = int(decode_access_token(headers['Authorization'][7:])['sub'])
    id_ = id_ or uuid4().hex
    async with factory() as db:
        db.add(CopilotConversation(id=id_, user_id=owner, title='Local synthetic conversation', messages=[]))
        await db.commit()
    return id_


def complete_with_fixture(provider, monkeypatch, edition, *, references=('[1]',)):
    prompts = []
    async def stream(prompt, system=None):
        prompts.append(prompt)
        yield {'kind': 'content', 'text': '合成夹具答复。' + (SENTINEL + ' '.join(references) if len(prompts) == 1 else '[1]')}
    monkeypatch.setattr(provider, 'stream_parts', stream)
    monkeypatch.setattr(router, '_get_knowledge_service', lambda: SimpleNamespace(edition=lambda: edition))
    return prompts


async def ask(client, headers, transport, conv, question, *, previous=None, source=None, page_record=None, route='/dashboard'):
    request_id = uuid4().hex
    payload = {'request_id': request_id, 'conversation_id': conv, 'message': question, 'context': {'route': route},
               'history': [{'role': 'assistant', 'content': SENTINEL, 'request_id': previous}] if previous else []}
    if source:
        payload['context']['knowledge_source'] = source
    if page_record:
        payload['context']['page_record'] = page_record
    result = await client.post('/api/v1/ai/copilot' + transport, json=payload, headers=headers)
    assert result.status_code == 200
    if transport == '/chat':
        return request_id, result.json()
    frames = events(result)
    return request_id, {'answer': ''.join(e['text'] for e in frames if e['type'] == 'token'),
                        'sources': next(e['sources'] for e in frames if e['type'] == 'references'),
                        'trace': next(e['trace'] for e in frames if e['type'] == 'done')}


@pytest.mark.asyncio
@pytest.mark.parametrize('paths', [('/chat','/chat/stream'), ('/chat/stream','/chat')])
async def test_same_conversation_cross_page_reopens_only_cited_physical_page(api_case, test_session_factory, monkeypatch, paths):
    client, headers, provider, retrieval = api_case
    edition = MiniEdition()
    prompts = complete_with_fixture(provider, monkeypatch, edition)
    session = await conversation(test_session_factory, headers)
    retrieval.return_value = [edition.hit('synthetic-chapter', 21), edition.hit('other-chapter', 24)]
    first_id, first = await ask(client, headers, paths[0], session, '教材里的生成树帧选择机制是什么？', route='/knowledge')
    assert len(first['sources']) == 2
    saved = await client.get('/api/v1/ai/copilot/requests/' + first_id, headers=headers)
    assert '_workbench_conversation' not in saved.text
    # No citation selected in either transport; one caller supplies no history at all.
    _, answer = await ask(client, headers, paths[1], session, FOLLOWUP, previous=first_id if paths[0] == '/chat/stream' else None)
    assert [item['page'] for item in answer['sources']] == [21]
    assert answer['trace']['source_continuity'] == 'page' and answer['trace']['tool_dispatch_attempts'] == 0
    assert edition.reads == [('synthetic-chapter', 'chapter-v1')]
    assert '当前独立页 21' in prompts[-1] and SENTINEL not in prompts[-1]
    assert '当前独立页 24' not in prompts[-1]
    retrieval.assert_awaited_once()


@pytest.mark.asyncio
async def test_public_session_endpoint_accepts_longer_id_and_continues_over_sse_without_click(api_case, monkeypatch):
    client, headers, provider, retrieval = api_case
    edition = MiniEdition()
    prompts = complete_with_fixture(provider, monkeypatch, edition)
    session = 'local-source-check-' + uuid4().hex
    assert len(session) == 51
    saved = await client.put('/api/v1/ai/copilot/sessions/' + session, json={'title':'课本页摘记','messages':[]}, headers=headers)
    assert saved.status_code == 200
    retrieval.return_value = [edition.hit('synthetic-chapter', 21)]
    await ask(client, headers, '/chat/stream', session, '请只根据教材 PDF 第 21 页解释生成树的端口选择。请标出处。', route='/knowledge')
    _, answer = await ask(client, headers, '/chat/stream', session,
        '继续只用刚才引用的同一页，说明选路有什么边界，没写计时时请说缺依据。请附原页出处。')
    assert answer['trace']['source_continuity'] == 'page' and [item['page'] for item in answer['sources']] == [21]
    assert '当前独立页 21' in prompts[-1] and SENTINEL not in prompts[-1]
    retrieval.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('transport', ['/chat', '/chat/stream'])
@pytest.mark.parametrize('availability,expected', [
    ('current', '「阅读同版正文」由阅读器核对版次'),
    ('archive-only', '没有可核对的同版原页位置'),
    ('exact-page-locator', '查阅核对过的原页位置'),
    ('revoked', '引用已失效或已撤权'),
    ('cleared', '已清除引用选择'),
    ('other_conversation', '无法核对同一对话'),
])
async def test_previous_citation_readback_uses_original_sources_without_reopening_search(
        api_case, test_session_factory, monkeypatch, transport, availability, expected):
    client, headers, provider, retrieval = api_case
    edition = MiniEdition()
    prompts = complete_with_fixture(provider, monkeypatch, edition)
    session = await conversation(test_session_factory, headers)
    retrieval.return_value = [edition.hit('synthetic-chapter', 21)]
    first_id, first = await ask(client, headers, '/chat', session, '请解释教材里的生成树端口选择，带上出处。', route='/knowledge')
    source = first['sources'][0]
    locator = AsyncMock(return_value={'status': availability, 'message': 'fixture status'})
    documents = AsyncMock(return_value=[] if availability == 'revoked' else [
        {'filename': source['filename'], 'id': source['document_id']},
    ])
    monkeypatch.setattr(router, '_get_knowledge_service', lambda: SimpleNamespace(legacy_locator=locator, list_documents=documents))
    source_ref = {'mode': 'cleared'} if availability == 'cleared' else {
        'mode': 'selected', 'request_id': first_id, 'source_id': source['source_id'],
    }
    if availability == 'other_conversation':
        session = await conversation(test_session_factory, headers)
    _, result = await ask(client, headers, transport, session,
        '上一回复的引用 [1] 仍能查看吗？打开后如何返回同一条答复？', source=source_ref, previous=first_id)
    assert expected in result['answer'] and '返回对话' in result['answer']
    assert SENTINEL not in result['answer'] and '新标签页' not in result['answer']
    assert result['trace']['model_calls'] == result['trace']['tool_dispatch_attempts'] == 0
    assert not result['sources'] and len(prompts) == 1
    if availability in {'cleared', 'other_conversation'}:
        locator.assert_not_awaited()
    else:
        locator.assert_awaited_once_with(source['document_id'], source['document_version'], source['section_id'])
    retrieval.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('selected', [False, True])
async def test_same_chapter_or_explicit_citation_never_uses_other_chapters(api_case, test_session_factory, monkeypatch, selected):
    client, headers, provider, retrieval = api_case
    edition = MiniEdition()
    complete_with_fixture(provider, monkeypatch, edition, references=('[1]', '[2]'))
    session = await conversation(test_session_factory, headers)
    retrieval.return_value = [edition.hit('synthetic-chapter', 21), edition.hit('synthetic-chapter', 24)]
    first_id, first = await ask(client, headers, '/chat', session, '教材里生成树这两种端口怎么理解？', route='/knowledge')
    source = {'mode': 'selected', 'request_id': first_id, 'source_id': first['sources'][1]['source_id']} if selected else None
    _, answer = await ask(client, headers, '/chat/stream', session, FOLLOWUP, previous=first_id, source=source)
    assert [item['page'] for item in answer['sources']] == ([24] if selected else [21, 24]), {
        'continuity': answer['trace'].get('source_continuity'), 'first_model_answer': first['answer'], 'rechecked': edition.reads,
    }
    assert {item['document_id'] for item in answer['sources']} == {'synthetic-chapter'}
    assert answer['trace']['source_continuity'] == ('page' if selected else 'chapter')
    assert edition.keyword_index.search_pages.await_count == (0 if selected else 1)
    retrieval.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('actor', ['other_user', 'administrator', 'own_other_conversation'])
async def test_previous_request_id_never_grants_cross_conversation_or_account_access(api_case, test_session_factory, monkeypatch, actor):
    client, admin, provider, retrieval = api_case
    edition = MiniEdition()
    prompts = complete_with_fixture(provider, monkeypatch, edition)
    owner = auth_header(await _make_user(test_session_factory, 'source-conversation-owner', 'user'))
    session = await conversation(test_session_factory, owner)
    retrieval.return_value = [edition.hit('synthetic-chapter', 21)]
    first_id, first = await ask(client, owner, '/chat', session, '教材里生成树的端口角色怎么解释？', route='/knowledge')
    if actor == 'other_user':
        challenger = auth_header(await _make_user(test_session_factory, 'unrelated-role-user', 'user'))
        other_session = await conversation(test_session_factory, challenger)
    elif actor == 'administrator':
        challenger, other_session = admin, session
    else:
        challenger, other_session = owner, await conversation(test_session_factory, owner)
    pointer = {'mode': 'selected', 'request_id': first_id, 'source_id': first['sources'][0]['source_id']}
    _, answer = await ask(client, challenger, '/chat/stream', other_session, FOLLOWUP, source=pointer, previous=first_id)
    assert answer['trace']['source_continuity'] == 'unavailable' and answer['trace']['model_calls'] == 0
    assert not answer['sources'] and '无法核验' in answer['answer']
    assert len(prompts) == 1 and edition.reads == []
    retrieval.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('invalid', ['cleared', 'different_page', 'later_answer', 'version_changed', 'conflicting_citations', 'changed_question'])
async def test_newer_objects_and_changed_sources_never_reuse_previous_excerpt(api_case, test_session_factory, monkeypatch, invalid):
    client, headers, provider, retrieval = api_case
    edition = MiniEdition()
    if invalid == 'later_answer':
        monkeypatch.setattr('modules.ai_text.request_store.now', lambda: datetime(2026, 7, 4, 10, 0))
    refs = ('[1]', '[2]') if invalid == 'conflicting_citations' else ('[1]',)
    prompts = complete_with_fixture(provider, monkeypatch, edition, references=refs)
    session = await conversation(test_session_factory, headers)
    retrieval.return_value = [edition.hit('synthetic-chapter', 21), edition.hit('other-chapter', 24)]
    first_id, first = await ask(client, headers, '/chat', session, '教材里生成树帧转发怎么解释？', route='/knowledge')
    retrieval.return_value = []
    source, page, question, expected = None, None, FOLLOWUP, 'independent'
    if invalid == 'cleared':
        source = {'mode': 'cleared'}
    elif invalid == 'different_page':
        page = {'kind': 'original_page', 'document_id': 'other-chapter', 'version': 'other-v1', 'page': 24}
    elif invalid == 'changed_question':
        question = '刚才那条教材引用先不看，我现在看到的是另一章那页。请解释帧的优先级。'
    else:
        expected = 'unavailable'
        if invalid == 'version_changed':
            edition.version = 'new-edition'
        if invalid == 'later_answer':
            await ask(client, headers, '/chat', session, '现在换个问题，以太网优先级是什么？')
            source = {'mode': 'selected', 'request_id': first_id, 'source_id': first['sources'][0]['source_id']}
    old_calls = len(prompts)
    _, answer = await ask(client, headers, '/chat/stream', session, question, previous=first_id, source=source, page_record=page)
    assert answer['trace']['source_continuity'] == expected and not answer['sources'] and edition.reads == []
    if expected == 'unavailable':
        assert '无法核验' in answer['answer'] and len(prompts) == old_calls
    else:
        assert len(prompts) == old_calls + 1 and SENTINEL not in prompts[-1]


@pytest.mark.asyncio
async def test_omitted_preexisting_context_field_preserves_retry_identity(api_case, test_session_factory):
    client, headers, provider, _ = api_case
    session = await conversation(test_session_factory, headers)
    request_id = uuid4().hex
    payload = {'request_id': request_id, 'conversation_id': session, 'message': '请解释端口角色。', 'context': {'route': '/knowledge'}}
    first = await client.post('/api/v1/ai/copilot/chat', headers=headers, json=payload)
    assert first.status_code == 200
    calls = provider.calls
    old_format = CopilotChatRequest(**payload).model_dump(mode='json', exclude={'request_id'})
    old_format['context'].pop('knowledge_source')
    user_id = int(decode_access_token(headers['Authorization'][7:])['sub'])
    async with test_session_factory() as db:
        row = await db.get(CopilotRequest, (user_id, request_id))
        assert row.input_hash == digest(old_format)
    replay = await client.post('/api/v1/ai/copilot/chat', headers=headers, json=payload)
    assert replay.status_code == 200 and replay.json()['replayed'] and provider.calls == calls
