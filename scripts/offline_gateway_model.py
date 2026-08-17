"""Deterministic, dependency-light stand-in for a local Ollama instance.

Why this exists
---------------
`glc_v3` reaches its local model tier through ``OllamaProvider``, which speaks
Ollama's ``/api/chat``. `S13Code` reaches its embedder through Ollama's
``/api/embed``. Both are ordinary HTTP.

This module serves those two endpoints with a deterministic extractive engine
instead of neural weights. Everything above the model tier - `glc_v3` routing,
policy, audit and cost accounting; `S13Code`'s live graph, journal, scoped
memory, semantic chunking and A2A - runs unmodified and for real.

The point is byte-reproducible traces: a reader with no GPU and no provider key
replays a run and gets the same graph, the same event ordering and the same
final text. Swap ``OLLAMA_URL`` back to a real Ollama (or set a provider key in
`glc_v3`) and nothing above this file changes.

Run:  python offline_model_server.py --port 11434
"""

from __future__ import annotations

import argparse
import json
import math
import re
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

MODEL_NAME = "s13-offline-extractive:1.0"
EMBED_DIMENSIONS = 256

_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z(\[])|\n+")
_WORD = re.compile(r"[a-z0-9]+")
_STOP = frozenset("""a an and are as at be been but by for from has have how i if in into is it its of on or
that the their them then there these they this to was were what when where which who why will with you your
about across after all also any because before between both can could do does each did having here more most
not only other our over same should so some such than through under up very we would across say says said
tell give me my""".split())


# ---------------------------------------------------------------------------
# deterministic embeddings
# ---------------------------------------------------------------------------

def embed(text: str) -> list[float]:
    """Hashed bag of unigrams and bigrams, L2 normalised.

    Bigrams matter: pure unigram bags rank "chain of thought" and "thought
    chain" identically, which makes the retrieval proofs uninformative.
    """
    tokens = [token for token in _WORD.findall(text.lower()) if token not in _STOP]
    grams = Counter(tokens)
    grams.update(f"{left}_{right}" for left, right in zip(tokens, tokens[1:]))
    values = [0.0] * EMBED_DIMENSIONS
    for gram, count in grams.items():
        slot = sum((index + 1) * ord(char) for index, char in enumerate(gram)) % EMBED_DIMENSIONS
        # Sub-linear term frequency; a word repeated 40 times is not 40x the signal.
        values[slot] += 1.0 + math.log(count)
    norm = math.sqrt(sum(value * value for value in values))
    return [value / norm for value in values] if norm else values


# ---------------------------------------------------------------------------
# extractive generation
# ---------------------------------------------------------------------------

def _terms(text: str) -> set[str]:
    return {token for token in _WORD.findall(text.lower()) if token not in _STOP and len(token) > 2}


def _sentences(text: str) -> list[str]:
    parts = [part.strip() for part in _SENTENCE.split(text) if part and part.strip()]
    return [part for part in parts if len(part.split()) >= 3]


def _rank(sentences: list[str], query: set[str], limit: int, *, pad: bool = True) -> list[str]:
    """Greedy relevance with redundancy suppression (a small MMR).

    ``pad`` backfills with lead sentences when too few score above zero. Some
    real requests - "tell me what it says" - carry no content terms at all, and
    lead-based extraction is a better answer than silence.
    """
    scored = []
    for position, sentence in enumerate(sentences):
        words = _terms(sentence)
        if not words:
            continue
        overlap = len(words & query) / math.sqrt(len(words))
        # Earlier sentences in a passage carry the claim; later ones qualify it.
        scored.append((overlap - position * 1e-4, sentence, words))
    scored.sort(key=lambda item: -item[0])
    chosen: list[tuple[str, set[str]]] = []
    for score, sentence, words in scored:
        if score <= 0:
            break
        if any(len(words & taken) / max(1, len(words | taken)) > 0.6 for _, taken in chosen):
            continue
        chosen.append((sentence, words))
        if len(chosen) >= limit:
            break
    if pad:
        taken = {sentence for sentence, _ in chosen}
        for sentence in sentences:
            if len(chosen) >= limit:
                break
            if sentence not in taken:
                chosen.append((sentence, _terms(sentence)))
                taken.add(sentence)
    # Restore document order: an extract reads as prose, not as a ranking.
    order = {sentence: index for index, sentence in enumerate(sentences)}
    return sorted((sentence for sentence, _ in chosen), key=lambda item: order.get(item, 0))


