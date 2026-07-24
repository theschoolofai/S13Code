"""Step 1 (take a block) and Step 2 (ask the local model for only the suffix)
of Rohan's semantic chunking V2 — see docs/session13_architecture.md §3.

test_rohan_semantic_chunking.py already covers the no-hallucination fence
(verbatim-suffix acceptance/rejection, the rfind-vs-find repeated-phrase
case, and segmenter-failure fallback) using fake TopicSegmenters. This file
covers what that one doesn't:

- Step 1: the 512-word budget itself, and _structural_end's refusal to cut
  through an open heading, code fence, or table row.
- Step 2: the real OllamaTopicSegmenter request — that it actually asks at
  temperature 0 for the configured model, and that release() actually asks
  Ollama to unload the model (keep_alive: 0).

Run with `-s` to see the printed values behind each assertion, e.g.:
    python -m pytest tests/test_chunking_word_budget_and_ollama_call.py -v -s
"""
from __future__ import annotations

import json

from s13code.core.memory import chunking
from s13code.core.memory.chunking import OllamaTopicSegmenter, _structural_end, semantic_chunks
from s13code.core.memory.embeddings import DeterministicEmbedder


def _words(n: int, word: str = "filler") -> str:
    return " ".join(f"{word}{i}" for i in range(n))


class NeverSplit:
    """Always says 'one topic' — isolates the word-budget behavior alone."""

    def second_topic(self, block: str) -> str:
        return ""


class SplitAtMarker:
    """Returns the block from `marker` onward, simulating a real mid-block boundary."""

    def __init__(self, marker: str) -> None:
        self.marker = marker

    def second_topic(self, block: str) -> str:
        at = block.find(self.marker)
        return block[at:] if at > 0 else ""


# --- Step 1: the word budget is a cap, not a target -----------------------


def test_block_budget_caps_at_512_words_when_no_boundary_is_found():
    text = _words(700)
    chunks = semantic_chunks(text, DeterministicEmbedder(), segmenter=NeverSplit(),
                             preprocess=False, min_words=1)

    chunk_word_counts = [len(chunk.text.split()) for chunk in chunks]
    print(f"\n[budget-cap] input words=700, max_words=512")
    print(f"[budget-cap] chunk count = {len(chunks)} (expected 2)")
    print(f"[budget-cap] chunk word counts = {chunk_word_counts} (expected [512, 188])")
    print(f"[budget-cap] chunk0 outcome = {chunks[0].segmentation['outcome']!r} (expected 'one_topic')")
    print(f"[budget-cap] text.startswith(chunk0.text) = {text.startswith(chunks[0].text)} (expected True — exact bytes, not re-encoded)")

    assert len(chunks) == 2
    assert len(chunks[0].text.split()) == 512
    assert len(chunks[1].text.split()) == 700 - 512
    # Exact original bytes, not a re-encoded or normalized copy.
    assert text.startswith(chunks[0].text)
    assert chunks[0].segmentation["outcome"] == "one_topic"


def test_boundary_found_before_the_budget_shortens_the_first_chunk():
    # The model may find a real topic boundary well inside a <512-word block;
    # the chunk ends there, not at the budget.
    prefix = _words(150, "topicA")
    print(f"\n[early-boundary] prefix  = {prefix} (string)")

    text = f"{prefix} BOUNDARY {_words(50, 'topicB')}"
    chunks = semantic_chunks(text, DeterministicEmbedder(), segmenter=SplitAtMarker("BOUNDARY"),
                             preprocess=False, min_words=1)

    print(f"\n[early-boundary] block word count = {len((prefix + ' BOUNDARY ' + _words(50, 'topicB')).split())} (well under the 512 cap)")
    print(f"[early-boundary] chunk count = {len(chunks)} (expected 2)")
    print(f"[early-boundary] chunk0.text == prefix -> {chunks[0].text == prefix} (expected True)")
    print(f"[early-boundary] chunk1.text[:20] = {chunks[1].text[:20]!r} (expected to start with 'BOUNDARY')")
    print(f"[early-boundary] chunk0 outcome = {chunks[0].segmentation['outcome']!r} (expected 'suffix_rollover')")

    assert len(chunks) == 2
    assert chunks[0].text == prefix
    assert chunks[1].text.startswith("BOUNDARY")
    assert chunks[0].segmentation["outcome"] == "suffix_rollover"


def test_no_boundary_under_budget_keeps_the_whole_block_as_one_chunk():
    text = _words(300)
    chunks = semantic_chunks(text, DeterministicEmbedder(), segmenter=NeverSplit(),
                             preprocess=False, min_words=1)

    print(f"\n[no-boundary] input words=300 (under the 512 cap), segmenter always returns ''")
    print(f"[no-boundary] chunk count = {len(chunks)} (expected 1)")
    print(f"[no-boundary] chunk0.text == text -> {chunks[0].text == text} (expected True)")
    print(f"[no-boundary] outcome = {chunks[0].segmentation['outcome']!r} (expected 'one_topic')")

    assert len(chunks) == 1
    assert chunks[0].text == text
    assert chunks[0].segmentation["outcome"] == "one_topic"


