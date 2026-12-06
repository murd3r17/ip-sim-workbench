"""Source-derived comparison subjects; no production topics or answer fixtures."""
import pytest

from modules.knowledge.local_provider import LocalKnowledgeProvider


@pytest.mark.parametrize('domain,left,right', [('ZXFLOW','缓传','速送'), ('QTREE','留存','直达')])
@pytest.mark.asyncio
async def test_conversational_comparison_keeps_the_joint_mechanism(tmp_path,domain,left,right):
    corpus=tmp_path/'corpus';corpus.mkdir()
    query=f'{domain} 里{left}和{right}我总记混。负载一阵子超过约定值，它们各怎么处理消息？为什么{left}可能合适，又要承担什么代价？'
    files={
        'mechanism.md':f'# {domain} 工作方式\n\n## {left}与{right}\n\n{left}：先登记消息，等待完整记录就绪再统一送出。{right}：每条记录立即交付。两者采用不同的处理时序；前者需要保存中间记录。',
        'overview.md':f'# {domain} 性能概述\n\n负载一阵子超过约定值时，需要考虑消息处理的代价。为什么会出现这个现象，要根据消息负载和约定值说明。常见业务负载的消息处理需要权衡性能。',
        'more.md':f'# {domain} 平台约定\n\n消息负载可能一阵子超过约定值；为什么这种处理可能合适以及又要承担什么代价，取决于平台负载、实际消息和处理过程。',
    }
    for name,body in files.items():(corpus/name).write_text(body,encoding='utf8')
    provider=LocalKnowledgeProvider(corpus,corpus_only=True)
    hits=await provider.search(query,top_k=2)
    assert hits[0]['filename']=='mechanism.md'
    assert '先登记消息' in hits[0]['text'] and '每条记录立即交付' in hits[0]['text']

@pytest.mark.asyncio
async def test_ambiguous_multiple_subjects_keep_existing_order(tmp_path):
    corpus=tmp_path/'corpus';corpus.mkdir()
    (corpus/'one.md').write_text('# ZXFLOW\n\n## 缓传与速送\n\n缓传会记录消息，速送会直接交付消息。这里说明两者处理消息的不同方式，并按各自方式记录结果。',encoding='utf8')
    (corpus/'two.md').write_text('# ZXFLOW\n\n## 散送\n\n散送是另一种消息处理方式。',encoding='utf8')
    provider=LocalKnowledgeProvider(corpus,corpus_only=True);provider._ensure_index()
    assert provider._comparison_subjects('缓传和速送与散送有什么区别？')==()
    assert provider._comparison_subjects('未知方式和另一种方式有什么区别？')==()


@pytest.mark.asyncio
async def test_names_in_outline_or_code_are_not_joint_mechanism(tmp_path):
    corpus=tmp_path/'corpus';corpus.mkdir()
    (corpus/'outline.md').write_text('# ZXFLOW\n\n## 缓传与速送学习目标\n\n本章介绍缓传和速送的消息处理方式，学习各自处理消息的约定，以及如何判断处理过程的代价。',encoding='utf8')
    (corpus/'code.md').write_text('# ZXFLOW\n\n## 缓传与速送\n\n```text\n缓传：消息编号 14\n速送：消息编号 27\n```',encoding='utf8')
    provider=LocalKnowledgeProvider(corpus,corpus_only=True);provider._ensure_index()
    ranked=[(2.0,provider._chunks[0],provider._chunks[0]['text']),(1.0,provider._chunks[1],provider._chunks[1]['text'])]
    query='ZXFLOW 里缓传和速送我总记混，它们各怎么处理消息？'
    assert provider._comparison_passage_rank(ranked,query,{'消息':1.0}) is ranked


@pytest.mark.asyncio
async def test_observation_and_configuration_requests_do_not_enter_comparison_promotion(tmp_path,monkeypatch):
    corpus=tmp_path/'corpus';corpus.mkdir()
    (corpus/'source.md').write_text('# ZXFLOW\n\n## 缓传与速送\n\n缓传先记录消息，速送立即交付；两者按不同的配置步骤处理。\n\n```text\ndisplay records\n```',encoding='utf8')
    provider=LocalKnowledgeProvider(corpus,corpus_only=True)
    def forbidden(*args,**kwargs):raise AssertionError('comparison promotion should remain disabled')
    monkeypatch.setattr(provider,'_comparison_passage_rank',forbidden)
    assert await provider.search('缓传与速送的配置步骤有什么不同？',top_k=2)
    assert await provider.search('display records 回显中缓传与速送的区别是什么？',top_k=2)

@pytest.mark.asyncio
async def test_source_locators_and_wrong_domain_do_not_promote_comparisons(tmp_path):
    corpus=tmp_path/'corpus';corpus.mkdir()
    (corpus/'source.md').write_text('# ZXFLOW\n\n## 缓传与速送\n\n缓传：先记录消息并在完整记录就绪之后统一交付。速送：直接交付每条消息。两者处理消息的时序不同。',encoding='utf8')
    (corpus/'other.md').write_text('# QTREE\n\n消息处理的当前结果。',encoding='utf8')
    provider=LocalKnowledgeProvider(corpus,corpus_only=True);provider._ensure_index()
    assert provider._comparison_subjects('只查《ZXFLOW》缓传和速送的区别')==()
    assert provider._comparison_subjects('PDF第7页缓传和速送的区别')==()
    assert provider._comparison_subjects('查原句“缓传和速送有什么区别”')==()
    ranked=[(2.0,provider._chunks[0],provider._chunks[0]['text']),(1.0,provider._chunks[1],provider._chunks[1]['text'])]
    assert provider._comparison_passage_rank(ranked,'QTREE 缓传和速送各怎么处理消息？',{'消息':1.0}) is ranked
