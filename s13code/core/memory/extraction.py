"""Structured-source extractors for LaTeX (.tex) and Jupyter (.ipynb) documents.

`prepare_markdown` in :mod:`s13code.core.memory.chunking` recognises exactly one
document wrapper: the arXiv abstract page.  Every other input passes through
byte-for-byte and reaches Rohan V2's semantic chunker with its native markup
still attached.  That is wrong for two document types that commonly appear
in a research corpus:

* **arXiv LaTeX source** — the actual distribution format of every paper.  A
  raw ``.tex`` file drops ``\\documentclass``, ``\\usepackage``, ``\\label``,
  display math, the ``thebibliography`` environment, figure/table captions and
  hundreds of ``%``-comments into the token stream.  Rohan V2 spends its
  512-word budget on markup that is not the argument.
* **Jupyter notebooks** — a JSON envelope where cell outputs commonly include
  base64-encoded PNGs and multi-megabyte pandas ``repr`` dumps.  A notebook
  that displays one plot balloons from three prose paragraphs to a document
  the embedder cannot search meaningfully.

These preparers strip the wrappers before Rohan V2 runs.  They are additive:
:func:`prepare_markdown` gains a tiny content-only dispatch, and
``semantic_chunks`` is not touched at all — the suffix-rollover invariant is
byte-identical.
"""
from __future__ import annotations

import json
import re
from typing import Any


# A ``%`` character preceded by a backslash is literal; every other ``%``
# begins a comment that runs to end-of-line.  The negative lookbehind is
# safe because LaTeX comments never wrap across lines.
_LATEX_COMMENT = re.compile(r"(?<!\\)%[^\n]*")

# LaTeX environments whose contents are almost never prose.  Bibliography,
# figure/table captions, and display math survive as citations and figure
# numbers elsewhere; keeping their bodies would let Nomic embed layout data
# as if it were the paper's argument.
_LATEX_NOISY_ENVS = (
    "equation", "equation*", "align", "align*", "eqnarray", "eqnarray*",
    "gather", "gather*", "multline", "multline*",
    "figure", "figure*", "table", "table*", "tabular",
    "thebibliography", "verbatim", "lstlisting", "minted",
    "algorithm", "algorithm*", "algorithmic",
)

# Wrapper environments whose CONTENT is legitimate prose but whose
# ``\begin/\end`` markers must not leak into the token stream.  Unlike the
# noisy list above, we keep the body and only unwrap the environment.
_LATEX_UNWRAP_ENVS = (
    "abstract", "center", "flushleft", "flushright", "quote", "quotation",
    "itemize", "enumerate", "description",
)


def sniff_document_type(text: str) -> str:
    """Return ``"latex"``, ``"jupyter"``, or ``"unknown"`` from content alone.

    The sniffer never looks at a filename; the ingest path already commits to
    trusting the payload we were handed.  A notebook is JSON with the two
    canonical top-level keys.  LaTeX is detected by a preamble-style command
    or by at least two ``\\section{}``-family calls (a single mention could
    be an ordinary prose reference).
    """
    stripped = text.lstrip()
    if stripped.startswith("{"):
        try:
            payload = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            payload = None
        if isinstance(payload, dict) and "nbformat" in payload and "cells" in payload:
            return "jupyter"
    if _looks_like_latex(text):
        return "latex"
    return "unknown"


def _looks_like_latex(text: str) -> bool:
    """Detect LaTeX without a filename, tolerating multi-file paper source.

    A full paper carries ``\\documentclass`` and ``\\begin{document}``, so those
    are cheap positive signals.  A *chapter file* included via ``\\input``
    from the main .tex will not carry either — it only has body content —
    yet is still LaTeX and needs preparation.  For those we count concrete
    LaTeX macros (\\section, \\cite, \\ref, \\label, \\begin{...}).  Any two
    such macros in one document is stronger evidence than English prose that
    coincidentally mentions the word ``\\section`` in a sentence.
    """
    if "\\documentclass" in text or "\\begin{document}" in text or "\\usepackage" in text:
        return True
    signals = 0
    signals += len(re.findall(r"\\(?:sub){0,2}section\*?\s*\{", text))
    signals += len(re.findall(r"\\cite[pt]?\*?\s*\{", text))
    signals += len(re.findall(r"\\(?:label|ref|eqref|autoref)\s*\{", text))
    signals += len(re.findall(r"\\begin\s*\{[a-zA-Z*]+\}", text))
    signals += len(re.findall(r"\\(?:textbf|textit|emph|texttt|paragraph)\s*\{", text))
    return signals >= 2


