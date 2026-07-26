"""Extractor tests against fixtures shaped like arXiv-distributed papers
and executed Jupyter tutorials.

Fixtures under ``tests/wild_fixtures/`` are synthetic but shape-accurate.
Each one reproduces a shape found in the wild that the synthetic
fixtures under ``sandbox/`` did not: a multi-file arXiv paper using
``\\input{...}`` to compose chapters, an ``\\begin{align*}`` math
environment (where the starred form is a regex-metachar hazard), a
``\\begin{center}`` wrapper around an attribution block, and a Jupyter
notebook with a base64-encoded image, an executed ``stdout`` stream,
and an ``execute_result`` HTML rendering.

The synthetic fixtures deliberately mirror the shape of arXiv 1706.03762
(Vaswani et al., ``Attention Is All You Need``) source .tex and Jake
VanderPlas's Python Data Science Handbook pandas tutorial notebook —
which were used during development to characterise the failure modes.
No third-party content is committed; only synthetic reproductions of the
same structural patterns.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from s13code.core.memory.extraction import (
    prepare_ipynb,
    prepare_latex,
    sniff_document_type,
)


WILD = Path(__file__).resolve().parent / "wild_fixtures"


# -----------------------------------------------------------------------
# LaTeX — multi-file paper shape (main + chapters)
# -----------------------------------------------------------------------

def test_paper_main_tex_is_recognised_as_latex():
    raw = (WILD / "paper_main.tex").read_text()
    assert sniff_document_type(raw) == "latex"


def test_paper_chapter_file_is_recognised_as_latex():
    """A chapter file has no ``\\documentclass`` and often only one
    ``\\section`` — the sniffer must still detect it as LaTeX from
    cites, refs, and inline text macros."""
    raw = (WILD / "paper_intro_chapter.tex").read_text()
    assert sniff_document_type(raw) == "latex"


def test_paper_main_tex_strips_documentclass_input_bibliography():
    raw = (WILD / "paper_main.tex").read_text()
    prepared = prepare_latex(raw)
    for forbidden in ("\\documentclass", "\\usepackage", "\\input{",
                      "\\include{", "\\bibliography{", "\\begin{document}",
                      "\\end{document}", "\\maketitle", "\\begin{center}",
                      "\\color", "\\large "):
        assert forbidden not in prepared, f"leaked: {forbidden!r}"


def test_paper_model_chapter_strips_align_star_math():
    """The starred form ``align*`` is a regex-metachar hazard — a prior
    version of the extractor silently missed it because ``*`` in the
    environment name turned into a quantifier. This fixture is the
    regression witness."""
    raw = (WILD / "paper_model_chapter.tex").read_text()
    prepared = prepare_latex(raw)
    for forbidden in ("\\begin{align*}", "\\end{align*}", "\\begin{align}",
                      "\\end{align}"):
        assert forbidden not in prepared, f"leaked math environment: {forbidden!r}"


def test_paper_files_preserve_prose():
    """The extractor must strip markup, not content."""
    intro = prepare_latex((WILD / "paper_intro_chapter.tex").read_text())
    assert "Recurrent neural networks" in intro
    assert "attention" in intro.lower()
    model = prepare_latex((WILD / "paper_model_chapter.tex").read_text())
    assert "encoder" in model.lower()
    assert "softmax" in model.lower()


def test_paper_files_contain_zero_leaked_env_markers():
    """After extraction, no ``\\begin{...}`` or ``\\end{...}`` marker
    should remain on any line. Inline math like ``$x_i$`` is preserved
    on purpose so this test targets structural leakage only."""
    for path in ("paper_main.tex",
                 "paper_intro_chapter.tex",
                 "paper_model_chapter.tex"):
        prepared = prepare_latex((WILD / path).read_text())
        for line in prepared.splitlines():
            stripped = line.strip()
            if stripped.startswith("\\begin{") or stripped.startswith("\\end{"):
                pytest.fail(f"{path}: unstripped env marker: {stripped}")


# -----------------------------------------------------------------------
# Jupyter — mixed prose / code / executed output notebook
# -----------------------------------------------------------------------

def test_tutorial_notebook_is_recognised_as_jupyter():
    raw = (WILD / "tutorial_notebook.ipynb").read_text()
    assert sniff_document_type(raw) == "jupyter"


def test_tutorial_notebook_preserves_prose_and_code():
    raw = (WILD / "tutorial_notebook.ipynb").read_text()
    prepared = prepare_ipynb(raw)
    assert prepared.startswith("# Introducing DataFrame Objects")
    assert "enhanced versions of NumPy structured arrays" in prepared
    assert "```python" in prepared
    # Notebook metadata / execution outputs must not leak.
    for forbidden in ("nbformat", "kernelspec", "execution_count",
                      "output_type", "This stdout must not survive"):
        assert forbidden not in prepared


def test_tutorial_notebook_drops_base64_image_and_html_output():
    raw = (WILD / "tutorial_notebook.ipynb").read_text()
    prepared = prepare_ipynb(raw)
    assert "iVBORw0KGgo" not in prepared
    assert "AxesSubplot" not in prepared  # inline text/plain of a plot object
    assert "<table>" not in prepared      # inline HTML rendering


def test_tutorial_notebook_shrinks_significantly():
    raw = (WILD / "tutorial_notebook.ipynb").read_text()
    prepared = prepare_ipynb(raw)
    # The extractor must remove more than half of the source bytes on
    # this notebook shape (outputs + metadata are the majority).
    assert len(raw) / max(1, len(prepared)) >= 2.0


# -----------------------------------------------------------------------
# Killer case: base64 image blob dominates raw source
# -----------------------------------------------------------------------

def test_image_heavy_notebook_shrinks_at_least_50x():
    """A notebook whose sole output is a large base64 PNG blob is the
    shape where the extractor's value is most visible. Reproduce that
    shape inline so the assertion doesn't require committing a large
    blob to the repository."""
    big_image = "iVBORw0KGgo" + ("A" * 200_000)
    payload = {
        "nbformat": 4, "nbformat_minor": 5, "metadata": {},
        "cells": [
            {"cell_type": "markdown", "metadata": {},
             "source": ["# Chapter 2\n", "\n", "Prose that must survive."]},
            {"cell_type": "code", "execution_count": 1, "metadata": {},
             "outputs": [
                 {"output_type": "display_data", "metadata": {},
                  "data": {"image/png": big_image}},
                 {"output_type": "stream", "name": "stdout",
                  "text": "should be dropped\n"},
             ],
             "source": ["import numpy as np\n", "np.zeros(3)"]},
            {"cell_type": "markdown", "metadata": {},
             "source": ["## Discussion\n", "\n", "More prose that must survive."]},
        ],
    }
    source = json.dumps(payload)
    prepared = prepare_ipynb(source)
    assert big_image not in prepared, "base64 blob leaked"
    assert "```python\nimport numpy as np" in prepared
    assert "Chapter 2" in prepared and "Discussion" in prepared
    assert "should be dropped" not in prepared
    assert len(source) / max(1, len(prepared)) >= 50


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-v"]))
