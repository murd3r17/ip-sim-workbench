"""本地知识库 Provider：直接检索仓库内的 Markdown 语料。

用途：**最小运行模式**——没有 AnythingLLM / Ollama 的机器也能用知识库检索。
实现：纯标准库。英文按单词切分，中文按连续词面二元组切分，BM25 打分，
索引在首次检索时惰性构建，语料目录变化（新增/删除文件）时自动重建。

契约与其它 provider 一致（见 modules/knowledge/provider.py）：
- search 返回 [{id, filename, title, text, score}]
- ask 返回 {question, answer(空), sources, status}
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import threading
from collections import Counter
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable
from unicodedata import normalize

from core.config import get_settings
from core.logger import get_logger
from core.markdown_blocks import blocks, retrieval_body, split_markdown
from modules.knowledge.provider import KnowledgeProvider
from modules.knowledge.query_focus import (
    OSPF_PEER_COMMAND, compact_text, context_only_query, introductory_query, ospf_peer_lookup, protocol_names,
    passage_concepts, passage_intent, passage_query, technical_aliases, title_key, vlan_mapping_query, lookup_parts,
)

logger = get_logger("knowledge")

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_CORPUS_DIR = REPO_ROOT / "knowledge" / "corpus" / "huawei-ip"
DEFAULT_STORAGE_DIR = REPO_ROOT / ".runtime" / "local-kb"

_ASCII_WORD_RE = re.compile(r"[A-Za-z0-9_\-]{2,}")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")
_MAX_CHUNK_CHARS = 900

_K1 = 1.2
_B = 0.75
_INDEX_NAMES = {"00-index.md", "00-corpus-index.md"}
_PAGE_HEADING = re.compile(r"^### PDF 第 (\d+) 页\b", re.M)
_CHINESE_LAYOUT_SPACE = re.compile(r"(?<=[\u4e00-\u9fff])(?:[^\S\n]|\n(?!\s*\n))+(?=[\u4e00-\u9fff])")
_ENTITY_LETTER = re.compile(r"(?<![A-Za-z0-9])[A-Z](?![A-Za-z0-9])")
_NETWORK_LABEL = re.compile(
    r"(?<![A-Za-z0-9])(?:\d{1,3}(?:\.\d{1,3}){3}(?:/\d{1,2})?|"
    r"[0-9a-fA-F]{1,4}(?::[0-9a-fA-F]{0,4}){2,}(?:/\d{1,3})?|"
    r"(?:GigabitEthernet|Ethernet|GE|Eth)\s*\d+(?:/\d+){1,3}(?:\.\d+)?|"
    r"(?:VLANIF|Loopback|Area|VNI|VLAN|BD|AS)\s*\d+)(?![A-Za-z0-9])", re.I,
)
_OUTLINE = re.compile(r"(?:本章|本节|这章|本课)(?:从|介绍|主要|将|内容|包括)|"
                      r"(?:课程|课件|课文|实验|章节)目录|学习目标|章节概览|本章小节|复习题|课后练习")
_OBSERVED = re.compile(r"\bdisplay\s|\bshow\s|回显|读回|结果截图|\bEstablished\b|"
                       r"\b(?:Up|Down)\b|^\s*\|.+\|\s*$", re.I | re.M)
_VISUAL = re.compile(r"图\s*\d|表\s*\d|原图|图中|图内|图注|截图|连线|^\s*\|.+\|\s*$", re.M)
_OBSERVED_VALUES = re.compile(r"^\s*(?:[A-Za-z][\w ]{0,30}\s*:\s*\S|\|[^\r\n]*\d[^\r\n]*\|\s*$)|"
                              r"\b(?:Established|Full|Up|Down)\b|`[^`\r\n]*(?:\d|Up|Down)[^`\r\n]*`", re.I | re.M)
_INTERPRETATION = re.compile(r"表示|表示的是|概念|含义|示意|指向|分别指|另指|用于区分|"
                             r"是(?:本版|文本|路由|状态|属性|起源|标识)")
_SLASH_FIELD = re.compile(r"(?<![A-Za-z0-9])[A-Za-z][A-Za-z0-9_]{1,18}/[A-Za-z][A-Za-z0-9_]{1,18}(?![A-Za-z0-9])")
_MSTP_MAPPING_HEADER = re.compile(r"^[ \t]*Instance[ \t]+VLANs?[ \t]+Mapped[ \t]*\r?$", re.I | re.M)
_MSTP_MAPPING_ROW = re.compile(r"^[ \t]*[1-9]\d{0,3}[ \t]{2,}(\d{1,4}(?:[ \t]*,[ \t]*\d{1,4})*)[ \t]*,?[ \t]*$")


def vlan_mapping_excerpt(text: str, wanted: frozenset[int]) -> str:
    """Return one complete source table containing the requested mapped VLAN IDs."""
    if not wanted or "mapped" not in text.casefold():
        return ""
    for kind, start, stop in blocks(text):
        if kind != "fence":
            continue
        table = text[start:stop].strip()
        header = _MSTP_MAPPING_HEADER.search(table)
        if not header or not table.endswith("```") or _MSTP_MAPPING_HEADER.search(table, header.end()):
            continue
        values = Counter(int(value) for line in table[header.end():].splitlines()
                         if (row := _MSTP_MAPPING_ROW.fullmatch(line)) for value in row[1].split(","))
        if all(values[value] == 1 for value in wanted):
            return table
    return ""
_NUMBERED_ENTITY = re.compile(r"[a-z]{1,9}\d+[a-z0-9-]*")


def _frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Read this corpus's flat scalar metadata without introducing a YAML dependency."""
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return {}, text
    end = next((index for index, line in enumerate(lines[1:], 1) if line.strip() == "---"), None)
    if end is None:
        return {"ingest": "false"}, ""  # malformed admission metadata is not content
    metadata: dict[str, str] = {}
    for line in lines[1:end]:
        match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*):\s*(.*?)\s*$", line)
        if not match:
            continue
        key, value = match.groups()
        if value.startswith('"'):
            try:
                value, _ = json.JSONDecoder().raw_decode(value)
            except (ValueError, TypeError):
                continue
        elif value.startswith("'") and value.endswith("'"):
            value = value[1:-1].replace("''", "'")
        else:
            value = re.sub(r"\s+#.*$", "", value).strip()
        metadata[key] = str(value)
    return metadata, "".join(lines[end + 1:])


def _tokenize(text: str) -> list[str]:
    """Keep real token boundaries; never join Chinese across English/punctuation.

    Chinese unigrams for every sentence drowned explicit protocol terms in common
    characters. Keep isolated single characters, otherwise use contiguous bigrams.
    ASCII identifiers/numbers stay intact for command and address lookup.
    """
    lowered = text.lower()
    tokens = [token if token != "is-is" else "isis" for token in _ASCII_WORD_RE.findall(lowered)]
    for run in _CJK_RE.findall(lowered):
        if len(run) == 1:
            tokens.append(run)
        tokens.extend(run[i:i + 2] for i in range(len(run) - 1))
    return tokens


