"""Use the BGE tokenizer for passage boundaries and jieba for FTS terms."""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cache
from itertools import accumulate
from pathlib import Path
from typing import TYPE_CHECKING

from seekfolio.config import checkout_data_dir, installed_data_dir
from seekfolio.documents import EXTENSIONS, Section, line_location

if TYPE_CHECKING:
    import jieba
    from tokenizers import BertWordPieceTokenizer

MAX_MODEL_TOKENS = 512
PASSAGE_TOKENS = 384
PASSAGE_OVERLAP = 48
VOCAB_PATH = Path(__file__).with_name("resources") / "bge-vocab.txt"
_SUFFIXES = "|".join(re.escape(ext) for ext in sorted(EXTENSIONS, key=len, reverse=True))
_TECHNICAL = re.compile(
    r"[a-z][a-z0-9_]*(?:[+#]+|(?:/[a-z][a-z0-9_]*)+)"
    rf"|(?:{_SUFFIXES})(?![a-z0-9_])|[a-z0-9_]+",
    re.IGNORECASE | re.ASCII,
)
_STOP_WORDS = frozenset(
    "的 了 是 吗 什么 请 如何 怎么 哪些 可以 为 与 和 在 该 有 一种 需要".split()
)
_QUERY_STOP_WORDS = _STOP_WORDS | frozenset(
    "呢 吧 啊 呀 怎样 哪个 哪里 哪儿 为什么 为啥 能否 能不能 还能 及 或 把 被 从 到 对 于 这 那 "
    "一个 一些 想要 帮我 查找 找一下 找一张 找 一下 关于 相关 东西 多久 多少 去 后 时 人".split()
)


@dataclass(frozen=True, slots=True)
class TextChunk:
    start: int
    end: int
    location: str
    terms: str


@cache
def bge_tokenizer() -> BertWordPieceTokenizer:
    from tokenizers import BertWordPieceTokenizer

    return BertWordPieceTokenizer(str(VOCAB_PATH), lowercase=False)


@cache
def _jieba_tokenizer() -> jieba.Tokenizer:
    import jieba

    directory = (checkout_data_dir() or installed_data_dir()) / "cache" / "jieba"
    directory.mkdir(parents=True, exist_ok=True)
    tokenizer = jieba.Tokenizer()
    tokenizer.tmp_dir = str(directory)
    return tokenizer


def _terms(text: str, *, precise: bool = False) -> Iterator[str]:
    tokenizer = _jieba_tokenizer()
    cut = tokenizer.cut if precise else tokenizer.cut_for_search
    previous = 0
    for match in _TECHNICAL.finditer(text):
        yield from cut(text[previous : match.start()])
        yield match.group()
        previous = match.end()
    yield from cut(text[previous:])


def keyword_terms(text: str, *, precise: bool = False) -> Iterator[str]:
    for word in _terms(text.casefold(), precise=precise):
        if word not in _STOP_WORDS and any(character.isalnum() for character in word):
            # FTS5 must see one token even when the term contains punctuation.
            yield "t" + word.encode("utf-8").hex()


def significant_terms(query: str) -> tuple[str, ...]:
    folded = query.casefold()
    filtered = [
        "t" + word.encode("utf-8").hex()
        for word in _terms(folded, precise=True)
        if word not in _QUERY_STOP_WORDS and any(character.isalnum() for character in word)
    ]
    if filtered:
        return tuple(dict.fromkeys(filtered))[:64]
    return tuple(dict.fromkeys(keyword_terms(query, precise=True)))[:64]