def prepare_latex(source: str) -> str:
    """Return the readable body of a LaTeX document as Markdown-ish prose.

    The transformation is intentionally conservative: preamble, comments,
    display math, figure/table environments and the bibliography are removed;
    section commands become Markdown headings so Rohan V2's structural
    boundary detection continues to work; a small allowlist of inline text
    commands is unwrapped.  Everything else — including inline ``$math$`` —
    is preserved so semantic content survives.
    """
    body = source

    # 1. Restrict to \begin{document} ... \end{document} when present.  Files
    #    without a document environment (e.g. a fragment) fall through as-is.
    begin = body.find("\\begin{document}")
    if begin >= 0:
        after_begin = begin + len("\\begin{document}")
        end = body.find("\\end{document}", after_begin)
        body = body[after_begin:end] if end >= 0 else body[after_begin:]

    # 2. Strip line comments.
    body = _LATEX_COMMENT.sub("", body)

    # 3. Drop noisy environments including anything nested inside them.  This
    #    is what closes the "fake \section{} inside verbatim" adversarial:
    #    the verbatim block never reaches the section-heading rewrite.
    #    ``re.escape`` on the env name is essential — starred forms like
    #    ``align*`` would otherwise turn ``*`` into a regex metachar and
    #    silently fail to match the actual ``\begin{align*}`` markers in
    #    a multi-file paper's math environments.
    for env in _LATEX_NOISY_ENVS:
        body = re.sub(
            rf"\\begin\s*\{{{re.escape(env)}\}}.*?\\end\s*\{{{re.escape(env)}\}}",
            "",
            body,
            flags=re.S,
        )

    # 4. Display math outside a named environment.
    body = re.sub(r"\$\$.*?\$\$", "", body, flags=re.S)
    body = re.sub(r"\\\[.*?\\\]", "", body, flags=re.S)

    # 5. Unwrap wrapper environments: keep the prose, drop the markers.  A
    #    multi-file paper uses ``center``, ``itemize``, ``abstract`` etc. as
    #    layout containers around genuine content; letting ``\begin{center}``
    #    tokens survive is embedding-space noise.
    for env in _LATEX_UNWRAP_ENVS:
        body = re.sub(rf"\\begin\s*\{{{env}\}}", "", body)
        body = re.sub(rf"\\end\s*\{{{env}\}}", "", body)
    body = re.sub(r"\\maketitle\b", "", body)

    # 5a. Drop \input{...} / \include{...} / \bibliography{...} lines
    #     cleanly.  We do NOT resolve includes because filesystem context
    #     is not available at extraction time — the caller (e.g. S13's
    #     ``list_directory`` + ``index_file`` loop) indexes each included
    #     file as its own document.  Leaving the raw ``\input`` in place
    #     would poison the token stream with LaTeX keys.
    body = re.sub(r"\\input\s*\{[^}]*\}", "", body)
    body = re.sub(r"\\include\s*\{[^}]*\}", "", body)
    body = re.sub(r"\\bibliography\s*\{[^}]*\}", "", body)
    body = re.sub(r"\\bibliographystyle\s*\{[^}]*\}", "", body)

    # 5b. Author/title/affiliation preamble often survives outside a
    #     document environment — strip the common ones.
    body = re.sub(r"\\(?:title|author|affiliation|address|thanks|date)\s*\{[^}]*\}", "", body)
    body = re.sub(r"\\(?:And|and)\b", "", body)

    # 5c. \color{...} and \large / \small etc. are formatting-only.
    body = re.sub(r"\\color\s*\{[^}]*\}", "", body)
    body = re.sub(r"\\(?:large|Large|LARGE|small|Small|footnotesize|tiny|huge|Huge|normalsize)\b", "", body)

    # 6. Structural commands become Markdown headings.  Order matters:
    #    subsubsection is a suffix of subsection which is a suffix of section,
    #    so rewrite the longest form first.
    body = re.sub(r"\\subsubsection\*?\s*\{([^}]*)\}", r"### \1", body)
    body = re.sub(r"\\subsection\*?\s*\{([^}]*)\}", r"## \1", body)
    body = re.sub(r"\\section\*?\s*\{([^}]*)\}", r"# \1", body)
    body = re.sub(r"\\chapter\*?\s*\{([^}]*)\}", r"# \1", body)
    body = re.sub(r"\\paragraph\*?\s*\{([^}]*)\}", r"**\1**", body)

    # 7. Label/ref/cite become inspectable but stop dragging LaTeX keys into
    #    the embedding space.
    body = re.sub(r"\\label\{[^}]*\}", "", body)
    body = re.sub(r"\\ref\{[^}]*\}", "(ref)", body)
    body = re.sub(r"\\cite[pt]?\*?\{[^}]*\}", "[cite]", body)

    # 8. Small allowlist of inline text commands.  Anything else stays as-is;
    #    the answer worker sees the source and can reason around it.
    body = re.sub(r"\\textbf\{([^}]*)\}", r"**\1**", body)
    body = re.sub(r"\\textit\{([^}]*)\}", r"*\1*", body)
    body = re.sub(r"\\emph\{([^}]*)\}", r"*\1*", body)
    body = re.sub(r"\\texttt\{([^}]*)\}", r"`\1`", body)

    # 9. Collapse whitespace without erasing paragraph breaks.
    body = re.sub(r"[ \t]+", " ", body)
    body = re.sub(r"\n{3,}", "\n\n", body)
    return body.strip()


def prepare_ipynb(source: str) -> str:
    """Serialise a Jupyter notebook to Markdown-with-fenced-code prose.

    Markdown cells emerge verbatim.  Code cells are wrapped in a fenced
    ``python`` block so the chunker's structural detection still sees them as
    an atomic unit.  Cell outputs, execution counts and base64-encoded image
    payloads are dropped: they carry no meaningful signal for retrieval and
    inflate the document by orders of magnitude for even a single plot.
    """
    payload: Any
    try:
        payload = json.loads(source)
    except (json.JSONDecodeError, ValueError):
        return source
    if not isinstance(payload, dict):
        return source

    parts: list[str] = []
    for cell in payload.get("cells", ()):
        if not isinstance(cell, dict):
            continue
        cell_type = cell.get("cell_type")
        text = cell.get("source", "")
        if isinstance(text, list):
            text = "".join(str(part) for part in text)
        elif not isinstance(text, str):
            text = str(text)
        text = text.rstrip()
        if not text:
            continue
        if cell_type == "markdown":
            parts.append(text)
        elif cell_type == "code":
            parts.append("```python\n" + text + "\n```")
        elif cell_type == "raw":
            parts.append(text)

    body = "\n\n".join(parts)
    body = re.sub(r"\n{3,}", "\n\n", body)
    return body.strip()