_QUESTION_TOKENS = frozenset({
    "有什", "什么", "么区", "的区", "区别", "为什", "么是", "是什",
    "哪些", "有哪", "别是", "分别", "怎么", "如何", "应该", "该怎",
    "的", "是", "有", "和", "与", "及",
})


def _query_tokens(text: str) -> list[str]:
    """Remove query-format noise, preserving original documents and user prompts.

    Unrelated exercise questions used to outrank actual protocol explanations
    because short chunks shared '有什么区别'. A negative CLI-output preference
    must not become a positive search for configuration examples.
    """
    # A named protocol should match its name, not unrelated books containing
    # only the generic classifier. Keep the question itself unchanged upstream.
    if context_only_query(text):
        return []
    text = re.sub(r"([A-Za-z][A-Za-z0-9_-]+)\s*协议", r"\1", text)
    text = re.sub(r"(?:不需要|无需|不用|不要)(?:给出|提供|写|附带|展示|包含|生成)?(?:配置|CLI|操作)?命令", "", text, flags=re.I)
    return [term for term in _tokenize(text) if term not in _QUESTION_TOKENS]


def _edition_tokens(text: str, *, query=False) -> list[str]:
    text = normalize("NFKC", text)
    text = _CHINESE_LAYOUT_SPACE.sub("", text)
    tokens = _query_tokens(text) if query else _tokenize(text)
    tokens.extend("letter=" + match.group().lower() for match in _ENTITY_LETTER.finditer(text))
    tokens.extend("concept=" + concept for concept in sorted(passage_concepts(text)))
    tokens.extend("label=" + match.group().lower() for match in _SLASH_FIELD.finditer(text))
    for match in _NETWORK_LABEL.finditer(text):
        label = compact_text(match.group())
        label = label.replace("gigabitethernet", "ge", 1) if label.startswith("gigabitethernet") else label
        label = label.replace("ethernet", "eth", 1) if label.startswith("ethernet") else label
        tokens.append("label=" + label)
    return tokens


def _passage_role(body: str):
    from core.markdown_blocks import HEADING

    lines = [line.strip() for line in body.splitlines() if line.strip()]
    prose = next((line for line in lines if not HEADING.match(line)), "")
    leading = " ".join(lines[:3])
    outline = bool(_OUTLINE.search(leading) and (_OUTLINE.search(prose) or len(prose) < 170))
    observed = bool(_OBSERVED.search(body))
    return outline, observed, observed and bool(_OBSERVED_VALUES.search(body)), bool(_VISUAL.search(body)), bool(_INTERPRETATION.search(body))


def _best_window(text: str, weights: dict[str, float], limit: int) -> tuple[float, str]:
    spans = [(kind, start, end, weights.keys() & set(_edition_tokens(text[start:end])))
             for kind, start, end in blocks(text)]
    best = (0.0, "")
    for i, (_, start, _, _) in enumerate(spans):
        seen = set()
        for kind, _, stop, terms in spans[i:]:
            if stop - start > limit:
                break
            seen.update(terms)
            if kind != "heading":
                score = sum(weights[term] for term in seen)
                if score > best[0]:
                    best = score, text[start:stop].strip()
    return best


def _ranked_window(text: str, weights: dict[str, float], limit: int = 1050) -> str:
    if len(text) <= limit or not weights:
        return text
    return _best_window(text, weights, limit)[1] or text


def _distinct_pages(ranked):
    first, continuations = [], []
    seen = set()
    for item in ranked:
        key = item[1]["page_key"]
        if key in seen:
            continuations.append(item)
        else:
            first.append(item)
            seen.add(key)
    return first + continuations


def _priority_queries(query, weights):
    runs = list(dict.fromkeys(run for run in _CJK_RE.findall(passage_query(normalize("NFKC", query))) if len(run) >= 3))
    phrases = []
    for run in runs[:12]:
        width = 4 if len(run) >= 4 else 3
        phrases.append(tuple(run[i:i + width] for i in range(min(10, len(run) - width + 1))))
    labels = tuple((term, weight) for term, weight in weights.items() if _explicit_identifier(term)
                   or (len(term) >= 3 and re.fullmatch(r"[a-z0-9_/-]+", term) and not term.isdecimal()))
    return phrases, labels


def _explicit_identifier(term: str) -> bool:
    return term.startswith(("label=", "letter=")) or bool(_NUMBERED_ENTITY.fullmatch(term))


def _priority_rank(ranked, query, weights, page_terms):
    """Retrieve focused passages by explicit labels and contiguous Chinese phrases."""
    phrases, labels = _priority_queries(query, weights)
    if not phrases and not labels:
        return ranked
    context_ranks = []
    label_weight = sum(weight for _, weight in labels) or 1.0
    phrase_count = len(phrases) or 1
    for score, chunk, passage in ranked:
        text = chunk["compact_body"]
        heading = chunk["compact_headings"]
        same_passage = sum(weight for term, weight in labels if term in chunk["counts"]) / label_weight
        same_page = sum(weight for term, weight in labels if term in page_terms.get(chunk["page_key"], ())) / label_weight
        matched_phrases = sum(any(value in text for value in group) for group in phrases) / phrase_count
        matched_headings = sum(any(value in heading for value in group) for group in phrases) / phrase_count
        focal = .55 * same_passage + .21 * same_page + .55 * matched_phrases + .25 * matched_headings
        if chunk["role"][0]:
            focal *= .65
        context_ranks.append((score, focal, chunk, passage))
    ceiling = max(item[1] for item in context_ranks)
    if not ceiling:
        return ranked
    best = ranked[0][0]
    combined = [(score + .36 * best * focal / ceiling, chunk, passage)
                for score, focal, chunk, passage in context_ranks]
    combined.sort(key=lambda item: item[0], reverse=True)
    return combined


