"""Labeled retrieval benchmark for the LaTeX and Jupyter extractors.

Run with real ``nomic-embed-text`` embeddings::

    S13_EMBEDDER=ollama uv run python -m \\
        s13code.core.memory.retrieval_benchmark_extraction

Or offline with a deterministic embedder for CI sanity::

    uv run python -m s13code.core.memory.retrieval_benchmark_extraction

The benchmark scores retrieval at the **chunk** level, not the document
level: a query is only correct if the chunk that best answers it is
the top hit.  Document-level scoring saturates on a small, topically
distinct corpus and hides what extraction actually buys you.  Chunk-
level scoring is what a downstream answer worker actually depends on,
since it embeds *chunks*, not whole documents.

Each labelled query names a substring that must appear in the winning
chunk's text — the assertion is deliberately conservative: any chunking
strategy that keeps the answering sentence intact scores; a strategy
that splits the sentence apart or dilutes it with markup does not.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from .chunking import (
    HeadingTopicSegmenter,
    fixed_word_chunks,
    prepare_markdown,
    semantic_chunks,
)
from .embeddings import DeterministicEmbedder, Embedder, OllamaNomicEmbedder, cosine


ROOT = Path(__file__).resolve().parent.parent.parent.parent / "sandbox"


# Twelve queries per format.  ``must_include`` is a case-insensitive
# substring the winning chunk must contain — a conservative expectation
# so any chunker that keeps the answering sentence together scores, and
# any chunker that dilutes the answer with markup does not.
LATEX_QUERIES: tuple[tuple[str, str, str], ...] = (
    # attention.tex
    ("why divide dot products by sqrt of key dimension", "attention.tex",
     "sqrt"),
    ("attend jointly to information from different representation subspaces",
     "attention.tex", "different representation subspaces"),
    ("sub-layers wrapped with skip connections and normalisation",
     "attention.tex", "residual connections"),
    ("architecture without any recurrent connections", "attention.tex",
     "recurrent networks are inherently sequential"),
    # lora.tex
    ("small rank r matrices trained instead of full fine tuning", "lora.tex",
     "typical choice is $r"),
    ("fold task-specific adaptation into the frozen weights so serving cost is unchanged",
     "lora.tex", "no extra latency"),
    ("update lies in a low dimensional subspace of the parameter matrix",
     "lora.tex", "low-dimensional subspace"),
    # dpo.tex
    ("eliminate the intermediate scalar reward model", "dpo.tex",
     "reward-model step can be eliminated"),
    ("policy trained directly from preferred vs dispreferred completions",
     "dpo.tex", "log-probabilities"),
    ("cheaper alternative to PPO-based preference tuning", "dpo.tex",
     "matched RLHF baseline"),
    ("logistic model of pairwise preference likelihood", "dpo.tex",
     "Bradley-Terry"),
    ("temperature parameter that limits divergence from the reference policy",
     "dpo.tex", "temperature parameter"),
)

JUPYTER_QUERIES: tuple[tuple[str, str, str], ...] = (
    # attention_walkthrough.ipynb
    ("weight each value row by a softmax over the query-key products",
     "attention_walkthrough.ipynb", "weighted average of the value rows"),
    ("normalisation of scores by the vector dimension",
     "attention_walkthrough.ipynb", "scale factor"),
    ("run attention in parallel projected subspaces and concatenate",
     "attention_walkthrough.ipynb", "same operation in several projected subspaces"),
    ("give the model a signal for token order",
     "attention_walkthrough.ipynb", "distinguish token order"),
    # lora_walkthrough.ipynb
    ("effective weight during forward pass is base plus low-rank product",
     "lora_walkthrough.ipynb", "w0 + a @ b"),
    ("bake the trained adapter into the model before deployment",
     "lora_walkthrough.ipynb", "folded into w0"),
    ("typical adapter rank values around single digits or a small teen",
     "lora_walkthrough.ipynb", "ranks of 4, 8, or 16"),
    # dpo_walkthrough.ipynb
    ("shape a policy without training a scalar reward",
     "dpo_walkthrough.ipynb", "without training a scalar reward model"),
    ("raise the log probability of the chosen answer over the rejected one",
     "dpo_walkthrough.ipynb", "upweights the log-probability of the preferred"),
    ("hyperparameter controlling how far the policy may drift",
     "dpo_walkthrough.ipynb", "how far the policy is allowed to drift"),
    ("use gentle optimisation to avoid overfitting the preference set",
     "dpo_walkthrough.ipynb", "long schedules overfit the preference set"),
    ("closed-form substitution of the reward inside the preference loss",
     "dpo_walkthrough.ipynb", "closed-form substitution"),
)


@dataclass(frozen=True)
class ChunkRow:
    text: str
    source: str


@dataclass(frozen=True)
class Score:
    recall_at_1: float
    recall_at_3: float
    mrr: float
    chunks: int
    mean_words: float


def _embedder() -> Embedder:
    which = os.getenv("S13_EMBEDDER", "deterministic").lower()
    if which == "ollama":
        return OllamaNomicEmbedder()
    return DeterministicEmbedder()


def _embed_document(embedder: Embedder, text: str) -> list[float]:
    method = getattr(embedder, "embed_document", embedder.embed)
    return method(text)


def _embed_query(embedder: Embedder, text: str) -> list[float]:
    method = getattr(embedder, "embed_query", embedder.embed)
    return method(text)


def _prepare(path: Path) -> str:
    prepared, _ = prepare_markdown(path.read_text())
    return prepared


def _rohan_v2_chunks(paths: list[Path], embedder: Embedder) -> list[ChunkRow]:
    rows: list[ChunkRow] = []
    for path in paths:
        prepared = _prepare(path)
        chunks = semantic_chunks(prepared, embedder, preprocess=False,
                                  segmenter=HeadingTopicSegmenter())
        for chunk in chunks:
            rows.append(ChunkRow(text=chunk.text, source=path.name))
    return rows


def _fixed_word_rows(paths: list[Path], *, words: int,
                     prepared: bool = True) -> list[ChunkRow]:
    rows: list[ChunkRow] = []
    for path in paths:
        text = _prepare(path) if prepared else path.read_text()
        for piece in fixed_word_chunks(text, words=words):
            if piece.strip():
                rows.append(ChunkRow(text=piece, source=path.name))
    return rows


def _score(rows: list[ChunkRow], queries: tuple[tuple[str, str, str], ...],
           embedder: Embedder) -> Score:
    """Chunk-level score.  A retrieval is correct only when the
    winning chunk (a) comes from the labelled document AND (b) actually
    contains the substring that answers the query."""
    vectors = [(row, _embed_document(embedder, row.text)) for row in rows]
    ok_at_1 = ok_at_3 = 0
    reciprocal_ranks: list[float] = []
    for question, gold, must_include in queries:
        query_vector = _embed_query(embedder, question)
        ranked = sorted(vectors, key=lambda pair: cosine(query_vector, pair[1]),
                        reverse=True)
        needle = must_include.lower()
        rank = None
        for position, (row, _) in enumerate(ranked, start=1):
            if row.source == gold and needle in row.text.lower():
                rank = position
                break
        if rank == 1:
            ok_at_1 += 1
        if rank is not None and rank <= 3:
            ok_at_3 += 1
        reciprocal_ranks.append(1.0 / rank if rank else 0.0)
    total = len(queries)
    words = [len(re.findall(r"\S+", row.text)) for row in rows]
    mean_words = sum(words) / len(words) if words else 0.0
    return Score(recall_at_1=ok_at_1 / total, recall_at_3=ok_at_3 / total,
                  mrr=sum(reciprocal_ranks) / total,
                  chunks=len(rows), mean_words=mean_words)


def _format_row(label: str, score: Score) -> str:
    return (f"{label:<40} {score.chunks:>6}  {score.mean_words:>10.1f}  "
            f"{score.recall_at_1:>8.2f}  {score.recall_at_3:>8.2f}  {score.mrr:>6.3f}")


def _bench(format_name: str, paths: list[Path],
           queries: tuple[tuple[str, str], ...],
           embedder: Embedder) -> list[str]:
    lines = [
        f"\n=== {format_name} — {len(queries)} labelled queries "
        f"(embedder: {type(embedder).__name__}) ===",
        f"{'strategy':<40} {'chunks':>6}  {'mean_words':>10}  "
        f"{'recall@1':>8}  {'recall@3':>8}  {'MRR':>6}",
        "-" * 92,
    ]
    rohan = _rohan_v2_chunks(paths, embedder)
    rohan_score = _score(rohan, queries, embedder)
    lines.append(_format_row("rohan_v2 + extraction", rohan_score))

    control_40 = _fixed_word_rows(paths, words=40, prepared=True)
    lines.append(_format_row("fixed_40_words + extraction",
                              _score(control_40, queries, embedder)))

    # Size-matched control on the *extracted* text so a "smaller windows win"
    # explanation is ruled out.
    matched = max(20, round(rohan_score.mean_words))
    control_matched = _fixed_word_rows(paths, words=matched, prepared=True)
    lines.append(_format_row(f"fixed_{matched}_words + extraction (size-matched)",
                              _score(control_matched, queries, embedder)))

    # The extraction proof: same chunker (fixed_40), same queries — but the
    # raw source (no prepare_markdown) reaches the embedder.  This is what a
    # naive ingest would do; the delta between this and fixed_40+extraction
    # is the value the extractor adds.
    raw_baseline = _fixed_word_rows(paths, words=40, prepared=False)
    lines.append(_format_row("fixed_40_words + RAW SOURCE (no extraction)",
                              _score(raw_baseline, queries, embedder)))
    return lines


def run() -> str:
    embedder = _embedder()
    latex_paths = sorted(
        path for path in (ROOT / "papers_tex").glob("*.tex")
        if "adversarial" not in path.name
    )
    jupyter_paths = sorted((ROOT / "papers_ipynb").glob("*.ipynb"))
    lines: list[str] = []
    lines += _bench("LaTeX (.tex)", latex_paths, LATEX_QUERIES, embedder)
    lines += _bench("Jupyter (.ipynb)", jupyter_paths, JUPYTER_QUERIES, embedder)
    return "\n".join(lines)


if __name__ == "__main__":  # pragma: no cover
    print(run())
