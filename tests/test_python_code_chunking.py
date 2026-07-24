"""Code-aware chunking: Python top-level definitions become chunk boundaries
instead of raw word counts, using the real parser (`ast`) rather than asking
an LLM whether source code "contains a second broad topic" -- the wrong tool
for source code (session transcript: "I can't be running a semantic chunker
before I do the semantic chunking... this is JavaScript code... this is
Python code").

These tests exercise `sandbox/code/*.py`, the same fixtures the retrieval
benchmark (`tests/test_code_retrieval_benchmark.py`) uses.
"""
from __future__ import annotations

import re
from pathlib import Path

from s13code.core.memory.chunking import _python_boundaries, semantic_chunks
from s13code.core.memory.embeddings import DeterministicEmbedder

FIXTURES = Path(__file__).resolve().parent.parent / "sandbox" / "code"


def _chunk(name: str):
    text = (FIXTURES / name).read_text(encoding="utf-8")
    return text, semantic_chunks(text, DeterministicEmbedder(), preprocess=False)


def test_python_source_is_auto_detected_and_uses_the_definition_segmenter():
    text, chunks = _chunk("queue_service.py")
    assert chunks, "expected at least one chunk"
    assert all(chunk.segmentation["mode"] == "python_definition_segmenter" for chunk in chunks)
    # A plain-English document must be completely unaffected: it does not
    # parse as Python, so `_python_boundaries` is None and the existing
    # heading-fallback path is untouched.
    assert _python_boundaries("Cricket is played between two teams.") is None


def test_chunks_cover_every_word_exactly_once_with_no_overlap():
    for name in ("queue_service.py", "auth_service.py", "cache_service.py"):
        text, chunks = _chunk(name)
        # No loss, no duplication: every original word appears in exactly
        # one chunk (mirrors the coverage check already used for prose in
        # test_rohan_semantic_chunking.py).
        assert sum(len(chunk.text.split()) for chunk in chunks) == len(text.split()), name
        # No overlap: chunk spans are strictly increasing, and whatever lies
        # between two consecutive spans is whitespace only (never dropped
        # non-whitespace content, never a byte double-counted).
        ordered = sorted(chunks, key=lambda chunk: chunk.source_start_char)
        for previous, current in zip(ordered, ordered[1:]):
            assert previous.source_end_char <= current.source_start_char, name
            gap = text[previous.source_end_char:current.source_start_char]
            assert gap.strip() == "", (name, gap)


def test_decorator_stays_attached_to_the_definition_it_decorates():
    _, queue_chunks = _chunk("queue_service.py")
    task_queue_chunk = next(chunk for chunk in queue_chunks if "class TaskQueue" in chunk.text)
    assert "@dataclass" in task_queue_chunk.text

    _, cache_chunks = _chunk("cache_service.py")
    expensive_hash_chunk = next(chunk for chunk in cache_chunks if "def expensive_hash" in chunk.text)
    assert "@functools.lru_cache" in expensive_hash_chunk.text


def test_docstring_example_code_does_not_create_a_phantom_boundary():
    """Adversarial pair (Part 3 shape): a naive column-0 scanner is fooled by
    example code inside a docstring; the real ast-based path is not.
    """
    text, chunks = _chunk("auth_service.py")

    # (a) The attack surface is real: a naive "every line starting with
    # `def ` at column 0 is a top-level definition" scanner -- the kind of
    # heuristic this feature deliberately does *not* ship -- would find a
    # fifth definition inside the docstring.
    naive_matches = re.findall(r"(?m)^def\s+(\w+)", text)
    assert "handle_request" in naive_matches, "fixture must contain the flush-left docstring example"
    assert naive_matches == ["login", "logout", "verify_token", "handle_request"], \
        "login/logout/verify_token are real column-0 `def` lines; handle_request is the fake one " \
        "living inside verify_token's docstring -- a naive scanner cannot tell them apart"

    # (b) `ast`-based detection is not fooled: the real boundary count is 4
    # (TokenExpiredError, login, logout, verify_token) -- handle_request is
    # never a boundary, because it is text inside a string literal, never a
    # sibling top-level statement.
    boundaries = _python_boundaries(text)
    assert boundaries is not None
    assert len(boundaries) == 5, "1 implicit start-of-file boundary + 4 real definitions"

    # And structurally: verify_token's whole docstring, fake def included,
    # lives inside one chunk -- no chunk is the phantom "def handle_request"
    # fragment standing alone.
    verify_token_chunk = next(chunk for chunk in chunks if "def verify_token" in chunk.text)
    assert "def handle_request(request):" in verify_token_chunk.text
    assert not any(chunk.text.strip().startswith("def handle_request") for chunk in chunks)


def test_a_parser_stack_overflow_degrades_to_non_python_instead_of_crashing():
    """A second, security-shaped adversarial case, found by deliberately
    attacking this feature rather than only its correctness: CPython's
    `ast.parse` can raise `MemoryError` ("Parser stack overflowed"), not
    `SyntaxError`, on deeply nested-enough input -- confirmed directly:

        >>> import ast
        >>> ast.parse("-" * 200_000 + "1")
        MemoryError: Parser stack overflowed - Python source too complex to parse

    `_python_boundaries`'s first cut caught only `SyntaxError`, so this
    input crashed `semantic_chunks` with an uncaught `MemoryError` -- one
    ~200KB document (well under the API's 500,000-character limit) could
    turn `POST /v1/agent/documents` into an unhandled 500 instead of a
    graceful "not confidently Python" fallback. Fixed by catching parse
    failures broadly, the same way the sibling per-block LLM-segmenter path
    already does a few lines below in this same file.
    """
    attack = "import os\n" + "-" * 200_000 + "1"
    assert _python_boundaries(attack) is None, "must degrade, not raise"
    chunks = semantic_chunks(attack, DeterministicEmbedder(), preprocess=False)
    assert len(chunks) == 1
    assert chunks[0].segmentation["mode"] != "python_definition_segmenter", \
        "an input the real parser cannot handle must fall back to prose treatment, not claim to be code"


def test_a_single_definition_exceeding_the_word_budget_is_kept_whole():
    """`_structural_end`'s Python branch extends past the word budget when
    the current statement alone is bigger than it, instead of slicing a
    function's body in half by raw word count.
    """
    long_body = "\n".join(f"    step_{i} = {i}" for i in range(400))
    source = f"def oversized():\n{long_body}\n    return step_399\n\n\ndef trailer():\n    return 1\n"
    chunks = semantic_chunks(source, DeterministicEmbedder(), preprocess=False, max_words=40)
    oversized_chunk = next(chunk for chunk in chunks if "def oversized" in chunk.text)
    assert "return step_399" in oversized_chunk.text, "the whole oversized function must stay in one chunk"
    assert "def trailer" not in oversized_chunk.text