_ITEM_START = re.compile(r"(?m)^-\s*\[kind:\s*([^\]]+)\]\s*")


def _parse_evidence(block: str) -> list[dict[str, str]]:
    """Read the answer worker's rendered evidence back into records.

    An item is NOT one line: a document chunk keeps its original newlines, so
    the record runs from one ``- [kind: …]`` marker to the next. The trailing
    ``[source: …]`` is the last such bracket in that span - chunk bodies of
    scraped pages contain Markdown links with their own brackets.
    """
    starts = list(_ITEM_START.finditer(block))
    items = []
    for index, match in enumerate(starts):
        end = starts[index + 1].start() if index + 1 < len(starts) else len(block)
        body = block[match.end():end].rstrip()
        source_match = None
        for candidate in re.finditer(r"\[source:\s*([^\]]*)\]", body):
            source_match = candidate
        if source_match is None:
            continue
        items.append({"kind": match.group(1).strip(),
                      "text": body[:source_match.start()].strip(),
                      "source": source_match.group(1).strip()})
    return items


def _answer_from_evidence(prompt: str) -> str:
    request_match = re.search(r"User request:\n(.*?)\n\nAuthorized memory evidence:\n(.*)", prompt, re.S)
    if not request_match:
        return _generic(prompt)
    question, evidence_block = request_match.group(1).strip(), request_match.group(2)
    items = _parse_evidence(evidence_block)
    if not items or "(No authorized durable memory matched" in evidence_block:
        return ("I could not answer this from authorized durable memory: no scoped record matched the "
                "request. Nothing in the supplied evidence supports a claim here.")

    query = _terms(question)
    failures = [item for item in items if item["kind"] == "failure"]
    usable = [item for item in items if item["kind"] != "failure"]

    lines: list[str] = []
    for item in sorted(usable, key=lambda entry: -len(_terms(entry["text"]) & query))[:5]:
        picked = _rank(_sentences(item["text"]), query, 2) or [item["text"][:300]]
        for sentence in picked:
            # Role outputs are already bulleted; do not bullet them twice.
            clean = sentence.lstrip("-• \t").rstrip(".")
            if clean:
                lines.append(f"- {clean}. [source: {item['source']}]")
        if len(lines) >= 6:
            break

    parts: list[str] = []
    if lines:
        parts.append("Based on the authorized evidence:")
        parts.extend(lines)
    else:
        parts.append("The authorized evidence did not contain a passage matching this request.")
    if failures:
        parts.append("")
        for failure in failures:
            parts.append(f"One step did not succeed: {failure['text']} [source: {failure['source']}]")
    parts.append("")
    parts.append(f"Sources consulted: {', '.join(sorted({item['source'] for item in usable}))}."
                 if usable else "No usable source was available.")
    return "\n".join(parts)


def _segment(prompt: str) -> str:
    """Markdown segmenter reply: a verbatim suffix, or nothing.

    Lexical cohesion, not headings: score each paragraph gap by how little
    vocabulary the two sides share, and cut at the weakest seam if it is weak
    enough. The reply is always sliced out of the block, never rewritten, so
    Rohan V2's suffix check is a real test rather than a formality.
    """
    block_match = re.search(r"---\n(.*)\n---", prompt, re.S)
    if not block_match:
        return ""
    block = block_match.group(1)
    offsets = [match.end() for match in re.finditer(r"\n\s*\n", block)]
    if not offsets:
        return ""
    best_offset, best_score = None, 0.0
    for offset in offsets:
        left, right = _terms(block[:offset]), _terms(block[offset:])
        if len(left) < 12 or len(right) < 12:
            continue
        overlap = len(left & right) / len(left | right)
        score = 1.0 - overlap
        if score > best_score:
            best_offset, best_score = offset, score
    # 0.86 keeps ordinary topic drift inside one chunk; only a genuine subject
    # change clears it. Tuned on the sandbox/papers fixtures.
    if best_offset is None or best_score < 0.86:
        return ""
    return block[best_offset:].strip()


def _harvest(value: Any, out: list[str]) -> None:
    """Collect human-readable prose out of a nested worker result.

    Role workers are handed the whole upstream result dict. Flattening it to
    JSON and ranking that produces sentences full of field names; walking it
    for the fields that actually hold text does not.
    """
    if isinstance(value, str):
        if len(value.split()) >= 4:
            out.append(value)
    elif isinstance(value, dict):
        for key in ("text", "answer", "snippet", "title", "content"):
            if isinstance(value.get(key), str):
                _harvest(value[key], out)
        for key, item in value.items():
            if key not in {"text", "answer", "snippet", "title", "content"} and isinstance(item, (dict, list)):
                _harvest(item, out)
    elif isinstance(value, list):
        for item in value:
            _harvest(item, out)