# --- Step 1: the budget yields to structure, never the other way around ---


def test_structural_end_backs_up_before_an_open_heading():
    source = ("intro paragraph one.\n\n"
              "## New Section\nmore content after the heading that keeps going")
    nominal_end = len(source)
    end = _structural_end(source, 0, nominal_end)
    print(f"\n[heading] nominal_end={nominal_end}, structural end={end}")

    print(f"\n[heading] nominal_end={nominal_end}, structural end={end}")
    print(f"[heading] kept in this block: {source[:end]!r}")
    print(f"[heading] deferred to next block: {source[end:end + 20]!r}...")

    assert source[:end] == "intro paragraph one.\n\n"
    assert source[end:].startswith("## New Section")


def test_structural_end_backs_up_before_an_unclosed_code_fence():
    source = "intro text before fence\n```python\ncode line one\ncode line two\n"
    nominal_end = len(source)
    end = _structural_end(source, 0, nominal_end)

    print(f"\n[fence] nominal_end={nominal_end}, structural end={end}")
    print(f"[fence] kept in this block: {source[:end]!r}")
    print(f"[fence] deferred to next block: {source[end:end + 20]!r}...")

    assert source[:end] == "intro text before fence\n"
    assert source[end:].startswith("```python")


def test_structural_end_backs_up_before_an_open_table_row():
    # No trailing newline: nominal_end lands mid-row, not just after one.
    source = "intro text before table\n| a | b |\n| - | - |\n| 1 | 2 |"
    nominal_end = len(source)
    end = _structural_end(source, 0, nominal_end)

    print(f"\n[table] nominal_end={nominal_end}, structural end={end}")
    print(f"[table] kept in this block: {source[:end]!r}")
    print(f"[table] deferred to next block: {source[end:]!r}")

    assert source[:end] == "intro text before table\n"
    assert source[end:].startswith("| a | b |")


def test_structural_end_is_a_no_op_when_the_cut_lands_on_plain_prose():
    source = "just an ordinary paragraph with nothing structural in it at all"
    nominal_end = 30
    end = _structural_end(source, 0, nominal_end)

    print(f"\n[plain-prose control] nominal_end={nominal_end}, structural end={end} (expected: no change)")

    assert end == nominal_end


# --- Step 2: the real Ollama call, not a fake TopicSegmenter --------------


class _FakeOllamaResponse:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload).encode()

    def __enter__(self) -> "_FakeOllamaResponse":
        return self

    def __exit__(self, *exc) -> bool:
        return False

    def read(self) -> bytes:
        return self._body


def test_ollama_segmenter_asks_at_temperature_zero_for_the_configured_model(monkeypatch):
    captured: dict = {}

    def fake_urlopen(request, timeout=None):
        captured["url"] = request.full_url
        captured["timeout"] = timeout
        captured["body"] = json.loads(request.data.decode())
        return _FakeOllamaResponse({"message": {"content": "Cricket is played between two teams."}})

    monkeypatch.setattr(chunking, "urlopen", fake_urlopen)

    segmenter = OllamaTopicSegmenter(model="phi4:latest")
    result = segmenter.second_topic("Some block of text. Cricket is played between two teams.")

    print(f"\n[ollama-request] captured URL = {captured['url']!r} (expected to end with /api/chat)")
    print(f"[ollama-request] captured model = {captured['body']['model']!r} (expected 'phi4:latest')")
    print(f"[ollama-request] captured stream = {captured['body']['stream']!r} (expected False)")
    print(f"[ollama-request] captured temperature = {captured['body']['options']['temperature']!r} (expected 0)")
    print(f"[ollama-request] parsed result = {result!r}")

    assert result == "Cricket is played between two teams."
    assert captured["url"].endswith("/api/chat")
    assert captured["body"]["model"] == "phi4:latest"
    assert captured["body"]["stream"] is False
    assert captured["body"]["options"]["temperature"] == 0


def test_ollama_segmenter_release_asks_to_unload_the_model(monkeypatch):
    captured: dict = {}

    def fake_urlopen(request, timeout=None):
        captured["url"] = request.full_url
        captured["body"] = json.loads(request.data.decode())
        return _FakeOllamaResponse({})

    monkeypatch.setattr(chunking, "urlopen", fake_urlopen)

    OllamaTopicSegmenter(model="phi4:latest").release()

    print(f"\n[ollama-release] captured URL = {captured['url']!r} (expected to end with /api/generate)")
    print(f"[ollama-release] captured keep_alive = {captured['body']['keep_alive']!r} (expected 0)")
    print(f"[ollama-release] captured model = {captured['body']['model']!r} (expected 'phi4:latest')")

    assert captured["url"].endswith("/api/generate")
    assert captured["body"]["keep_alive"] == 0
    assert captured["body"]["model"] == "phi4:latest"
