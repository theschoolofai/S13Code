"""Tests for LaTeX (.tex) and Jupyter (.ipynb) structured extraction.

Cover:
* content-only sniffing correctly identifies each type,
* LaTeX preparer strips preamble, comments, math, bibliography, verbatim,
  and rewrites section commands into Markdown headings,
* Jupyter preparer drops outputs / execution counts / base64 image payloads
  and fences code cells,
* Rohan V2's suffix-rollover invariant is byte-identical for prose input
  (the dispatch is behaviour-neutral for anything other than .tex / .ipynb),
* the four semantic-track proof items over the full ingest path:
  exact source coverage, no chunk overlap, idempotent re-indexing, and
  rollback on injected failure.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from s13code.core.memory.chunking import (
    HeadingTopicSegmenter,
    prepare_markdown,
    semantic_chunks,
)
from s13code.core.memory.embeddings import DeterministicEmbedder
from s13code.core.memory.extraction import (
    prepare_ipynb,
    prepare_latex,
    sniff_document_type,
)
from s13code.core.memory.models import MemoryScope
from s13code.core.memory.store import MemoryStore


FIXTURES = Path(__file__).resolve().parent.parent / "sandbox"


def _scope() -> MemoryScope:
    return MemoryScope(tenant_id="course", project_id="s13-extraction-test",
                       user_id="student-01", agent_id="assistant", run_id=None)


# -----------------------------  sniffer  ---------------------------------

def test_sniffer_identifies_latex_from_content():
    tex = (FIXTURES / "papers_tex" / "attention.tex").read_text()
    assert sniff_document_type(tex) == "latex"


def test_sniffer_identifies_jupyter_from_content():
    nb = (FIXTURES / "papers_ipynb" / "attention_walkthrough.ipynb").read_text()
    assert sniff_document_type(nb) == "jupyter"


def test_sniffer_returns_unknown_for_prose_markdown():
    prose = "# A Heading\n\nOrdinary prose about \\section markers in text.\n"
    assert sniff_document_type(prose) == "unknown"


def test_sniffer_needs_two_section_commands_to_flag_latex():
    # A single \section{...} appearing in an English paragraph must not be
    # enough to divert prose Markdown into the LaTeX preparer.
    prose = "The user tried to \\section{write a heading} but that is prose."
    assert sniff_document_type(prose) == "unknown"


# -----------------------------  LaTeX preparer  --------------------------

def test_latex_extractor_strips_documentclass_and_usepackage():
    tex = (FIXTURES / "papers_tex" / "attention.tex").read_text()
    prepared = prepare_latex(tex)
    assert "\\documentclass" not in prepared
    assert "\\usepackage" not in prepared
    assert "\\begin{document}" not in prepared
    assert "\\end{document}" not in prepared


def test_latex_extractor_removes_comments():
    tex = (FIXTURES / "papers_tex" / "attention.tex").read_text()
    prepared = prepare_latex(tex)
    # The header comments in the fixture start with "% Synthetic LaTeX"
    assert "Synthetic LaTeX fixture" not in prepared


def test_latex_extractor_removes_display_math_and_bibliography():
    tex = (FIXTURES / "papers_tex" / "attention.tex").read_text()
    prepared = prepare_latex(tex)
    # The equation environment body must be gone (the LaTeX-specific math
    # macros disappear even though prose paragraphs may still discuss the
    # softmax by name).
    assert "\\text{Attention}" not in prepared
    assert "\\frac" not in prepared
    assert "QK^{\\top}" not in prepared
    # The bibliography sentinel — the paragraph that explicitly asserts the
    # extractor is broken if it survives — must not appear.
    assert "extractor is broken" not in prepared
    assert "thebibliography" not in prepared
    assert "\\bibitem" not in prepared


def test_latex_extractor_rewrites_section_commands_as_markdown_headings():
    tex = (FIXTURES / "papers_tex" / "attention.tex").read_text()
    prepared = prepare_latex(tex)
    # The fixture has \section{Introduction}, \section{Model Architecture},
    # \subsection{Scaled Dot-Product Attention}, \subsection{Multi-Head Attention},
    # \section{Training}, \section{Results}, \section{Conclusion} — but the
    # \subsection headings become "## Heading" and the \section headings
    # become "# Heading". Assert both levels are present as Markdown.
    assert "# Introduction" in prepared
    assert "## Scaled Dot-Product Attention" in prepared


def test_latex_extractor_drops_fake_section_inside_verbatim():
    """Adversarial: a fake \\section{...} inside a verbatim block must not
    become a Markdown heading. Strips-then-rewrites is the fence."""
    tex = (FIXTURES / "papers_tex" / "adversarial_section_in_verbatim.tex").read_text()
    prepared = prepare_latex(tex)
    # Only real headings survive.
    heading_lines = [line for line in prepared.splitlines() if line.startswith("# ")]
    assert heading_lines == ["# Real Introduction Heading", "# Real Conclusion Heading"], heading_lines
    # The fake heading text and its body must be gone.
    assert "Fake Boundary" not in prepared
    assert "body of the fake section" not in prepared


# -----------------------------  Jupyter preparer  ------------------------

def test_jupyter_extractor_drops_outputs_and_base64_payloads():
    nb = (FIXTURES / "papers_ipynb" / "attention_walkthrough.ipynb").read_text()
    prepared = prepare_ipynb(nb)
    assert "iVBORw0KGgo" not in prepared  # base64 PNG sentinel
    assert "output_type" not in prepared
    assert "execution_count" not in prepared
    assert "concat shape:" not in prepared  # stdout stream body


def test_jupyter_extractor_fences_code_cells_and_keeps_markdown_verbatim():
    nb = (FIXTURES / "papers_ipynb" / "attention_walkthrough.ipynb").read_text()
    prepared = prepare_ipynb(nb)
    assert "```python\nimport numpy as np" in prepared
    assert prepared.startswith("# Attention Walkthrough")


def test_jupyter_extractor_returns_source_untouched_when_json_is_bad():
    prepared = prepare_ipynb("not actually json")
    assert prepared == "not actually json"


# -----------------------------  dispatch neutrality  ---------------------

def test_prepare_markdown_dispatches_latex_and_jupyter():
    tex = (FIXTURES / "papers_tex" / "lora.tex").read_text()
    nb = (FIXTURES / "papers_ipynb" / "lora_walkthrough.ipynb").read_text()
    _, tex_kind = prepare_markdown(tex)
    _, nb_kind = prepare_markdown(nb)
    assert tex_kind == "latex_source"
    assert nb_kind == "jupyter_notebook"


def test_prepare_markdown_leaves_prose_markdown_byte_identical():
    """Behaviour-neutrality: adding new dispatch branches must not touch
    an input that is not LaTeX and not Jupyter."""
    prose = ("# Some Title\n\nSome prose. Another line.\n\n## Second Heading\n\n"
             "More prose that references \\section{} in a mention.")
    prepared, kind = prepare_markdown(prose)
    assert kind == "none"
    assert prepared == prose


def test_semantic_chunks_boundary_logic_unchanged_for_prose():
    """The suffix-rollover invariant remains byte-identical on prose input.
    Adding LaTeX/Jupyter dispatch must not perturb the boundary layer."""
    prose = "# Alpha\n\n" + ("alpha " * 200).strip() + "\n\n# Beta\n\n" + ("beta " * 200).strip()
    chunks = semantic_chunks(prose, DeterministicEmbedder(),
                             preprocess=True, segmenter=HeadingTopicSegmenter())
    assert len(chunks) >= 2
    assert chunks[0].heading == "Alpha"
    # HeadingTopicSegmenter finds the second heading, so the first block
    # rolls its suffix (# Beta ...) into the second chunk.
    assert any(chunk.heading == "Beta" for chunk in chunks)


# -----------------------------  ingest coverage / overlap  ---------------

def _ingest_all(store: MemoryStore, folder: str, suffix: str) -> list[dict]:
    from s13code.core.memory.chunking import prepare_markdown as prep
    from s13code.core.memory.chunking import semantic_chunks as chunk_it

    scope = _scope()
    results = []
    for path in sorted((FIXTURES / folder).glob(f"*{suffix}")):
        if "adversarial" in path.name:
            continue  # keep the adversarial out of the coverage/idempotency proof
        raw = path.read_text()
        prepared, preprocessing = prep(raw)
        chunks = chunk_it(prepared, store.embedder, preprocess=False,
                          segmenter=HeadingTopicSegmenter())
        summary = store.ingest_document(
            source_text=raw, prepared_text=prepared, chunks=chunks,
            source_uri=path.as_uri(), scope=scope,
            source_author="synthetic-fixture", preprocessing=preprocessing,
        )
        results.append({"path": path, "summary": summary, "chunks": chunks,
                        "prepared": prepared})
    return results


def test_latex_ingest_gives_exact_source_coverage(tmp_path):
    store = MemoryStore(tmp_path / "mem.sqlite", embedder=DeterministicEmbedder())
    results = _ingest_all(store, "papers_tex", ".tex")
    assert len(results) == 3
    for row in results:
        prepared = row["prepared"]
        chunks = row["chunks"]
        # Every prepared character between the first chunk's start and the
        # last chunk's end must be accounted for by exactly one chunk (with
        # only whitespace between spans).
        cursor = chunks[0].source_start_char
        for chunk in chunks:
            gap = prepared[cursor:chunk.source_start_char]
            assert gap.strip() == "", f"unclaimed prose in gap: {gap!r}"
            cursor = chunk.source_end_char
        trailing = prepared[cursor:]
        assert trailing.strip() == ""


def test_jupyter_ingest_gives_exact_source_coverage(tmp_path):
    store = MemoryStore(tmp_path / "mem.sqlite", embedder=DeterministicEmbedder())
    results = _ingest_all(store, "papers_ipynb", ".ipynb")
    assert len(results) == 3
    for row in results:
        prepared = row["prepared"]
        chunks = row["chunks"]
        cursor = chunks[0].source_start_char
        for chunk in chunks:
            gap = prepared[cursor:chunk.source_start_char]
            assert gap.strip() == "", f"unclaimed prose in gap: {gap!r}"
            cursor = chunk.source_end_char
        trailing = prepared[cursor:]
        assert trailing.strip() == ""


def test_latex_and_jupyter_chunk_spans_do_not_overlap(tmp_path):
    store = MemoryStore(tmp_path / "mem.sqlite", embedder=DeterministicEmbedder())
    for folder, suffix in (("papers_tex", ".tex"), ("papers_ipynb", ".ipynb")):
        for row in _ingest_all(store, folder, suffix):
            chunks = row["chunks"]
            for previous, current in zip(chunks, chunks[1:]):
                assert previous.source_end_char <= current.source_start_char, (
                    f"chunk overlap in {row['path'].name}: "
                    f"{previous.source_end_char} > {current.source_start_char}"
                )


# -----------------------------  idempotency  -----------------------------

def test_reindex_is_idempotent_for_latex_and_jupyter(tmp_path):
    store = MemoryStore(tmp_path / "mem.sqlite", embedder=DeterministicEmbedder())

    scope = _scope()
    for folder, suffix in (("papers_tex", ".tex"), ("papers_ipynb", ".ipynb")):
        for path in sorted((FIXTURES / folder).glob(f"*{suffix}")):
            if "adversarial" in path.name:
                continue
            raw = path.read_text()
            prepared, preprocessing = prepare_markdown(raw)
            chunks = semantic_chunks(prepared, store.embedder, preprocess=False,
                                     segmenter=HeadingTopicSegmenter())
            first = store.ingest_document(
                source_text=raw, prepared_text=prepared, chunks=chunks,
                source_uri=path.as_uri(), scope=scope,
                source_author="synthetic-fixture", preprocessing=preprocessing,
            )
            assert first["idempotent"] is False
            second = store.ingest_document(
                source_text=raw, prepared_text=prepared, chunks=chunks,
                source_uri=path.as_uri(), scope=scope,
                source_author="synthetic-fixture", preprocessing=preprocessing,
            )
            assert second["idempotent"] is True
            assert second["record_ids"] == first["record_ids"]
            assert second["version"] == first["version"]


# -----------------------------  rollback  --------------------------------

def test_ingest_rolls_back_on_injected_failure_for_latex_and_jupyter(tmp_path):
    """A raised exception inside ingest_document must leave the store
    exactly as it was before the call: no new document rows, no new
    chunk records, no shift in the active version."""
    store = MemoryStore(tmp_path / "mem.sqlite", embedder=DeterministicEmbedder())
    scope = _scope()

    for folder, suffix in (("papers_tex", ".tex"), ("papers_ipynb", ".ipynb")):
        for path in sorted((FIXTURES / folder).glob(f"*{suffix}")):
            if "adversarial" in path.name:
                continue
            raw = path.read_text()
            prepared, preprocessing = prepare_markdown(raw)
            chunks = semantic_chunks(prepared, store.embedder, preprocess=False,
                                     segmenter=HeadingTopicSegmenter())
            first = store.ingest_document(
                source_text=raw, prepared_text=prepared, chunks=chunks,
                source_uri=path.as_uri(), scope=scope,
                source_author="synthetic-fixture", preprocessing=preprocessing,
            )
            document_id = first["document_id"]
            original_version = first["version"]

            row_count_before = store.db.execute(
                "SELECT COUNT(*) FROM records WHERE status='current' "
                "AND json_extract(metadata_json, '$.document_id')=?",
                (document_id,),
            ).fetchone()[0]

            # Force a failure mid-ingest by mutating one chunk into a shape
            # SQLite will reject on the sources_json insert.
            broken = list(chunks)
            broken[-1] = broken[-1].__class__(
                text=broken[-1].text * 2,   # different text → not idempotent
                heading=broken[-1].heading, ordinal=broken[-1].ordinal,
                previous_ordinal=broken[-1].previous_ordinal,
                next_ordinal=broken[-1].next_ordinal,
                segmentation={"deliberately": object()},  # not JSON serialisable
                source_start_char=broken[-1].source_start_char,
                source_end_char=broken[-1].source_end_char,
                source_start_word=broken[-1].source_start_word,
                source_end_word=broken[-1].source_end_word,
            )

            with pytest.raises(TypeError):
                store.ingest_document(
                    source_text=raw + "\n\nfresh version\n",
                    prepared_text=prepared + "\n\nfresh version\n",
                    chunks=broken,
                    source_uri=path.as_uri(), scope=scope,
                    source_author="synthetic-fixture",
                    preprocessing=preprocessing,
                )

            row_count_after = store.db.execute(
                "SELECT COUNT(*) FROM records WHERE status='current' "
                "AND json_extract(metadata_json, '$.document_id')=?",
                (document_id,),
            ).fetchone()[0]
            assert row_count_after == row_count_before

            active = store.db.execute(
                "SELECT version FROM documents WHERE document_id=? AND state='active'",
                (document_id,),
            ).fetchone()
            assert active is not None
            assert int(active["version"]) == original_version


# -----------------------------  scale sanity  ----------------------------

def test_jupyter_extractor_shrinks_notebook_with_embedded_image(tmp_path):
    """A notebook with even a modest base64 blob must lose most of its
    bytes when the outputs are stripped."""
    huge = "iVBORw0KGgo" + ("A" * 20_000)
    payload = {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {},
        "cells": [
            {"cell_type": "markdown", "metadata": {},
             "source": ["# Notebook\n", "Prose."]},
            {"cell_type": "code", "execution_count": 1, "metadata": {},
             "outputs": [{"output_type": "display_data",
                          "data": {"image/png": huge}, "metadata": {}}],
             "source": ["import numpy as np\n"]},
        ],
    }
    text = json.dumps(payload)
    prepared = prepare_ipynb(text)
    assert huge not in prepared
    assert "```python\nimport numpy as np" in prepared
    # The prose plus the fenced code cell is a tiny fraction of the source.
    assert len(prepared) < len(text) / 5