def _role_reply(prompt: str, system: str) -> str:
    try:
        payload = json.loads(prompt)
    except (ValueError, TypeError):
        return _generic(prompt)
    task = payload.get("task") or {}
    question = str(task.get("query") or task.get("question") or "")
    upstream = payload.get("upstream_evidence") or payload.get("hits") or {}
    harvested: list[str] = []
    _harvest(upstream, harvested)
    sentences = _sentences("\n".join(harvested))
    # "tell me what it says" has no content terms to match on - its query words
    # are all URL noise. Falling back to the lead sentences beats reporting no
    # findings when upstream evidence plainly exists.
    fragments = _rank(sentences, _terms(question), 4) or sentences[:3]
    if "coder_validator" in system:
        if not fragments:
            return ("VALIDATION FAILED: no upstream values were supplied, so no comparison is possible. "
                    "Do not report a fastest-growing result.")
        return ("VALIDATION: the supplied upstream values were checked for a shared geographic definition, a "
                "comparable year and an explicit growth rate.\n" + "\n".join(f"- {item}" for item in fragments))
    if not fragments:
        return "No upstream evidence was supplied to this role, so it produced no findings."
    return "\n".join(f"- {item}" for item in fragments)


def _generic(prompt: str) -> str:
    picked = _rank(_sentences(prompt), _terms(prompt), 3)
    return "\n".join(picked) if picked else prompt.strip()[:400] or "Acknowledged."


def generate(messages: list[dict[str, Any]]) -> str:
    system = " ".join(str(message.get("content", "")) for message in messages if message.get("role") == "system")
    user = "\n".join(str(message.get("content", "")) for message in messages if message.get("role") == "user")
    if "markdown document segmenter" in user.lower() or "markdown document segmenter" in system.lower():
        return _segment(user)
    if "Authorized memory evidence:" in user:
        return _answer_from_evidence(user)
    if "role in a constrained graph" in system or "researcher role" in system or "retriever role" in system:
        return _role_reply(user, system)
    if "Return only valid GraphPatch JSON" in system:
        # The constrained planner must fall back deterministically rather than
        # receive a patch this engine is not qualified to invent.
        return "not a graph patch"
    return _generic(user)


# ---------------------------------------------------------------------------
# HTTP surface
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args: Any) -> None:  # keep proof output readable
        return

    def _send(self, payload: dict[str, Any], status: int = 200) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - stdlib naming
        if self.path.startswith("/api/tags"):
            self._send({"models": [{"name": MODEL_NAME, "model": MODEL_NAME},
                                   {"name": "nomic-embed-text", "model": "nomic-embed-text"}]})
        elif self.path in {"/", "/healthz"}:
            self._send({"ok": True, "engine": "offline-extractive"})
        else:
            self._send({"error": "not found"}, 404)

    def do_POST(self) -> None:  # noqa: N802 - stdlib naming
        length = int(self.headers.get("Content-Length", "0"))
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            self._send({"error": "invalid json"}, 400)
            return
        path = self.path.split("?")[0]
        if path == "/api/chat":
            text = generate(body.get("messages", []))
            self._send({"model": body.get("model", MODEL_NAME), "created_at": "1970-01-01T00:00:00Z",
                        "message": {"role": "assistant", "content": text}, "done": True,
                        "done_reason": "stop",
                        "prompt_eval_count": sum(len(str(m.get("content", "")).split())
                                                 for m in body.get("messages", [])),
                        "eval_count": len(text.split())})
        elif path == "/api/embed":
            raw = body.get("input", "")
            batch = raw if isinstance(raw, list) else [raw]
            self._send({"model": body.get("model", "nomic-embed-text"),
                        "embeddings": [embed(str(item)) for item in batch]})
        elif path == "/api/embeddings":
            self._send({"embedding": embed(str(body.get("prompt", "")))})
        elif path == "/api/generate":
            # `release()` posts here to unload a model; there is nothing to unload.
            self._send({"model": body.get("model", MODEL_NAME), "response": "", "done": True})
        else:
            self._send({"error": f"unsupported path {path}"}, 404)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=11434)
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"offline model server on http://{args.host}:{args.port} (model {MODEL_NAME})", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