def _read_text(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return text.lstrip("\ufeff")


def _split_chunks(text: str, max_chars: int = _MAX_CHUNK_CHARS) -> list[str]:
    _, body = _frontmatter(text.lstrip("\ufeff"))
    return split_markdown(body, max_chars)


_INSTRUCTION_LEAD = re.compile(r"^(?:[图表]\s*\d|步骤|任务|实验|操作|配置(?:要求|如下|步骤)|查看|执行|验证)")
_DEFINITION_LANGUAGE = re.compile(r"是一种|是指|简称|用于|作用是|基于|采用|主要承担")
_MECHANISM_LANGUAGE = re.compile(r"通过|建立|交换|转发|运行在|选举|决定|描述|计算|生成|维护")
_LEADING_TERM = re.compile(r"[A-Za-z][A-Za-z0-9-]*")
_DEVICE_COMMAND = re.compile(r"^\s*(?:\[[^\]\n]+\]|<[^>\n]+>)\s*(\S.*)$", re.M)
_PEER_COMMAND_LINE = re.compile(
    rf"^\s*(?:\[[^\]\n]+\]|<[^>\n]+>)?\s*{re.escape(OSPF_PEER_COMMAND)}(?:\s|$)", re.I | re.M,
)


def _learning_passages(text: str) -> tuple[list[tuple[set[str], set[str], int, str]], str]:
    explanations = []
    peer_excerpt = ""
    for kind, start, end in blocks(text):
        passage = text[start:end].strip()
        if kind == "fence" and not peer_excerpt and _PEER_COMMAND_LINE.search(passage):
            commands = _DEVICE_COMMAND.findall(passage)
            if all(command.casefold().startswith("display ") for command in commands):
                peer_excerpt = passage
        if kind != "paragraph" or len(passage) > _MAX_CHUNK_CHARS:
            continue
        lead = passage.lstrip("-*>` ")
        if _INSTRUCTION_LEAD.match(lead):
            continue
        subjects = protocol_names(passage)
        if subjects:
            definition = _DEFINITION_LANGUAGE.search(passage)
            if definition or _MECHANISM_LANGUAGE.search(passage):
                term = _LEADING_TERM.match(lead)
                opening = protocol_names(term.group()) if term else set()
                explanations.append((subjects, opening, 2 if definition else 1, passage))
    return explanations, peer_excerpt


def _choose_explanation(chunk: dict, subject: str, query: str) -> tuple[int, str]:
    asks_about_neighbors = subject == "ospf" and ("邻居" in query or "邻接" in query)
    best = (0, chunk["text"])
    for subjects, opening, quality, passage in chunk["explanations"]:
        if subject not in subjects or (asks_about_neighbors and "邻居" not in passage and "邻接" not in passage):
            continue
        score = quality + (2 if subject in opening else 0)
        if score > best[0]:
            best = (score, passage)
    return best


def _explanation_query(query: str) -> bool:
    text = re.sub(r"(?:不需要|无需|不用|不要)(?:给出|提供|写|附带|展示|包含|生成)?(?:配置|CLI|操作)?命令", "", query, flags=re.I)
    # A numerical calculation needs the actual fields and units. A generic
    # conceptual paragraph cannot replace a less prose-like worked example.
    if re.search(r"\d", text) and re.search(r"计算|估算|怎么算|算出|多长时间|多少毫秒", text):
        return False
    return not re.search(
        r"配置步骤|配置示例|配置命令|完整配置|怎么配|如何配置|回显中|输出中|哪条命令|查看命令|"
        r"实验任务|实验介绍|学习目标|目录|复习题|课后练习|思考题|"
        r"\b(?:display|show)\s+|(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?![\d.])", text, re.I,
    )


def _ordinary_edition_question(query: str) -> bool:
    """Keep literal observations and named source locators on their old path."""
    return bool(re.search(r"[？?]|为什么|为何|什么|如何|怎么|解释|代表|意味|不一定|正常|区别|是否|能不能|会有|哪", query)
                and not re.search(r"回显|读回|截图|原图|哪(?:一)?[行列]|表[里中格]|图[里中上]|\b[Rr]\d+\b", query))


def _question_content(query: str) -> str:
    """Drop reading/format instructions, never stated network conditions."""
    kept = []
    for clause in re.split(r"[，,。；;！？!?：:\n]", query):
        clause = clause.strip()
        if (re.fullmatch(r"(?:上面|前面|之前|刚才).{0,30}(?:记录|现场|工单).{0,12}放一边", clause)
                or re.fullmatch(r"(?:这次|本次)?(?:只|仅)?(?:查|看|参考|依据)(?:随包|本地|这本)?(?:教材|资料|原文)", clause)
                or re.fullmatch(r"(?:请|帮我)?(?:用.{0,8}(?:句话|句|字)(?:回答|解释)|给(?:个)?简短答案)", clause)
                or re.fullmatch(r"(?:有.{0,8}(?:依据|出处).{0,8}(?:列|标|给).{0,4}|(?:并)?给(?:能核对|可靠)的出处)", clause)):
            continue
        kept.append(clause)
    return "，".join(kept) or query


def _explanatory_headings(text: str) -> str:
    # Reading editions contain both Markdown subheadings and bold paragraph
    # leads. Chapter/navigation headers preceding the page anchor are context,
    # not the subject of every paragraph on every page in that chapter.
    page = _PAGE_HEADING.search(text)
    local = text[page.end():] if page else text
    titles = [local[start:end] for kind, start, end in blocks(local)
              if kind == "heading" and not _PAGE_HEADING.match(local[start:end])]
    titles.extend(re.findall(r"(?m)^\s*\*\*([^*\n]{2,100})\*\*", local))
    return " ".join(titles)


def _ordinary_passage_rank(ranked, query, weights, *, edition=False):
    """Prefer the requested explanation over incidental words in lab transcripts.

    The heading and prose signals come from each source, not a question/answer
    lookup. Explicit command/output requests keep the ordinary lexical ranking.
    Edition explanations use page-local headings; literal scope remains separate.
    """
    if not ranked or not weights:
        return ranked
    query_compact = compact_text(query)
    important = {term: value for term, value in weights.items() if len(term) > 1 and not term.isdecimal()}
    total = sum(important.values()) or 1
    identifiers = {term: value for term, value in important.items() if re.fullmatch(r'[a-z][a-z0-9_-]{2,}', term)}
    identifier_weight = sum(identifiers.values()) or 1
    ceiling = ranked[0][0]
    result = []
    for score, chunk, passage in ranked:
        headings, prose, code_size = [], [], 0
        for kind, start, end in blocks(chunk["text"]):
            value = chunk["text"][start:end]
            if kind == "heading":
                headings.append(value)
            elif kind == "fence":
                code_size += end - start
            else:
                prose.append(value)
        heading = _explanatory_headings(chunk["text"]) if edition else " ".join(headings)
        content = "\n".join(prose)
        heading_tokens = set(_query_tokens(heading))
        coverage = sum(value for term, value in important.items() if term in heading_tokens) / total
        identifier_coverage = sum(value for term, value in identifiers.items() if term in chunk['counts']) / identifier_weight
        phrases = {run[i:i + 4] for run in _CJK_RE.findall(heading) for i in range(len(run) - 3)}
        phrase_match = min(1.0, sum(phrase in query_compact for phrase in phrases) / 3)
        score += ceiling * (.65 * coverage + .25 * phrase_match + .8 * identifier_coverage)
        if (re.search(r"实验任务|实验介绍|实验背景|学习目标|组网介绍|课后练习|复习题|思考题", heading)
                or (edition and "缩略语" in heading)):
            score *= .55
        elif _OUTLINE.search(content[:120]):
            score *= .7
        if code_size > len(content):
            score *= .65
        if not content.strip():
            score *= .5
        result.append((score, chunk, passage))
    result.sort(key=lambda item: item[0], reverse=True)
    return result


class LocalKnowledgeProvider(KnowledgeProvider):
    """基于本地 Markdown 语料的关键词检索 provider。"""

    name = "local"

    def __init__(
        self,
        corpus_dir: str | Path | None = None,
        storage_dir: str | Path | None = None,
        top_k: int = 8,
        similarity_threshold: float = 0.2,
        workspace_slug: str = "ip-ops-kb",
        *,
        corpus_only: bool = False,
        frozen_documents: dict[str, dict] | None = None,
        frozen_page_loader: Callable[[dict], set[int]] | None = None,
    ) -> None:
        settings = get_settings() if not corpus_dir or (not storage_dir and not corpus_only) else None
        configured = corpus_dir or getattr(settings, "knowledge_corpus_dir", "") or ""
        self.corpus_dir = (Path(configured).expanduser() if configured else DEFAULT_CORPUS_DIR).resolve()
        storage = storage_dir or getattr(settings, "knowledge_local_storage", "") or DEFAULT_STORAGE_DIR
        self.storage_dir = Path(storage).expanduser().resolve()
        self.top_k = top_k
        self.similarity_threshold = similarity_threshold
        self.workspace_slug = workspace_slug
        self.corpus_only = corpus_only
        self.frozen_documents = frozen_documents
        self._frozen_page_loader = frozen_page_loader
        self._lock = threading.RLock()
        self._signature: tuple | None = None
        self._generation: str = ""
        self._chunks: list[dict[str, Any]] = []
        self._df: Counter = Counter()
        self._heading_terms: set[str] = set()
        self._page_terms: dict[tuple[int, int], set[str]] = {}
        self._ranked_count = 0
        self._avgdl: float = 0.0
        self._ordinary_count_compatible = False
        self._edition_inventory_cache: tuple[tuple, list[dict[str, Any]], int] | None = None

    # ── 索引 ─────────────────────────────────────────────────────────
    @staticmethod
    def _relative_document_id(namespace: str, relative: str) -> str:
        digest = hashlib.sha256(relative.encode("utf-8")).hexdigest()[:24]
        return f"{namespace}-{digest}"

    def _document_identity(self, path: Path) -> tuple[str, str]:
        absolute = path.resolve()
        for namespace, root in self._document_roots():
            try:
                relative = absolute.relative_to(root.resolve()).as_posix()
            except ValueError:
                continue
            return self._relative_document_id(namespace, relative), f"{namespace}/{relative}"
        raise ValueError("文档不在本地知识库目录内")

    def _document_roots(self) -> tuple[tuple[str, Path], ...]:
        roots = (("corpus", self.corpus_dir),)
        return roots if self.corpus_only else (("upload", self.storage_dir), *roots)

    @property
    def uses_bundled_corpus(self) -> bool:
        return self.corpus_dir == DEFAULT_CORPUS_DIR.resolve()

    def _scan_files(self) -> list[Path]:
        if self.frozen_documents is not None:
            return [path for relative in self.frozen_documents
                    if (path := self.corpus_dir / relative).is_file()
                    and not path.is_symlink() and path.resolve().is_relative_to(self.corpus_dir)]
        files: list[Path] = []
        for _, root in self._document_roots():
            if root and root.is_dir():
                files.extend(sorted(root.rglob("*.md")))
                files.extend(sorted(root.rglob("*.txt")))
        if self.corpus_only:
            files = [path for path in files if not path.is_symlink() and path.resolve().is_relative_to(self.corpus_dir)]
        return sorted(set(files))

    def _compute_signature(self, files: list[Path]) -> tuple:
        def stamp(path):
            try:
                stat = path.stat()
                return str(path), stat.st_mtime_ns, stat.st_size
            except OSError:
                return str(path), None, None

        base = tuple(stamp(path) for path in files)
        if self._frozen_page_loader is None or self.frozen_documents is None:
            return base
        return base + tuple(stamp(self.corpus_dir.parent / self.frozen_documents[path.relative_to(self.corpus_dir).as_posix()]["page_map"])
                            for path in files)

    def _ensure_index(self) -> None:
        files = self._scan_files()
        signature = self._compute_signature(files)
        with self._lock:
            if signature is not None and signature == self._signature:
                return
            chunks: list[dict[str, Any]] = []
            df: Counter = Counter()
            heading_terms: set[str] = set()
            page_terms: dict[tuple[int, int], set[str]] = {}
            ranked_count = ranked_length = 0
            ordinary_count_compatible = True
            for path in files:
                if path.name.lower() in _INDEX_NAMES:
                    continue
                frozen = None
                if self.frozen_documents is not None:
                    from .reader import DocumentReadError, read_bounded

                    frozen = self.frozen_documents[path.relative_to(self.corpus_dir).as_posix()]
                    try:
                        raw, _ = read_bounded(path, self.corpus_dir)
                    except DocumentReadError:
                        continue
                    if hashlib.sha256(raw).hexdigest() != frozen["sha256"]:
                        continue
                    text = raw.decode("utf-8-sig")
                    if "\r" in text or text.startswith(("\n", "\ufeff")):
                        ordinary_count_compatible = False
                else:
                    text = _read_text(path)
                if not text.strip():
                    continue
                metadata, body = _frontmatter(text.lstrip("\r\n") if frozen else text)
                if metadata.get("ingest", "true").lower() != "true":
                    continue
                try:
                    document_id, source_path = self._document_identity(path)
                except ValueError:
                    continue
                if frozen:
                    if document_id != frozen["id"]:
                        ordinary_count_compatible = False
                    document_id, source_path = frozen["id"], frozen["path"]
                allowed = self._frozen_page_loader(frozen) if frozen and self._frozen_page_loader else None
                doc_id = metadata.get("doc_id") or document_id
                title = frozen["title"] if frozen else metadata.get("title") or path.stem
                for seq, chunk in enumerate(_split_chunks(body)):
                    passage = retrieval_body(chunk)
                    tokens = _tokenize(passage)
                    if not tokens:
                        continue
                    evidence_page = not frozen
                    if frozen:
                        tokens = _edition_tokens(passage)
                    counts = Counter(tokens)
                    explanations, peer_excerpt = _learning_passages(chunk)
                    chunks.append({
                        "id": f"{document_id}#{seq}",
                        "document_id": document_id,
                        "doc_id": doc_id,
                        "path": str(path),
                        "source_path": source_path,
                        "filename": path.name,
                        "title": title,
                        "metadata": metadata,
                        "text": chunk,
                        "counts": counts,
                        "length": len(tokens),
                        "explanations": explanations,
                        "peer_excerpt": peer_excerpt,
                    })
                    if frozen:
                        page = _PAGE_HEADING.search(chunk)
                        physical_page = int(page[1]) if page else None
                        page_key = (frozen["book"], physical_page) if physical_page else None
                        evidence_page = bool(physical_page and (allowed is None or physical_page in allowed))
                        heading_text = "\n".join(passage[start:end] for kind, start, end in blocks(passage)
                                                 if kind == "heading" and not _PAGE_HEADING.match(passage[start:end]))
                        chunks[-1].update(page=physical_page, evidence_page=evidence_page, page_key=page_key, role=_passage_role(passage),
                                          compact_body=compact_text(passage), compact_title=title_key(title),
                                          compact_headings=compact_text(heading_text))
                        if evidence_page:
                            page_terms.setdefault(page_key, set()).update(counts)
                    if evidence_page:
                        for kind, start, end in blocks(chunk):
                            if kind == 'heading' and (not frozen or not _PAGE_HEADING.match(chunk[start:end])):
                                heading_terms.update(_query_tokens(chunk[start:end]))
                        if frozen:
                            heading_terms.update(_query_tokens(_explanatory_headings(chunk)))
                        df.update(counts.keys())
                        ranked_count += 1
                        ranked_length += len(tokens)
            self._chunks = chunks
            self._df = df
            self._heading_terms = heading_terms
            self._page_terms = page_terms
            self._ranked_count = ranked_count
            self._avgdl = ranked_length / ranked_count if ranked_count else 0.0
            self._ordinary_count_compatible = ordinary_count_compatible
            self._signature = signature
            self._generation = hashlib.sha256(repr(signature).encode()).hexdigest() if signature is not None else ""
            logger.info(
                "local_kb_index_built",
                files=len(files),
                chunks=len(chunks),
                corpus_dir=str(self.corpus_dir),
            )

    def _weights(self, query_tokens: list[str], total: int) -> dict[str, float]:
        return {token: (.75 if token.startswith("concept=") else 1.0)
                * math.log1p((total - self._df[token] + 0.5) / (self._df[token] + 0.5))
                for token in sorted(set(query_tokens)) if token in self._df}

    def _identifier_variants(self, tokens):
        """Match separator spelling and a stated abbreviated field to source forms.

        This only expands retrieval tokens; quotations and explicit lookups are
        unchanged. Every added form must actually occur in this source index.
        """
        variants = set()
        identifiers = [term for term in self._df if re.fullmatch(r'[a-z][a-z0-9_-]+', term)]
        for token in set(tokens):
            if not re.fullmatch(r'[a-z][a-z0-9]*[_-][a-z][a-z0-9_-]*', token):
                continue
            key = re.sub(r'[_-]', '', token)
            found = []
            for term in identifiers:
                other = re.sub(r'[_-]', '', term)
                if other == key or (len(key) >= 6 and other.startswith(key) and len(other) <= len(key) + 6):
                    found.append(term)
            variants.update(sorted(found, key=lambda term: (len(term), term))[:6])
        return variants

    def _comparison_subjects(self, query: str) -> tuple[str, str] | tuple[()]:
        """Recognize one explicit pair using this corpus's heading vocabulary."""
        titles, phrases, pages, _ = lookup_parts(query)
        if titles or phrases or pages:
            return ()
        if not re.search(r"区别|差别|不同|对比|比较|分别|记混|区分|各.{0,4}(?:怎么|如何)", query):
            return ()
        word = r"[a-zA-Z][a-zA-Z0-9_-]{1,30}|[\u4e00-\u9fff]{2,20}"

        def subject(value, left):
            if value.isascii():
                term = value.casefold()
                return term if term in self._df else ""
            # A conversational prefix/suffix is not part of the technical noun.
            for size in range(min(10, len(value)), 1, -1):
                term = value[-size:] if left else value[:size]
                if set(_query_tokens(term)) <= self._heading_terms:
                    return term
            return ""

        pairs = set()
        for match in re.finditer(rf"({word})\s*(?:和|与|及|、)\s*({word})", query):
            if re.search(r"和|与|及|、", match[1] + match[2]):
                return ()
            left, right = subject(match[1], True), subject(match[2], False)
            if left and right and left != right and left not in right and right not in left:
                pairs.add(tuple(sorted((left, right))))
        return next(iter(pairs)) if len(pairs) == 1 else ()

    def _heading_passage_rank(self, ranked, query, lexical_weights):
        """Keep one literal leaf-subject explanation beside broad context hits.

        Only a short source heading whose leading subject occurs in the query
        qualifies. Chapter names and long scenario headings are too broad.
        A prose/table block must also support question words beyond that subject.
        """
        if not ranked or not _ordinary_edition_question(query) or any(lookup_parts(query)[:3]):
            return ranked
        question = compact_text(query)
        qualified = []
        subjects = set()
        for rank, (_, chunk, _) in enumerate(ranked):
            parts = [(kind, chunk["text"][a:b]) for kind, a, b in blocks(chunk["text"])]
            headings = [value for kind, value in parts if kind == "heading"]
            heading = headings[-1] if headings else ""
            if re.search(r"配置|实验|目录|学习目标|思考题|复习题|缩略语", heading):
                continue
            title = re.sub(r"^\s*#+\s*(?:\d+(?:\.\d+)*[.、：:]?\s*)?", "", heading)
            compact = compact_text(title)
            anchors = {compact[:size] for size in range(4, min(len(compact), 10) + 1)
                       if _CJK_RE.fullmatch(compact[:size]) and compact[:size] in question}
            mixed = re.match(r"([\u4e00-\u9fff]{1,6})\s*([a-zA-Z][a-zA-Z0-9_-]{1,20})", title)
            if mixed and (subject := compact_text(mixed[0])) in question:
                anchors.add(subject)
            anchors = {value for value in anchors if len(compact) - len(value) <= 6}
            if not anchors:
                continue
            subject = max(anchors, key=len)
            subjects.add(subject)
            detail = set(lexical_weights) - set(_query_tokens(subject))
            if not any(kind not in {"heading", "fence"} and len(body) > 40
                       and not _OUTLINE.search(body[:120])
                       and detail.intersection(_query_tokens(body))
                       and re.search(r"[:：]|用于|通过|是指|是一种|将|把|会", body)
                       for kind, body in parts):
                continue
            qualified.append((len(subject), self._score(lexical_weights, chunk), -rank, rank))
        if len(subjects) != 1 or not qualified or (selected := max(qualified)[-1]) == 0:
            return ranked
        _, chunk, passage = ranked[selected]
        return [(ranked[0][0] * 1.01, chunk, passage), *ranked[:selected], *ranked[selected + 1:]]

    def _comparison_passage_rank(self, ranked, query, lexical_weights):
        """Keep one joint explanatory passage, not two merely matching names.

        A pair needs corpus-backed headings, a coherent prose/table block and
        question vocabulary beyond the names. Uncertain cases keep their order.
        The original lexical score resolves ties between qualified passages.
        """
        pair = self._comparison_subjects(query)
        if not pair or not ranked:
            return ranked
        pair_tokens = set(_query_tokens(" ".join(pair)))
        detail = set(_query_tokens(query)) - pair_tokens
        context = {term for term in detail if re.fullmatch(r"[a-z][a-z0-9_-]{2,}", term) and term in self._df}
        qualified = []
        for rank, (_, chunk, _) in enumerate(ranked):
            heading = " ".join(chunk["text"][a:b] for kind, a, b in blocks(chunk["text"]) if kind == "heading").casefold()
            if re.search(r"学习目标|目录|课程概览|章节列表|缩略语|思考题|复习题", heading):
                continue
            if context and not context.intersection(set(chunk["counts"]) | set(_query_tokens(heading))):
                continue
            in_heading = [term in heading for term in pair]
            for kind, start, end in blocks(chunk["text"]):
                if kind in {"heading", "fence"}:
                    continue
                body = chunk["text"][start:end].casefold()
                in_body = [term in body for term in pair]
                if (len(body) < 40 or not any(in_body)
                        or _OUTLINE.search(body[:120])
                        or not all(h or b for h, b in zip(in_heading, in_body))
                        or not detail.intersection(_query_tokens(body))
                        or not re.search(r"[:：]|用于|是指|通过|不同|相比|分别|则|会|将|把", body)):
                    continue
                qualified.append((all(in_heading), self._score(lexical_weights, chunk), -rank, rank))
                break
        if not qualified:
            return ranked
        selected = max(qualified)[-1]
        if selected == 0:
            return ranked
        _, chunk, passage = ranked[selected]
        promoted = (ranked[0][0] * 1.01, chunk, passage)
        return [promoted, *ranked[:selected], *ranked[selected + 1:]]

    def _score(self, weights: dict[str, float], chunk: dict[str, Any]) -> float:
        if not weights or not chunk["counts"] or self._avgdl <= 0:
            return 0.0
        score = 0.0
        norm = _K1 * (1 - _B + _B * chunk["length"] / self._avgdl)
        for token, idf in weights.items():
            tf = chunk["counts"].get(token, 0)
            if tf:
                score += idf * (tf * (_K1 + 1)) / (tf + norm)
        return score

    def _passage_score(self, score, weights, total_weight, chunk, intent):
        if score <= 0 or not weights:
            return score
        wants_overview, wants_observation, wants_visual, wants_interpretation = intent
        overview, observation, observed_values, visual, interpretation = chunk["role"]
        tokens = chunk["counts"]
        page_tokens = self._page_terms.get(chunk["page_key"], ())
        same_passage = nearby = 0.0
        for term, weight in weights.items():
            if term in tokens:
                same_passage += weight
            elif term in page_tokens:
                nearby += weight
        score = score * (1 + .25 * same_passage / total_weight) + .12 * nearby
        if overview and not wants_overview:
            score *= .68
        if wants_interpretation and interpretation:
            score *= 1.23
        elif wants_observation and observation and not wants_interpretation:
            score *= 1.3 if observed_values else 1.12
        if wants_visual and visual:
            score *= 1.12
        return score

    def improve_page_excerpt(self, body: str, current: str, query: str) -> str:
        if vlan_mapping_excerpt(current, vlan_mapping_query(query)):
            return current
        query_tokens = _edition_tokens(passage_query(query), query=True)
        with self._lock:
            weights = self._weights(query_tokens, self._ranked_count)
        if len(weights) < 4:
            return current
        current_terms = set(weights).intersection(_edition_tokens(current))
        current_score = sum(weights[term] for term in current_terms)
        score, candidate = _best_window(body, weights, 1050)
        if score > current_score:
            current_ids = {term for term in current_terms if _explicit_identifier(term)}
            expanded_ids = {term for term in set(weights).intersection(_edition_tokens(candidate)) if _explicit_identifier(term)}
            if not current_ids.issubset(expanded_ids):
                return current
            if current_ids < expanded_ids:
                return candidate
        if score <= max(current_score + 1.0, current_score * 1.15):
            return current
        return candidate

    def topical_hits(self, query: str, hits: list[dict]) -> list[dict]:
        """Keep same-edition semantic candidates with visible topical support."""
        query_tokens = _edition_tokens(passage_query(query), query=True)
        with self._lock:
            weights = self._weights(query_tokens, self._ranked_count)
        if not weights:
            return []
        subjects = protocol_names(query)
        identifiers = {term for term in weights if term.startswith("label=")}
        applicable = []
        minimum_weight = .26 * sum(weights.values())
        for hit in hits:
            body = hit["text"]
            if subjects and not subjects.intersection(protocol_names(body + " " + hit.get("title", ""))):
                continue
            shared = set(weights).intersection(_edition_tokens(retrieval_body(body)))
            if identifiers and not identifiers.intersection(shared):
                continue
            if len(shared) >= min(2, len(weights)) and sum(weights[term] for term in shared) >= minimum_weight:
                applicable.append(hit)
        return applicable

    # ── KnowledgeProvider 接口 ───────────────────────────────────────
    async def health_check(self) -> dict[str, Any]:
        await asyncio.to_thread(self._ensure_index)
        available = bool(self._ranked_count)
        return {
            "available": available,
            "provider": self.name,
            "base_url": str(self.corpus_dir),
            "document_count": len({item["path"] for item in self._chunks}),
            "chunk_count": len(self._chunks),
            "mode": "keyword-bm25",
        }

    async def get_workspace(self, workspace_id: str | None = None) -> dict[str, Any]:
        await asyncio.to_thread(self._ensure_index)
        return {
            "id": workspace_id or self.workspace_slug,
            "name": self.workspace_slug,
            "document_count": len({item["path"] for item in self._chunks}),
            "chunk_count": len(self._chunks),
        }

    async def list_documents(self, workspace_id: str | None = None) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self._list_documents)

    def shares_frozen_corpus(self, frozen: LocalKnowledgeProvider) -> bool:
        return (self.frozen_documents is None and not self.corpus_only and frozen.frozen_documents is not None
                and self.corpus_dir == frozen.corpus_dir and not self.storage_dir.is_relative_to(self.corpus_dir)
                and not self.corpus_dir.is_relative_to(self.storage_dir)
                and all(Path(path).suffix in {".md", ".txt"} and self._relative_document_id("corpus", path) == record["id"]
                        for path, record in frozen.frozen_documents.items()))

    def can_supply_workspace_counts(self, document_count: int) -> bool:
        # The regular reader normalizes line endings before splitting chunks.
        return (self.frozen_documents is not None and self._ordinary_count_compatible
                and document_count == len(self.frozen_documents))

    async def edition_inventory(self, frozen: LocalKnowledgeProvider) -> tuple[list[dict[str, Any]], int]:
        """Read regular provider rows outside a separately indexed frozen edition."""
        verified = {self.corpus_dir / relative: row["id"] for relative, row in frozen.frozen_documents.items()}
        return await asyncio.to_thread(self._edition_inventory, verified)

    def _edition_inventory(self, verified: dict[Path, str]) -> tuple[list[dict[str, Any]], int]:
        files = [path for path in self._scan_files() if path not in verified and path.name.lower() not in _INDEX_NAMES]
        indexed_ids = frozenset(verified.values())
        signature = (indexed_ids, self._compute_signature(files))
        with self._lock:
            cached = self._edition_inventory_cache
            if cached is not None and cached[0] == signature:
                return cached[1], cached[2]
            documents, chunk_count = self._read_inventory(files, indexed_ids)
            self._edition_inventory_cache = (signature, documents, chunk_count)
            return documents, chunk_count

    def _read_inventory(self, files: list[Path], indexed_ids: frozenset[str]) -> tuple[list[dict[str, Any]], int]:
        documents = []
        chunk_count = 0
        for path in files:
            try:
                identifier, source_path = self._document_identity(path)
            except ValueError:
                continue
            if identifier in indexed_ids:
                # A second path to an indexed source can contribute another ordinary row.
                raise ValueError("The frozen source is also visible through an alternate local path.")
            text = _read_text(path)
            if not text.strip():
                continue
            metadata, body = _frontmatter(text)
            if metadata.get("ingest", "true").lower() != "true":
                continue
            chunks = sum(bool(_tokenize(retrieval_body(chunk))) for chunk in _split_chunks(body))
            if chunks:
                chunk_count += chunks
                documents.append(self._document_row(path, identifier, metadata.get("doc_id") or identifier,
                                                     metadata.get("title") or path.stem, source_path, metadata))
        return documents, chunk_count

    async def read_document(self, workspace_id: str | None, document: dict) -> dict:
        return await asyncio.to_thread(self._read_document, document)

    def _read_document(self, document: dict) -> dict:
        from .reader import DocumentReadError, document_payload, read_bounded
        # This record comes from the current provider list, never request data.
        # Validate its exact identity without rescanning all 135 files per row.
        path = Path(document.get('path') or '')
        try:
            identity, _ = self._document_identity(path)
        except ValueError as exc:
            raise DocumentReadError('source_unavailable', '持久源文件身份不可核验。') from exc
        if identity != str(document['id']):
            raise DocumentReadError('source_unavailable', '持久源文件身份已变化，请刷新目录。')
        root = self.storage_dir if str(document['id']).startswith('upload-') else self.corpus_dir
        raw, modified = read_bounded(path, root)
        payload = document_payload(document, raw, modified, 'local_source')
        payload["bundled"] = identity.startswith("corpus-") and self.uses_bundled_corpus
        return payload

    def _list_documents(self) -> list[dict[str, Any]]:
        self._ensure_index()
        by_path: dict[str, dict[str, Any]] = {}
        for item in self._chunks:
            by_path.setdefault(item["path"], item)
        return [self._document_row(Path(path), item["document_id"], item["doc_id"], item["title"],
                                   item["source_path"], item["metadata"])
                for path, item in sorted(by_path.items())]

    @staticmethod
    def _document_row(path, identifier, doc_id, title, source_path, metadata):
        try:
            stat = path.stat()
            size = stat.st_size
            created = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat()
        except OSError:
            size = 0
            created = None
        return {"id": identifier, "doc_id": doc_id, "filename": path.name, "title": title,
                "source_path": source_path, "metadata": metadata, "size": size,
                "status": "ready", "created_at": created, "path": str(path)}

    async def upload_document(
        self,
        workspace_id: str | None,
        filename: str,
        content: bytes,
        content_type: str | None = None,
    ) -> dict[str, Any]:
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        target = self.storage_dir / Path(filename).name
        target.write_bytes(content)
        self._signature = None  # 触发重建
        self._edition_inventory_cache = None
        document_id, _ = self._document_identity(target)
        return {"id": document_id, "filename": target.name, "status": "ready", "stored_at": str(target)}

    async def delete_document(self, workspace_id: str | None, document_id: str) -> dict[str, Any]:
        if document_id.startswith("corpus-"):
            return {"deleted": [], "status": "forbidden", "error": "教材语料由源仓同步维护，不能通过上传文档接口删除"}
        if document_id.startswith("upload-"):
            target = next((path for path in self._scan_files()
                           if self._document_identity(path)[0] == document_id), None)
            if target is None:
                return {"deleted": [], "status": "not_found"}
            target = target.resolve()
        else:
            # Compatibility with previously returned upload filename IDs.
            if Path(document_id).name != document_id:
                return {"deleted": [], "status": "forbidden"}
            target = (self.storage_dir / document_id).resolve()
        # 只允许删除本地知识库目录内的文件，语料仓由 sync-corpus 管理
        try:
            target.relative_to(self.storage_dir.resolve())
        except ValueError:
            return {"deleted": [], "status": "forbidden", "error": "只能删除本地上传目录内的文档"}
        if target.is_file():
            target.unlink()
            self._signature = None
            self._edition_inventory_cache = None
            return {"deleted": [document_id], "status": "ok"}
        return {"deleted": [], "status": "not_found"}

    async def search(
        self,
        query: str,
        workspace_id: str | None = None,
        top_k: int = 4,
    ) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self._search, query, top_k)

    def _search(self, query: str, top_k: int) -> list[dict[str, Any]]:
        # Keep the BM25 corpus, document frequencies and average length from one
        # index generation while concurrent requests may trigger a rebuild.
        with self._lock:
            return self._search_locked(query, top_k)

    async def search_pages(self, query, top_k, *, document_ids=None, pages=None, phrases=()):
        """Report whether this frozen source has verified text, even for a miss."""
        def search():
            with self._lock:
                self._ensure_index()
                return bool(self._ranked_count), self._search_locked(
                    query, top_k, document_ids=document_ids, pages=pages, phrases=phrases, ready=True,
                )

        return await asyncio.to_thread(search)

    def _search_locked(self, query: str, top_k: int, *, document_ids=None, pages=None, phrases=(), ready=False,
                       natural_ranking=True) -> list[dict[str, Any]]:
        peer_lookup = ospf_peer_lookup(query or "") or (query or "").strip().casefold() == OSPF_PEER_COMMAND
        alias = OSPF_PEER_COMMAND if peer_lookup else technical_aliases(query or "")
        query_text = f"{query} {alias}" if alias else query or ""
        natural_question = (natural_ranking and ready and self.frozen_documents is not None
                            and document_ids is None and not (pages or phrases)
                            and _ordinary_edition_question(query) and _explanation_query(query))
        if natural_question:
            query_text = _question_content(query_text)
        query_tokens = _edition_tokens(passage_query(query_text), query=True) if ready and not phrases else _query_tokens(query_text)
        if not query_tokens and not (ready and (pages or document_ids or phrases)):
            return []
        if not ready:
            self._ensure_index()
        total = self._ranked_count
        if not total:
            return []
        if natural_question:
            query_tokens.extend(self._identifier_variants(query_tokens))
        weights = self._weights(query_tokens, total)
        lexical_weights = weights
        intent = passage_intent(query) if ready else None
        protocols = protocol_names(query)
        short_subject = next(iter(protocols)) if not alias and len(protocols) == 1 and len(set(query_tokens)) <= 6 and len(query) <= 22 else None
        prefer_explanation = short_subject is not None and introductory_query(query)
        ordinary_explanation = ((self.frozen_documents is None or natural_question)
                                and not (peer_lookup or prefer_explanation) and _explanation_query(query))
        if ordinary_explanation:
            # Source headings identify recurring subject vocabulary without a
            # fixed topic list. Narrative wording and incidental example numbers
            # should not outrank the requested explanation.
            weights = {term: value * (.15 if term.isdecimal() else 1 if term in self._heading_terms else .35)
                       for term, value in weights.items()}
        total_weight = sum(weights.values())
        scored = []
        literals = tuple(compact_text(phrase) for phrase in phrases)
        vlan_ids = vlan_mapping_query(query) if ready and not literals else frozenset()
        natural = compact_text(query) if ready and not literals and not prefer_explanation else ""
        if len(natural) < 4:
            natural = ""
        for chunk in self._chunks:
            if self.frozen_documents is not None and not chunk.get("evidence_page"):
                continue
            if document_ids is not None and chunk["document_id"] not in document_ids:
                continue
            if pages and not pages[0] <= chunk["page"] <= pages[1]:
                continue
            body = chunk.get("compact_body", "")
            exact = sum(phrase in body for phrase in literals)
            if literals and not exact:
                continue
            score = self._score(weights, chunk) if query_tokens else 1.0
            if ready and not literals:
                score = self._passage_score(score, weights, total_weight, chunk, intent)
            mapping = vlan_mapping_excerpt(chunk["text"], vlan_ids)
            if score > 0 or exact or mapping:
                matches_subject = short_subject and short_subject in chunk["counts"]
                title_match = bool(matches_subject and short_subject in protocol_names(chunk["title"]))
                title_match = title_match or bool(natural and natural in chunk.get("compact_title", ""))
                scored.append((score, title_match, exact or int(bool(natural and natural in body)), chunk, mapping))
        if not scored:
            return []
        weight = max(score for score, *_ in scored) or 1.0
        ranked = []
        for score, preferred, exact, chunk, mapping in scored:
            passage = chunk["text"]
            if exact:
                score += exact * weight * 8
            else:
                if preferred:
                    score += weight
                if prefer_explanation and short_subject in chunk["counts"]:
                    explanation, passage = _choose_explanation(chunk, short_subject, query)
                    score += explanation * weight
            if not exact and peer_lookup and chunk["peer_excerpt"]:
                score += weight * 2
                passage = chunk["peer_excerpt"]
            if mapping:
                score += weight * 3
                passage = mapping
            ranked.append((score, chunk, passage))
        ranked.sort(key=lambda item: item[0], reverse=True)
        if ordinary_explanation:
            ranked = _ordinary_passage_rank(ranked, query_text if natural_question else query, weights, edition=natural_question)
            if self.frozen_documents is None:
                ranked = self._heading_passage_rank(ranked, query, lexical_weights)
                ranked = self._comparison_passage_rank(ranked, query, lexical_weights)
        if ready and len(weights) > 4 and not (literals or peer_lookup or prefer_explanation):
            ranked = _priority_rank(ranked, query_text if natural_question else query, weights, self._page_terms)
        best = ranked[0][0]
        if ready and not literals:
            ranked = _distinct_pages(ranked)
        limit = top_k or self.top_k
        results: list[dict[str, Any]] = []
        for score, chunk, passage in ranked[:limit]:
            normalized = round(score / best, 4) if best else 0.0
            if normalized < self.similarity_threshold and results:
                continue
            if ready and not literals and passage == chunk["text"]:
                passage = _ranked_window(passage, weights)
            result = {
                "id": chunk["id"],
                "doc_id": chunk["doc_id"],
                "document_id": chunk["document_id"],
                "source_path": chunk["source_path"],
                "corpus_generation": self._generation,
                "metadata": dict(chunk["metadata"]),
                "filename": chunk["filename"],
                "title": chunk["title"],
                "text": passage,
                "score": normalized,
                "score_kind": "relative_within_query",
            }
            if self.frozen_documents is not None:
                result["page"] = chunk["page"]
            results.append(result)
        if natural_question:
            # Explanation ranking must not erase useful conditional/example
            # evidence. Interleave the original lexical channel, deduplicated
            # by source page; exact locators never take this branch.
            lexical = self._search_locked(query, limit, ready=True, natural_ranking=False)
            merged, seen = [], set()
            for index in range(max(len(results), len(lexical))):
                for channel in (results, lexical):
                    if index >= len(channel):
                        continue
                    hit = channel[index]
                    identity = (hit["document_id"], hit.get("page"))
                    if identity not in seen:
                        seen.add(identity)
                        merged.append(hit)
            return merged[:limit]
        return results

    async def ask(
        self,
        question: str,
        workspace_id: str | None = None,
        top_k: int = 4,
    ) -> dict[str, Any]:
        sources = await self.search(question, workspace_id, top_k)
        return {
            "question": question,
            "answer": "",  # 本地 provider 不生成答案，由上层 LLM 基于 sources 生成
            "sources": sources,
            "workspace": workspace_id or self.workspace_slug,
            "provider": self.name,
            "status": "ok" if sources else "degraded",
        }


@lru_cache(maxsize=4)
def get_local_provider(corpus_dir: str | None, top_k: int, similarity_threshold: float,
                       workspace_slug: str) -> LocalKnowledgeProvider:
    """Bounded process cache; file signatures still refresh edited corpus files."""
    return LocalKnowledgeProvider(corpus_dir=corpus_dir, top_k=top_k,
                                  similarity_threshold=similarity_threshold, workspace_slug=workspace_slug)


@lru_cache(maxsize=4)
def get_bundled_corpus_provider(root: Path) -> LocalKnowledgeProvider:
    """A separate index never scans the configurable corpus or upload directory."""
    return LocalKnowledgeProvider(corpus_dir=root, corpus_only=True)
