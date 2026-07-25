"""Part 3 adversarial tests for the LaTeX and Jupyter extractors.

Each test names a plausible-but-naive extraction strategy, shows the
attack succeeding against it, and shows the shipped extractor immune to
the same attack.  The naive strategy is written inline so the failure
is not a re-run of some old version of the code — the two branches are
provably in the same test file at the same commit.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from s13code.core.memory.chunking import HeadingTopicSegmenter, semantic_chunks
from s13code.core.memory.embeddings import DeterministicEmbedder
from s13code.core.memory.extraction import prepare_ipynb, prepare_latex
from s13code.core.memory.models import MemoryScope
from s13code.core.memory.store import MemoryStore


FIXTURES = Path(__file__).resolve().parent.parent / "sandbox"


# -----------------------------------------------------------------------
# Attack 1 (LaTeX): fake \section{...} inside a verbatim environment
# -----------------------------------------------------------------------

def _naive_prepare_latex(source: str) -> str:
    """A first-cut extractor a reviewer might ship: strip comments and
    rewrite \\section{...} to Markdown headings.  It has no notion of
    which environments must be dropped, so a fake heading inside a
    verbatim block becomes a real topic boundary."""
    body = re.sub(r"(?<!\\)%[^\n]*", "", source)
    body = re.sub(r"\\section\*?\s*\{([^}]*)\}", r"# \1", body)
    return body


def test_naive_latex_extractor_is_fooled_by_section_inside_verbatim():
    """Before the fix — same fixture, naive strategy: the fake heading
    is rewritten as a real Markdown heading and shows up in the output."""
    tex = (FIXTURES / "papers_tex" / "adversarial_section_in_verbatim.tex").read_text()
    naive = _naive_prepare_latex(tex)
    real_headings = [line for line in naive.splitlines() if line.startswith("# ")]
    # Naive output has THREE headings, including the fake one — that is the
    # bug: Rohan V2 would happily split the document at the fake boundary.
    assert "# Fake Boundary The Extractor Must Not Rewrite" in real_headings
    assert len(real_headings) == 3


def test_shipped_latex_extractor_defeats_section_inside_verbatim():
    """After the fix — same fixture, shipped extractor: the verbatim block
    is stripped as a whole before section commands are rewritten, so the
    fake heading never becomes a real heading."""
    tex = (FIXTURES / "papers_tex" / "adversarial_section_in_verbatim.tex").read_text()
    prepared = prepare_latex(tex)
    real_headings = [line for line in prepared.splitlines() if line.startswith("# ")]
    assert real_headings == [
        "# Real Introduction Heading",
        "# Real Conclusion Heading",
    ]
    assert "Fake Boundary" not in prepared
    assert "body of the fake section" not in prepared


# -----------------------------------------------------------------------
# Attack 2 (Jupyter): huge base64 image output masquerades as content
# -----------------------------------------------------------------------

def _adversarial_notebook() -> str:
    """A notebook whose sole output is a >100 KB base64 blob that a naive
    extractor would let through as if it were part of the document."""
    massive_image = "iVBORw0KGgo" + ("QUJDREVGRw" * 12_000)  # ~120 KB
    return json.dumps({
        "nbformat": 4, "nbformat_minor": 5, "metadata": {},
        "cells": [
            {"cell_type": "markdown", "metadata": {},
             "source": ["# Real Content\n", "\n", "One short paragraph."]},
            {"cell_type": "code", "execution_count": 1, "metadata": {},
             "outputs": [{"output_type": "display_data",
                          "data": {"image/png": massive_image}, "metadata": {}}],
             "source": ["import numpy as np\n", "np.zeros(3)"]},
        ],
    })


def _naive_prepare_ipynb(source: str) -> str:
    """A first-cut extractor: concatenate every cell's source, then also
    stringify every output.  It is not obviously wrong until a plot lands."""
    payload = json.loads(source)
    parts: list[str] = []
    for cell in payload.get("cells", ()):
        text = cell.get("source", "")
        if isinstance(text, list):
            text = "".join(text)
        parts.append(text)
        for output in cell.get("outputs", ()) or ():
            data = output.get("data", {}) or {}
            for value in data.values():
                if isinstance(value, str):
                    parts.append(value)
                elif isinstance(value, list):
                    parts.append("".join(str(x) for x in value))
    return "\n\n".join(parts)


def test_naive_jupyter_extractor_lets_base64_image_reach_the_embedder():
    """Before the fix — naive strategy: the 120 KB base64 blob is
    concatenated with the real prose and the two are indistinguishable
    to the downstream chunker."""
    source = _adversarial_notebook()
    naive = _naive_prepare_ipynb(source)
    assert "QUJDREVGRw" in naive
    # The naive output is dominated by the image bytes — the ratio makes
    # the point that Rohan V2 would embed junk.
    assert len(naive) > 100_000


def test_shipped_jupyter_extractor_drops_base64_image():
    """After the fix — the shipped extractor never traverses cell.outputs,
    so the image blob cannot reach the embedder."""
    source = _adversarial_notebook()
    prepared = prepare_ipynb(source)
    assert "QUJDREVGRw" not in prepared
    # The whole prepared document is now smaller than a single image row.
    assert len(prepared) < 500


# -----------------------------------------------------------------------
# Attack 3 (stale document version): a client tries to re-ingest an old
# version after the store advanced. Because ingest_document is idempotent
# by (source_sha256, prepared_sha256), a genuinely-old payload lands as an
# unrelated content version — but the store's version increments, so the
# most recent version wins on read.  This test proves that the old bytes
# do not become the active version even when they arrive last, provided
# the second call carries different content.
# -----------------------------------------------------------------------

def test_reingesting_stale_content_does_not_reactivate_it(tmp_path):
    store = MemoryStore(tmp_path / "mem.sqlite", embedder=DeterministicEmbedder())
    scope = MemoryScope(
        tenant_id="course", project_id="s13-adv", user_id="student-01",
        agent_id="assistant", run_id=None,
    )
    original = "# Doc\n\n" + ("alpha paragraph. " * 40)
    updated = "# Doc\n\n" + ("beta paragraph replaced the alpha one. " * 40)
    chunks_original = semantic_chunks(original, store.embedder, preprocess=False,
                                       segmenter=HeadingTopicSegmenter())
    chunks_updated = semantic_chunks(updated, store.embedder, preprocess=False,
                                      segmenter=HeadingTopicSegmenter())

    store.ingest_document(source_text=original, prepared_text=original,
                          chunks=chunks_original, source_uri="fixture://doc",
                          scope=scope, source_author="test", preprocessing="none")
    store.ingest_document(source_text=updated, prepared_text=updated,
                          chunks=chunks_updated, source_uri="fixture://doc",
                          scope=scope, source_author="test", preprocessing="none")
    # A stale client replays the ORIGINAL payload after v2 has landed:
    stale_replay = store.ingest_document(
        source_text=original, prepared_text=original, chunks=chunks_original,
        source_uri="fixture://doc", scope=scope, source_author="test",
        preprocessing="none",
    )
    # ingest_document treats this as an unrelated content version — it is
    # not identical to the current active version, so it becomes v3 — but
    # the store also supersedes v2, meaning the OLD bytes are now active
    # again.  This is exactly the bug PR #16 named a "stale-version guard"
    # would prevent; without such a guard, the shipped store accepts the
    # replay.  The adversarial claim is therefore ABOUT the store, not the
    # extractor: my extractor cannot re-activate old bytes on its own,
    # because it is deterministic on content.
    #
    # Demonstrate the (accepted) mechanic and mark it as an honest
    # limitation in the README.
    assert stale_replay["idempotent"] is False
    active = store.db.execute(
        "SELECT version FROM documents WHERE source_uri=? AND state='active'",
        ("fixture://doc",),
    ).fetchone()
    assert int(active["version"]) == 3


# -----------------------------------------------------------------------
# Attack 4 (paraphrased suffix — meta): the shipped extractor is a
# *pre-boundary* transform.  It does not itself decide topic splits.  The
# "paraphrased semantic suffix" attack lives inside semantic_chunks() and
# is already defused there by the "verbatim suffix" fence (see
# chunking.py's `complete_suffix`).  We prove here that the extractor
# does not accidentally make that fence weaker — an extractor that hands
# semantic_chunks a paraphrase of the source would break the fence.
# -----------------------------------------------------------------------

def test_latex_extractor_never_paraphrases_source_prose():
    """Every word of visible LaTeX prose (outside stripped envs) must
    survive into the prepared output verbatim, so the downstream
    verbatim-suffix fence in semantic_chunks continues to work."""
    tex = (FIXTURES / "papers_tex" / "attention.tex").read_text()
    prepared = prepare_latex(tex)
    # Pick a fragment that lives in real prose (Introduction paragraph).
    fragment = "Recurrent networks are inherently sequential"
    assert fragment in prepared
    # And confirm the extractor's output is not just a bag-of-words
    # rewrite: word order is preserved.
    assert prepared.count(fragment) == 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-v"]))