def highlight_terms(query: str, *, segment: bool = True) -> tuple[str, ...]:
    cleaned = query.strip()
    if not cleaned:
        return ()
    candidates: list[str] = [cleaned]
    for piece in cleaned.replace("/", " ").replace("\\", " ").split():
        folded = piece.casefold()
        if folded not in _QUERY_STOP_WORDS and any(character.isalnum() for character in piece):
            candidates.append(piece)
    for piece in cleaned.split():
        folded = piece.casefold()
        if folded not in _QUERY_STOP_WORDS and any(character.isalnum() for character in piece):
            candidates.append(piece)
    if segment:
        for word in _terms(cleaned.casefold(), precise=True):
            if word not in _QUERY_STOP_WORDS and any(character.isalnum() for character in word):
                candidates.append(word)
    seen: set[str] = set()
    ordered: list[str] = []
    for word in sorted(candidates, key=len, reverse=True):
        key = word.casefold()
        if key not in seen:
            seen.add(key)
            ordered.append(word)
    return tuple(ordered[:64])


def highlight_pattern(query: str, *, segment: bool = True) -> re.Pattern[str] | None:
    terms = highlight_terms(query, segment=segment)
    if not terms:
        return None
    return re.compile("|".join(map(re.escape, terms)), flags=re.IGNORECASE)


def matched_excerpt(text: str, pattern: re.Pattern[str] | None, max_chars: int = 160) -> str:
    stripped = text.strip()
    if len(stripped) <= max_chars or pattern is None:
        return stripped[:max_chars]
    matches = list(pattern.finditer(stripped))
    if not matches:
        return stripped[:max_chars]
    best_start = 0
    best_score = -1
    for match in matches[:32]:
        window_start = max(0, match.start() - max_chars // 4)
        window_end = min(len(stripped), window_start + max_chars)
        window_start = max(0, window_end - max_chars)
        score = sum(
            1
            for candidate in matches
            if candidate.start() >= window_start and candidate.end() <= window_end
        )
        if score > best_score:
            best_score = score
            best_start = window_start
    start = best_start
    if start > 0:
        first_in_window = next(
            (candidate.start() for candidate in matches if candidate.start() >= start),
            min(len(stripped), start + max_chars),
        )
        limit = min(first_in_window, start + 24)
        boundary = max(
            stripped.rfind("\n", start, limit),
            stripped.rfind("。", start, limit),
            stripped.rfind(" ", start, limit),
        )
        if boundary >= start:
            start = boundary + 1
    end = min(len(stripped), start + max_chars)
    return stripped[start:end].strip()


def catalog_terms(value: str) -> str:
    separated = value.replace("/", " ").replace("\\", " ")
    terms = list(keyword_terms(separated))
    if "_" in separated:
        terms.extend(keyword_terms(separated.replace("_", " ")))
    return " ".join(dict.fromkeys(terms))


def _ranges(text: str) -> Iterator[tuple[int, int]]:
    tokenizer = bge_tokenizer()
    offsets = tokenizer.encode(text, add_special_tokens=False).offsets
    if len(offsets) <= PASSAGE_TOKENS:
        yield 0, len(text)
        return
    first = 0
    while first < len(offsets):
        last = min(first + PASSAGE_TOKENS, len(offsets))
        start = offsets[first][0] if first else 0
        end = offsets[last][0] if last < len(offsets) else len(text)
        # Re-encoding a slice can change how a word at its boundary is split.
        while len(tokenizer.encode(text[start:end], add_special_tokens=False).ids) > PASSAGE_TOKENS:
            last -= 8
            end = offsets[last][0]
        if end > start:
            yield start, end
        if last == len(offsets):
            break
        first = max(first + 1, last - PASSAGE_OVERLAP)


def split_section(section: Section) -> list[TextChunk]:
    line_ends = list(accumulate(map(len, section.text.splitlines(keepends=True))))
    result = []
    for start, end in _ranges(section.text):
        raw = section.text[start:end]
        if not raw.strip():
            continue
        location = section.location
        if section.first_line is not None:
            first = start + len(raw) - len(raw.lstrip())
            last = start + len(raw.rstrip()) - 1
            location = line_location(
                section.first_line + bisect_right(line_ends, first),
                section.first_line + bisect_right(line_ends, last),
            )
        result.append(TextChunk(start, end, location, " ".join(keyword_terms(raw))))
    return result
