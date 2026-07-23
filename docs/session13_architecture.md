# Session 13 Architecture — glc_v3's Four New Pieces

Session 9 built an agent that could plan and use tools. Session 11 gave it
channels. Session 12 put walls around components that shouldn't trust one
another. Session 13 makes the agent **continue**: after one worker returns,
after the process restarts, across a second conversation, and when part of the
work belongs to an agent built by somebody else.

glc_v3 keeps the gateway and channel work from earlier sessions (without the
Session 12 security layer) and adds four pieces that work together:

1. a **live task graph** that grows from outcomes instead of a whole plan committed up front
2. a **memory service** with explicit ownership, provenance, and lifecycle
3. **Rohan's semantic chunking V2** — a local model finds topic boundaries before Nomic embeds
4. an **A2A boundary** so a remote agent can join the graph without inheriting local authority

This document maps each piece to the actual code in this repo (`S13Code`,
mounted into `glc_v3` at HTTP port 8113) and then walks the "continue" story
end to end.

---

## 1. Live task graph

**Code:** [`s13code/core/live_graph/core.py`](../s13code/core/live_graph/core.py),
[`s13code/core/live_graph/store.py`](../s13code/core/live_graph/store.py)

### From first principles: four nouns

The whole system reduces to four nouns.

| Noun | Plain meaning |
|---|---|
| Task | One named unit of work with a stable ID, a skill, and typed input. |
| Event | Something that has already happened: a run began, a task succeeded, a task failed, an external result arrived. |
| Snapshot | The graph exactly as it is now: nodes, states, edges, and whether the run is finished. |
| Patch | The only legal way the planner changes the graph after seeing one event. |

The patch is the important choice. The model does not receive a Python object
it can mutate. It proposes a small, validated change:

```python
@dataclass(frozen=True)
class GraphPatch:
    add: tuple[TaskSpec, ...] = ()
    connect: tuple[tuple[str, str], ...] = ()
    cancel: tuple[str, ...] = ()
    wait: tuple[str, ...] = ()
    resume: tuple[str, ...] = ()
    finish: bool = False
    reason: str = ""
```

Read those fields as six ordinary sentences:

- **add** — this outcome made new work possible.
- **connect** — this new work depends on this earlier work.
- **cancel** — this outcome made some work unnecessary.
- **wait** — this node is alive, but the next event must come from outside
  this process.
- **resume** — the external event has arrived; the parked node can continue.
- **finish** — the completion contract is now satisfied.

The node states are equally literal:

```
pending → running → succeeded
                  ↘ failed
pending/running   → cancelled
pending/running   → waiting → pending → running
```

`waiting` is not failure and it is not a slow coroutine. It means the local
runtime has deliberately released the worker while it waits for a human
approval, a webhook, an A2A push, or any other external event. That
distinction is what lets an agent sleep for six hours without holding a
Python task or a machine open for six hours — see [§4, A2A boundary](#4-a2a-boundary)
for the concrete mechanism (`WAITING` → `A2AGraphBridge.dispatch_waiting()` →
`GraphPatch(resume=...)`) that turns this state into a real, working seam
rather than just a diagram.

### The executor loop, from first principles

The whole runtime idea fits in one loop:

```python
while not finished:
    launch_ready_nodes(up_to=max_workers)
    done = await asyncio.wait(in_flight, return_when=asyncio.FIRST_COMPLETED)

    for outcome in done:
        event = store.record_outcome(outcome)
        patch = await planner.plan(store.snapshot(), event)
        store.apply_patch(patch, trigger_event=event.sequence)
        cancel_workers_the_patch_cancelled()
```

There is no wave-wide barrier. Suppose London, Paris, and Berlin researchers
start together. London finishes first and reveals that the task needs a
currency normalizer. The graph may add and launch that normalizer while Paris
and Berlin are still running. `gather()` over a fixed list cannot do that,
because the list and the barrier were chosen before any result existed. This
is the pseudocode form of the exact same `FIRST_COMPLETED` loop implemented at
`core.py:97-169` and traced concretely in the search/fetch/distill/answer
walkthrough above.

#### The planner is powerful, and fenced

glc_v3 uses two planners together, matching `DeterministicPlanner` and
`ConstrainedGraphPatchPlanner` described under "Planners" below:

- The **deterministic capability planner** understands known intents and
  invariants: a file must be indexed before it is recalled; evidence must
  exist before the answer; a birthday fact must be durable before calendar
  files are written. It is the safe fallback.
- The **constrained model planner** receives the original goal, current
  snapshot, and newest event. It may propose only registered roles and a
  valid `GraphPatch`. Unknown skills, duplicate task IDs, invalid edges,
  widened file access, and malformed output are rejected. If the model cannot
  produce a legal patch, the deterministic planner continues the run.

This division is deliberate. **The model decides what is useful. Code decides
what is possible.**

#### A live graph has to survive death

An in-memory graph is a demo. A real graph is an event journal plus current
state — this is exactly what `GraphStore`'s SQLite journal (`runs`, `nodes`,
`edges`, `events`, `patches`) provides, described under "Durable state" below.
Every run persists:

- the original prompt and ownership scope,
- every task and edge,
- every state transition,
- every result and failure,
- every patch and the event that triggered it.

The last item makes patch application idempotent. If event 42 already
triggered a patch, replaying event 42 after a crash does not add the same
nodes twice. On restart, succeeded nodes stay succeeded. Nodes that were
running return to pending, because the process died before it could record an
outcome. Terminal events that landed before their planner patch are replayed
before new work launches — this is `GraphStore.resume()` plus
`_replay_pending_planner_events()`, detailed under "Resuming after a process
restart" below.

The invariant is:

> An outcome is durable before it is allowed to create more work.

That one ordering prevents the two ugliest crash bugs: losing a result that
already happened, and launching its follow-up twice.

### The core idea

A `Planner` is never asked for a complete DAG. It receives one
`GraphSnapshot` plus one `Event` and returns a `GraphPatch` — the *only* way a
planner is allowed to mutate the graph:

```python
GraphPatch(add=(...,), connect=((parent, child),), cancel=(...,),
           wait=(...,), resume=(...,), finish=False, reason="...")
```

That keeps a plan capable of expanding, cancelling, or waiting as real
outcomes land, instead of pretending the whole future is knowable at the
start (`core.py:1-7`).

### Execution loop

`LiveGraphExecutor.run()` (`core.py:97-169`) is a bounded-parallelism loop:

- fills free worker slots (`max_workers`, default 4 — `runtime.py:414`) with
  every node whose parents have all `succeeded` (`store.ready()`,
  `store.py:100-108`)
- awaits `asyncio.wait(..., return_when=FIRST_COMPLETED)` — **one** task
  completing triggers a replan while its siblings are still running
  (`core.py:136-158`); this is the literal answer to "continue after one
  worker returns"
- records the outcome durably (`store.record_outcome`) before calling the
  planner, so a crash between "task finished" and "graph replanned" is
  recoverable rather than silently lost
- if a sibling's replan cancels an in-flight task, its late result is
  discarded — "cancellation is a graph decision, not an execution race the
  worker gets to win" (`core.py:148-154`)

### Durable state

`GraphStore` (`store.py`) is a SQLite journal: `runs`, `nodes`, `edges`,
`events` (an append-only sequence), and `patches` (one row per triggering
event, used for idempotency). Every mutation — `start`, `mark_running`,
`record_outcome`, `apply_patch` — commits inside one SQLite transaction, so
"the event happened" and "the graph changed because of it" are atomic
together (`store.py:59-66`, `118-125`, `137-206`).

`apply_patch` also enforces the graph's invariants before committing:
duplicate ids, edges to unknown nodes, self-loops, illegal state transitions
for cancel/wait/resume, and a cycle check run *after* edges are staged inside
the still-rollback-able transaction (`store.py:144-175`).

### Resuming after a process restart

`GraphStore.resume()` demotes any node stuck in `RUNNING` (because the
process died mid-execution) back to `PENDING` — its earlier attempt stays
visible in the event journal, it just isn't lost (`store.py:74-81`).
`LiveGraphExecutor.run(resume=True)` then calls
`_replay_pending_planner_events()`: every terminal event
(`run_started`/`task_succeeded`/`task_failed`) that has no matching row in
`patches` gets replanned before any new work launches (`core.py:104-112`,
`204-208`). Planner outcomes and their journalled triggers are "separately
crash-safe" by construction.

### Worked example: watch the old graph lie

**Prompt:** *"Search for 'Python asyncio best practices', read the top 3
results, and give me a short numbered list of the advice they agree on."*

A Session 9-style planner usually returns a complete graph immediately:

```
search → fetch result 1 → fetch result 2 → fetch result 3 → distill → answer
```

It looks intelligent, but one detail makes it risky: **before `search` runs,
the system does not know which URLs exist.** It has invented three future
tasks whose inputs may be wrong. The same failure gets expensive on a less
tidy prompt — "research three cities" can spawn ten workers, a verifier, a
formatter, and three fallbacks, when the first two results might already
settle the question. A planner that draws the whole graph once assumes
determinism, but the entire reason to work with LLMs is that the world
*isn't* deterministic.

This prompt was run against S13Code's live graph (`POST /v1/agent/runs`,
`run-12a718153402`) to check whether it actually avoids that lie. The
`graph_patched` events — the only channel through which a planner may mutate
the graph — tell the real story, in order:

| seq | trigger | planner added | reason |
|---|---|---|---|
| 104 | 103 | `search` only | *"first frontier selected for search_fetch"* |
| 107 | 106 (search `task_succeeded`) | `fetch_1`, `fetch_2`, `fetch_3`, wired to `search` | *"search outcome discovered concrete pages; fetch them in parallel"* |
| 116 | 115 (all fetches landed) | `distill`, wired to all three fetches | *"research evidence landed; specialist synthesis can begin"* |
| 119 | 118 (distill succeeded) | `answer`, wired to distill + all fetches + search | *"specialist synthesis completed"* |
| 122 | 121 (answer succeeded) | — | *"grounded answer produced"* (`finish=True`) |

Critically, the `fetch_1/2/3` nodes did not exist until *after* `search`
had a real result, and their stored `input` is the actual returned URLs —
nothing guessed:

```
fetch_1 input: {'url': 'https://realpython.com/async-io-python/'}
fetch_2 input: {'url': 'https://docs.python.org/3/library/asyncio.html'}
fetch_3 input: {'url': 'https://www.c-sharpcorner.com/article/python-asyncio-complete-practical-guide-for-concurrent-io/'}
```

This is `DeterministicPlanner`'s branch at `event.node_id == "search" and
event.kind == "task_succeeded"` (`runtime.py:172-179`): it adds fetch tasks
from `hits[url]` in the search *outcome's payload*, not from a plan drawn
before `search` ever executed. Likewise `distill` isn't added until every
fetch has reached a terminal state, and `answer` isn't added until `distill`
succeeds — each stage of the graph is a reaction to an outcome, not a
pre-committed node waiting for its inputs to catch up.

#### The correction, stated plainly

> The graph may contain only work the system can justify now. An outcome
> earns the next piece of graph.

For this prompt, glc_v3 starts with exactly one node:

```
run_started
  └── graph_patched: add [search]
        └── task_started: search
```

`search` returns three URLs. Only then does the graph gain three fetches:

```
task_succeeded: search (3 URLs discovered)
  └── graph_patched: add [fetch_1, fetch_2, fetch_3]
        ├── task_started: fetch_1
        ├── task_started: fetch_2
        └── task_started: fetch_3
```

All three fetches start together because they are now independent *and*
justified — they don't wait on one another to finish before the runtime
notices an outcome. This is the same `FIRST_COMPLETED` executor loop
described above: it waits for one result, hands that outcome to the planner,
keeps the other workers alive, and fills whatever worker slot the new patch
opens. When the evidence is complete, the graph adds a distiller, then an
answer worker — never earlier.

The run completed end-to-end and produced a sourced, 6-point numbered list of
agreed advice (provider `nvidia`/`deepseek-v4-pro`), grounded in the three
pages that were actually fetched. The specific wording varies by provider run
— this instance surfaced I/O-bound usage, `asyncio.run()`, session reuse,
async context managers, offloading blocking code, and awaiting every created
task; a differently-phrased six-point list (I/O-bound work, never block the
event loop, await/schedule coroutines, async context managers, bounded
concurrency, task-exception handling) is just as valid a synthesis of the
same three sources. That variance is expected, not a bug — see the
non-determinism point below.

What matters more than the wording is the **order in which the evidence came
into existence**: the graph did not know the URLs until `search` returned
them.

That is what "live" means here. It does not mean an animated DAG on a
dashboard. It means the data structure changes because the world answered
back. This is how Claude Code, Hermes, and other real agents work — and it
is one of the biggest drawbacks of the EAG V1/V2/V3 code up to this session.

### Planners

- `DeterministicPlanner` (`runtime.py:129-213`) — a big, explicit `if/elif`
  chain keyed on `(mode, event.node_id, event.kind)`. `mode` comes from
  `_work_intent()` (`runtime.py:26-79`), a **regex-based, non-LLM** router
  over the prompt that decides the first frontier (index a directory, read a
  file, fetch URLs, search-and-synthesize, structured population comparison,
  a birthday-reminder flow, or fall back to a memory recall). The LLM never
  gets to invent filesystem paths or network targets — only this fixed
  registry can.
- `ConstrainedGraphPatchPlanner` (`s13code/planner.py`) — an optional LLM
  planner (enabled via `S13_PLANNER_LLM=1`) that may propose new
  **role-labelled** nodes (`researcher`, `retriever`, `distiller`,
  `summariser`, `formatter`, `coder_validator` — never raw tools) as strict
  JSON. Anything that fails schema/id/role validation falls back to the
  deterministic planner (`planner.py:35-45`). Roles never call tools
  directly; the runtime always maps a role to a safe local skill
  (`planner.py:14`, `runtime.py:372-402`).

### Worked example: a routing gap in `_work_intent()`, found and fixed

**Prompt:** *"For Lagos, Cairo, and Kinshasa, find current populations and
growth rates and tell me which is growing fastest."*

`data/testresult/trace.txt` (lines 93–109) shows this exact prompt running
end to end and landing on:

```
task_started: recall
task_succeeded: recall
task_started: search
task_succeeded: search
task_started: answer
task_succeeded: answer
```

> The provided evidence does not contain information regarding the current
> populations or growth rates for Lagos, Cairo, or Kinshasa. Consequently,
> there is insufficient evidence to determine which of these cities is
> growing the fastest.

That is not a replanning failure — the graph never planned per-city research
at all. `_work_intent()`'s population regex at the time only matched
`"populations? of (.+?)..."`, i.e. the city list stated *after* the keyword,
as in the working §1/§2 worked examples ("*populations of* London, Paris,
Berlin", "*populations of* Mumbai, Cairo, and Lagos"). This prompt states the
city list *before* the keyword ("For Lagos, Cairo, and Kinshasa, find current
populations..."), so the regex never matched, `mode` fell through to the
final default, `"memory"`, and `DeterministicPlanner` did exactly what that
branch is written to do: one `recall` against local memory, and — since
memory had no non-transcript evidence — one broad `web_search` using the
*entire prompt sentence* as its query (the `mode == "memory" and not
has_real_evidence` branch, same code path documented under §1's "Planners").
One unfocused search over a whole sentence predictably returned nothing
usable for three separate cities, and the answer worker correctly reported —
from its own narrow view — that the evidence it had been handed was
insufficient. The bug was never in the answer worker; it was that the router
upstream never gave the graph a chance to search per city.

**The fix** replaces the single anchored phrase regex with a word-order
agnostic extractor, `_extract_entity_list()` (`runtime.py:42-66`): it scans
the whole prompt for Title-Case runs joined by commas/"and", strips leading
filler words (`_ENTITY_LIST_STOPWORDS`, `runtime.py:35-39` —
`for`/`find`/`between`/`of`/... ) and trailing punctuation from each item,
and keeps the *longest* run that has 2+ items. `_work_intent()`'s population
branch (`runtime.py:106-114`) now just checks `\bpopulations?\b` appears
anywhere in the prompt and hands off to the extractor, rather than requiring
one specific clause shape. The `structured_population` trigger words were
also widened from just `"structured"`/`"growing fastest"` to include
`"fastest growing"` and `"growth rate"` (`runtime.py:109`), so more natural
phrasings of the same intent still get the distiller→validator path instead
of the plain `parallel_search` mode.

**Verifying the fix actually changed graph shape, not just the regex.** A
regression test, `test_population_prompt_with_city_list_before_keyword_still_fans_out`
(`tests/test_s13_nonbrowser_regressions.py`), posts this exact prompt to
`/v1/agent/runs` and asserts on the real `graph_patched` events and node
states — `add: [search_1, search_2, search_3]`, and `distill`/`validate`
both reaching `succeeded` — not just that `_extract_entity_list()` returns
the right Python list in isolation. That matters because two planners exist
in this codebase (§1, "Planners"): `S13_PLANNER_LLM` is unset in both `.env`
and `.env.example`, so `DeterministicPlanner` — not
`ConstrainedGraphPatchPlanner` — is what actually produced the trace above,
and it's the same planner the regression test exercises. If
`S13_PLANNER_LLM=1` were ever turned on, graph shape would come from an LLM
call instead, and `_extract_entity_list()` wouldn't be in that path at all —
a live-LLM-planner regression would need its own worked example, not this
one.

---

## 2. Memory service

**Code:** [`s13code/core/memory/models.py`](../s13code/core/memory/models.py),
[`s13code/core/memory/store.py`](../s13code/core/memory/store.py),
[`s13code/core/memory/vector_index.py`](../s13code/core/memory/vector_index.py)

The package docstring states its boundary plainly: it "deliberately has no
dependency on the graph runner or gateway. Those layers call this service;
they do not get to bypass its scope and audit rules"
(`core/memory/__init__.py:1-6`).

### What may be saved — kinds and write rules

`MemoryKind`: `working, episode, fact, playbook, policy, audit,
document_chunk` (`models.py:14-21`). `MemoryStore._assert_write_allowed`
(`store.py:66-73`) enforces:

- every durable record (anything except `working`/`audit`) needs at least
  one `SourceRef` — no unsourced claims become memory
- only `operator`/`system` principals may write `policy`
- only the `gateway` role may append `audit`

### Who owns it — scope

`MemoryScope(tenant_id, project_id, user_id, agent_id, run_id)`
(`models.py:24-31`) is an ownership *path*: missing lower levels mean
broader scope. `_scope_where()` builds a SQL predicate where a broader record
(`NULL` at a lower level) is visible from a narrower request, but a narrower
record never leaks upward or sideways (`store.py:202-211`) — this is what
lets a tenant's shared documents be visible to every user in that tenant
while one user's private fact stays private.

### Where it came from — provenance

`SourceRef(uri, author, captured_at, excerpt)` (`models.py:42-46`) and
`Principal(id, role)` (`models.py:34-38`, "identity of the caller, not an
LLM-supplied string in a prompt") travel with every record. Document
ingestion additionally tracks `source_sha256`/`prepared_sha256` per version
(`store.py:137-185`).

### What has replaced it — lifecycle

A record has `status: current | superseded | expired`, `valid_from`,
`valid_to`, and `supersedes_id`. Writing a record with `supersedes_id` set
requires the old record to exist, share the same scope and kind, and
currently be `status="current"` — then the old record flips to `superseded`
in the same write (`store.py:83-90`, `100-101`). `recall()` by default only
returns `current`, non-expired records (`store.py:216-218`); callers pass
`include_history=True` to see the rest (used by `audit_events`,
`store.py:332-333`).

### Document ingestion — versioning and idempotency

`ingest_document()` (`store.py:137-185`) hashes the raw source and the
preprocessed text. If both hashes match the currently active version, the
call is a no-op that returns the existing record ids (`idempotent: true`,
`store.py:145-150`) — re-indexing an unchanged file does not duplicate
chunks. Otherwise it atomically supersedes the previous version's document
row and every one of its `document_chunk` records, inserts the new chunks,
and appends one audit record, all inside a single SQLite transaction
(`store.py:154-182`).

### A document version appears all at once

Indexing can fail halfway through — Ollama unavailable, an embedding call
failing, the process dying after chunk three of ten — and retrieval must
never see half of a new version. `ingest_document()` stages the whole
version inside one `with self.db:` block (`store.py:154-178`):

```
begin transaction
  identify source URI + content hash
  extract and chunk
  write every chunk and source span
  write embeddings/index mapping
  mark previous version superseded
  mark new version current
commit
```

Read against the real code, one step is more precise than the pseudocode
suggests: the *previous* version is marked superseded **before** the new
rows are inserted, not after (`store.py:156-157`), and each chunk's
embedding is computed and written as part of the same transaction
(`_embed_document` inside `_write`, called at `store.py:173`, itself
invoked from within the `with self.db:` block). The FAISS **index
mapping**, though, is deliberately a separate step run only after the
transaction commits (`_ensure_vector_index()`, `store.py:183`) — consistent
with §9's "two stores, not one winner": SQLite (including each chunk's
`embedding_json`) is what the transaction protects, and FAISS is rebuilt
from SQLite afterward, safely, even if that rebuild step itself never runs
(the next access notices the mismatch and repairs it).

If any step inside the transaction fails, `with self.db:` rolls back
everything staged so far — the new document row, every new chunk, the
audit record — and the previous complete version, still marked `active`,
remains current (`store.py:179-182`, comment: "the existing vector sidecar
remains valid"). An unchanged source hash short-circuits before any of this
runs and returns the existing version untouched. A changed source creates
a new version and supersedes the old one in the same transaction — the old
version's rows flip to `superseded`, they are never deleted.

### Neighbour expansion never crosses scope or version

When `recall()` expands into neighbouring chunks (`store.py:270-290`), the
neighbour query filters on `status='current'`, the **same**
`document_id`, and the **same** `document_version` as the hit that
triggered it — a hit from an older, superseded version can never pull in
neighbours from a newer one, or vice versa. Worth being precise about the
scope mechanism here, since the neighbour query itself carries no explicit
`tenant_id`/`project_id`/... clause: `document_id` isn't just the source
URI, it's derived from the **entire scope tuple plus the source URI**
hashed together (`_document_id`, `store.py:131-135`). A foreign tenant's
document, even one indexed from the identical file path, gets a completely
different `document_id`. So the neighbour query doesn't need to re-check
scope explicitly — it structurally cannot resolve to another tenant's or
user's document, because the only `document_id` values a caller can ever
hand it are ones that already came out of the first, scope-authorized
`recall()` query. Adjacency is not a second, separate permission; it rides
on the same one already granted.

### Worked example: a corpus indexed by discovery, not enumeration

**Prompt:** *"Index every .txt file under papers/. Confirm how many chunks
were indexed in total."*

`_work_intent()`'s `index_directory` regex (`runtime.py:34-41`) matches and
returns a single initial task, `list_directory`. Confirmed live against the
running server: the planner does not know the five paper filenames until
`list_directory` actually returns them — only then does it patch in five
independent `index_1`..`index_5` nodes, one per discovered path
(`runtime.py:159-167`, the same "outcome earns the next piece of graph"
mechanism §1's worked example already demonstrates). The real graph from
this run:

```
list_directory → index_1 (attention.txt)
               → index_2 (cot.txt)
               → index_3 (dpo.txt)
               → index_4 (lora.txt)
               → index_5 (react.txt)
```

All five succeeded and were freshly indexed (`idempotent: false` on every
one — this was a first pass, not a repeat), and cross-document questions
afterward go through the same `memory_recall`/`answer_with_evidence` path
already documented above — there is no separate "corpus mode" or demo-only
retrieval branch anywhere in the skill registry (`runtime.py:409-414`).

The chunk count is where this worked example is honest rather than tidy.
The documented target — 19 chunks total (Attention 4, Chain-of-Thought 2,
DPO 4, LoRA 4, ReAct 5) — is what a healthy `phi4:latest` boundary call
produces per paper. Reproducing this run live just now hit the exact same
persistent `phi4:latest` `HTTP 500` already noted in §3's chunking worked
example — not a one-off this time, but confirmed consistent across two
separate testing passes in this environment — so every one of the five
papers fell back to a single whole-region chunk instead
(`segmenter_failed_fallback_to_block`), for a real total of **5**, not 19.
The graph shape, the discovery-before-indexing ordering, and the atomic
per-document transaction are exactly as designed and confirmed live; the
specific 19-chunk breakdown is a healthy-segmenter result this session's
local Ollama isn't currently producing, and the honest number is the one
actually observed, not the documented target.

### Retrieval — hybrid, scope-first

`recall()` (`store.py:213-290`):

1. builds the scope-authorized candidate set **first** (SQL `WHERE`, not a
   post-filter)
2. asks the persisted FAISS index for global ANN candidates — FAISS itself
   is scope-blind, "authorization still happens before a record is returned;
   a wider search merely avoids a foreign tenant consuming the first few
   approximate candidates" (`store.py:233-235`)
3. adds an FTS5 lexical boost (`+0.20`) and a small content-quality prior
   that penalizes tiny chunks, nav boilerplate, and link-dense scraped text
   (`store.py:239-264`, `310-330`)
4. re-embeds any record whose stored embedding's `fingerprint` doesn't match
   the current embedder, lazily and in place — "a new embedding model must
   not make old memory unsearchable" (`store.py:252-260`)
5. optionally expands the result set to neighbouring chunks of the same
   document version (`expand_neighbors`, `store.py:270-289`), used by
   corpus-style recall in `runtime.py:222-223`

### Persistence

`PersistentFaissIndex` (`vector_index.py`) is a thin `IndexFlatIP` seam that
"only maps embedding vectors to record ids; it never authorizes a retrieval
result" (`vector_index.py:1-5`) — persisted as `memory.faiss` +
`memory.faiss.ids.json` beside the SQLite file, rebuilt whenever the set of
current, embedded, non-audit/policy record ids changes (`store.py:116-128`).

### The memory problem, restated smaller than it sounds

A weak implementation embeds the whole conversation and retrieves whichever
chunk lands mathematically nearby the next time a topic recurs. That is
similarity search over an ungoverned transcript, not memory. The useful
question is narrower: **what should survive this turn, for whom, and with
what evidence?** Five parts answer it, each mapped to a piece of this
section already documented above:

| Part | What it means | Where it's enforced |
|---|---|---|
| Type | a fact is not a chat transcript and not a policy | `MemoryKind` (`models.py:14-21`) |
| Scope | it belongs to this tenant, project, user, agent | `MemoryScope` / `_scope_where` (`store.py:202-211`) |
| Source | who actually said it, in which run | `SourceRef` (`models.py:42-46`) |
| State | current until corrected, then superseded, not erased | `status`/`supersedes_id` (`store.py:83-90`) |
| Authority | an agent may propose a fact; it may not write policy or forge audit | `_assert_write_allowed` (`store.py:66-73`) |

On that last point precisely: `_assert_write_allowed` requires
`principal.role in {"operator", "system"}` for `policy` and
`principal.role == "gateway"` for `audit`. Every agent-authored write in this
runtime — facts included — carries `Principal("gateway", "gateway")`
(`runtime.py:321-332`), so this call path can *never* satisfy the policy
gate no matter what a prompt claims. The audit half is narrower than it
sounds, though: that same principal's role would satisfy the audit gate too
if anything ever tried to write `kind=audit` through it — what actually
stops it is that `remember_explicit_fact` only ever constructs a `fact`
record and never attempts an audit write, not a role check that forbids it
specifically. Worth being precise about, since "may not forge audit history"
is doing more rhetorical work than the role check alone provides.

That collapses to one sentence: **memory is a typed, owned, sourced record;
search is only how candidate records get found again later.**

### Seven kinds, because different things must behave differently

The store is one table with a `kind` column, not seven tables — but a plain
free-text tag would have let compaction erase exactly the distinctions that
matter: a fact can be superseded, a policy needs a stronger writer, an audit
event cannot be edited by the model, a working note should disappear, a
document chunk needs a source span and neighbours. If those differences
lived only in a prompt instead of in the record's own type, they would be as
erasable as anything else in that prompt.

| Kind | What belongs there | Who may actually write it (verified) |
|---|---|---|
| `working` | scratch state for one run | anyone — no role check, no `SourceRef` required |
| `episode` | what happened in a run, including the request and the answer | anyone who can supply a `SourceRef` |
| `fact` | a stable claim: a birthday, a preference, a project decision | anyone who can supply a `SourceRef` |
| `playbook` | a procedure worth reusing | anyone who can supply a `SourceRef` — **but see below** |
| `policy` | a rule that constrains behavior | `principal.role in {"operator", "system"}` only |
| `audit` | what the system actually did | `principal.role == "gateway"` only |
| `document_chunk` | a sourced span of an indexed document | the indexer path (`ingest_document`) |

`_assert_write_allowed` (`store.py:66-73`) is the only enforcement point,
and it is worth being precise about what it actually restricts: **only
`policy` and `audit` carry a role check.** `fact`, `playbook`, and `episode`
share one weaker rule — a `SourceRef` is required, full stop, no principal
role is inspected. That is a real, deliberate asymmetry (a policy needs a
stronger writer; a fact does not), not an oversight — but it does mean nothing
in the store itself stops any sourced write from claiming to be a `fact`.

`playbook` deserves its own flag: `MemoryKind.PLAYBOOK` is defined
(`models.py:18`) and appears in one other place in the whole codebase —
as a member of the *read* filter list inside the `recall` skill
(`runtime.py:218`). No code path anywhere constructs a
`MemoryRecord(MemoryKind.PLAYBOOK, ...)`. The "authorized learning path"
writer in the table above describes the intended design, not a promotion
mechanism that exists yet — a repeated successful procedure is not
currently turned into a playbook by anything in this session's code.

### Scope first, similarity second

The dangerous version of retrieval is `search every vector → take nearest
records → check whether the caller may see them` — even with unauthorized
text stripped at the end, scores, timing, counts, and log lines can already
have revealed that a record exists. `recall()` (`store.py:213-290`) runs
the opposite order, confirmed line by line:

1. `_scope_where(scope)` builds the SQL `WHERE` clause from the *caller's
   authenticated* scope (`store.py:215`) — not from anything a prompt claims.
2. the scope-authorized candidate rows are fetched first, and the function
   returns early if that set is empty (`store.py:228`) — an unauthorized
   record is never even handed to the similarity search.
3. only then does embedding/ANN search run against that already-authorized
   set (`store.py:231-237`) — the code comment there is explicit: FAISS
   itself is global and score-blind, but "scope authorization still happens
   before a record is returned."
4. scoring, lexical boost, and quality prior are applied (`store.py:239-268`).
5. neighbour expansion runs last (`store.py:270-290`).

On the specific claim that "a broader caller may intentionally read a
narrower level only when code grants that relationship" — precision matters
here: there is no separate grant table or override flag anywhere in the
store. `_scope_where` (`store.py:202-211`) is the entire rule, and it is a
plain SQL pattern — `column IS NULL OR column = ?` at each of
`project_id`/`user_id`/`agent_id`/`run_id` — so a broader record (missing a
lower level) matches a narrower request by default. That default *is* the
mechanism; there is no additional place where "code grants that
relationship" beyond this one SQL predicate.

### Write less, but write deliberately

Not every turn becomes a fact. The runtime always keeps episode history for
replay, but a durable `fact` write needs a trigger — in this codebase that
trigger is concretely the explicit-memory regex already covered under §2's
worked example (`\b(remember|save (?:this|that)|keep (?:this|that) in
mind|correction:)\b`, `runtime.py:125-127`), not a stable-preference
detector, a project-decision detector, or a procedure-promotion detector —
none of those three exist as code in this session; the regex is the actual
gate.

### Correction means supersession — with one real gap worth knowing

The store's supersede mechanism is real: writing a record with
`supersedes_id` set requires the referenced record to exist, share the same
scope and kind, and currently be `status="current"` — then both the flip to
`superseded` and the new `current` row commit in the same write
(`store.py:83-90`, `100-101`). Normal `recall()` only returns `current`,
non-expired records (`store.py:216-218`); the full history — old value,
new value, and when the change happened — stays available to anyone who
passes `include_history=True`, which is exactly what audit and debugging
need without asking recall to do double duty.

```
mem_001  15 May  status=superseded
    ↑ superseded by
mem_014  16 May  status=current
```

Here is the gap: **nothing automatically detects that a new statement is a
correction to an old one.** `supersedes_id` is a plain caller-supplied
field — the store validates an *already-given* id, it never searches for a
prior matching fact to link against. And the conversational path that would
carry a correction — `remember_explicit` (`runtime.py:321-332`), the same
skill the birthday worked example above went through — never even exposes a
`supersedes_id` parameter. So if a user's *next run* said "actually, her
birthday is 16 May," that call path would silently write a **second,
independent `fact` record**, not a supersession of the first — both would
be `status="current"` simultaneously, and recall would have no principled
way to prefer one. Only the separate `/v1/agent/facts` route
(`FactBody.supersedes_id`, `routes.py:36-40, 83`) can actually produce the
`mem_001 → mem_014` picture above, and only if whatever calls it already
knows the old record's id. The mechanism the diagram describes is real; it
is just not yet wired into the path an ordinary conversational correction
would take.

### Retrieval returns evidence, not loose text

A memory hit handed to the answer worker is a record, not a stripped
string — id, kind, text, source URI, score, and scope — which is what lets
a final answer cite a specific record instead of a vague "context says."
The `answer_with_evidence` system prompt (`runtime.py:297-307`) does
instruct the model to "clearly label conceptual relationships as your
inference" (`runtime.py:304`) — a real, present instruction, worth
distinguishing precisely from the fuller **stated / derived / inferred**
three-way taxonomy described as the ideal: that specific triad does not
appear anywhere in this codebase's prompts or code. What exists today is
the single "label it as inference" instruction, not the three-way split.
Likewise, the five-paper benchmark and the credit-assignment retrieval
example are useful illustrations of what good retrieval-without-fabrication
looks like, but neither has any trace in this repo — no test, no fixture,
no prior run — so they're worth keeping as an illustration of the design
goal rather than a claim about something this codebase has been shown to do.

### Worked example: a fact that outlives the transcript it came from

**Prompt:** *"My mom's birthday is 15 May 2026. Remember that and give me a
calendar reminder for two weeks before and on the day."*

`_work_intent()` (`runtime.py:50-51`) matches on `"birthday"` plus one of
`"calendar reminder"`/`"reminder for"`/`"remind me"` and returns
`mode="birthday_reminder"` with a single initial task, `recall`
(`memory_recall`). Separately, the explicit-memory regex
(`runtime.py:125-127`, matching `remember`/`save this`/`keep this in mind`)
fires on this prompt too, so `DeterministicPlanner` adds a second task,
`remember` (`remember_explicit_fact`), into the *same* `run_started` patch
(`runtime.py:142-144`) — recall and the explicit write start as two
independent, concurrent nodes, exactly as the graph model in §1 predicts:
nothing here waits on an artificial ordering that isn't actually required.

`remember` writes a durable `MemoryRecord(MemoryKind.FACT, ...)` whose
`SourceRef` is built from the run's own `source_uri`/`source_author`
(`runtime.py:121`) — for an API-originated run that's the literal string
`"api://agent/runs"` (`routes.py:61`), not something the model invents. The
skill returns:

```
{"kind": "fact", "text": "Mom's birthday is 15 May 2026.", "sources": ["api://agent/runs"]}
```

Only once that write has succeeded does the planner add `reminder`
(`create_reminder`), connected to `remember` (`runtime.py:150-152`) — the
calendar artifacts are downstream of the fact being durable, not
independent of it. `create_reminder` (`runtime.py:349-365`) parses the date
from the prompt, computes `two_weeks_before = day - timedelta(days=14)` and
the day itself, and writes two real `.ics` files under
`<data_dir>/artifacts/<run_id>/` — 1 May and 15 May, matching the doc's
claim exactly. Once `reminder` reaches its next event, the planner calls
`answer_patch` (`runtime.py:153-154`) — worth noting precisely: that branch
checks only `event.node_id == "reminder"`, not that it *succeeded*, so a
failed reminder would still advance to the answer step; the graph moves
forward on the node reaching a terminal event, not specifically on it
reaching a good one.

#### The second run doesn't cite itself

**Prompt (new run):** *"When is mom's birthday?"*

This no longer matches any `birthday_reminder` keyword (no "reminder"/
"calendar" phrase), so `_work_intent()` falls through to the final default,
`mode="memory"`, frontier `[recall]` (`runtime.py:79`). Once `recall`
returns, the planner routes straight to `answer_patch` (`runtime.py:185`).

By this point memory holds at least two records that could plausibly answer
this: the original `fact` from run one, and the *episode* that run one's own
`answer` worker wrote back afterward (every completed run persists its own
answer as an episode, `runtime.py:313-317`, precisely so a later turn can
recall what was said). The reply came back as:

> You told me that your mom's birthday is 15 May 2026 [source: api://agent/runs].

citing the *original* fact's source, not its own prior answer. Two things
combine to produce that, and it's worth being honest that only one of them
is a hard guarantee:

- `recall()`'s ranking places `fact` records ahead of `episode` records
  (`runtime.py:242-243`) — a real, code-level preference, not a coincidence
  of embedding distance.
- The system prompt handed to the answer LLM instructs it to attribute
  `kind=fact` statements to the user and cite the supplied source URI
  verbatim (`runtime.py:291-296`) — which is a *prompted* rule the model is
  expected to follow, not a filter that deletes the episode from the
  evidence set before it ever reaches the model.

So the architecture makes the correct citation the easy, highest-ranked
answer rather than an accident of what happened to be nearby in vector
space — but the last mile still depends on the LLM honoring an instruction,
not a hard exclusion. That's a meaningfully different, and more honest,
claim than "the system cannot cite itself."

---

## 3. Rohan's semantic chunking V2

**Code:** [`s13code/core/memory/chunking.py`](../s13code/core/memory/chunking.py)

### Indexing is five steps, and chunking is only one of them

extract useful document → choose semantic boundaries → write one document
version → embed chunks with Nomic → make that version visible

Collapsing all five into "chunking" is why many RAG systems are impossible
to debug — a bad answer could be a wrapper-content problem, a boundary
problem, a versioning problem, an embedding-staleness problem, or a
visibility problem, and if there's only one named step, there's nowhere to
look. Each has a distinct owner in this codebase:

- **Extraction** — `prepare_markdown()` (`chunking.py:38-56`) decides what is
  content at all, *before* any boundary decision runs. Its docstring is
  explicit that this is deliberately narrow: "remove a known document
  wrapper without pretending it is content." For the Session 7 paper corpus
  — saved arXiv *abstract pages*, not full papers — it locates the
  `# Title:` heading and the `> Abstract:` marker, keeps everything up to
  `## Submission history` (trimmed earlier at a `| Comments:`/`| Subjects:`
  table row if one appears first), and discards the rest. Anything that
  isn't this specific known wrapper shape passes through unchanged
  (`"none"` mode) — this is pattern-matched extraction for a known corpus,
  not a general HTML/boilerplate stripper.
- **Chunking** decides which of the *kept* content belongs together — this
  is everything below, in "The algorithm."
- **Versioning** — `MemoryStore.ingest_document()` writes one document
  version and, on change, atomically supersedes the last one (already
  covered under §2, "Document ingestion — versioning and idempotency").
- **Embedding** happens strictly after chunking, covered below in "After
  boundaries, then embeddings."
- **Visibility** — a chunk is only recallable once its document version is
  the *current* one and its embedding is committed; `recall()` never sees a
  half-written version, by the same transaction boundary §2 already
  documents for `ingest_document`.

### The algorithm (from EAG V1 Session 8)

Give a local LLM a ≤512-word block. If a second topic starts inside it, ask
for **only that suffix** (not a classification, not a score — the literal
text), finalize the first topic, and roll the exact suffix into the next
block. This avoids pairwise sentence-similarity calls and wastes no overlap
tokens (`chunking.py:1-8`). It does not compare every adjacent sentence with
embeddings, and it does not ask an LLM to rewrite the document into
summaries — it asks one narrow question over a moderately large block:
*"does a clearly different second topic begin inside this block? If yes,
return the exact second part. If no, return nothing."*

### Step 1: take a block

Up to 512 words come off the front of the original Markdown, byte-for-byte
— nothing is re-encoded or normalized. The loop in `semantic_chunks()`
(`chunking.py:181-197`) walks the document with a plain word-boundary regex
(`re.finditer(r"\S+", ...)`) rather than a tokenizer, so "512 words" means
exactly that, not 512 model tokens. `_structural_end()`
(`chunking.py:128-151`, already covered below under "Boundary-respecting
word budget") then pulls the cut point back if it would open an unclosed
heading, code fence, or table row — the budget yields to structure, never
the other way around.

512 is a **budget, not a target chunk size**. The model may find a real
topic boundary at word 170 inside that block, in which case the chunk is
170 words and the remaining 342 roll into the next block untouched
(`chunking.py:230`, `pending_start = block_start + split_at`). It may find
no boundary at all, in which case the full ≤512-word block becomes one
chunk (`"one_topic"` outcome, `chunking.py:207`). Nothing here aims for a
"nice" chunk size — the boundary is wherever the topic actually changes, or
the whole block if it doesn't.

*(One honest implementation note: a helper named `_take_words`
(`chunking.py:110-116`) exists with a docstring describing exactly this
"take up to `limit` words while retaining the original Markdown bytes" job
— but nothing in the codebase actually calls it. The real word-budget logic
is inlined directly inside `semantic_chunks()`'s loop instead. Same
behavior, described twice, only one copy of which runs.)*

### Step 2: ask the local model for only the suffix

glc_v3 uses whichever model `S13_CHUNK_MODEL` names (default `phi4:latest`,
`chunking.py:67`) already running in Ollama, at `temperature: 0` with
`num_predict: 4096` (`chunking.py:87`). The prompt (`chunking.py:71-85`) is
deliberately not "split this text" — it is closer to *"if this block
clearly contains more than one distinct broad topic, reply ONLY with the
exact second part copied from the block, starting from the first sentence
or heading of the new topic. If it is only one topic, reply with NOTHING."*
It also explicitly tells the model not to split examples, experiments, or
supporting detail that still discuss the same subject — the boundary is
about topic change, not paragraph change.

```python
second = segmenter.second_topic(block)   # chunking.py:206
```

Suppose the model returns the final 167 words of a 512-word block. Nothing
is trusted yet — the return value is just a string until the next check
verifies it.

### No-hallucination fence

```python
# chunking.py:216, 219
complete_suffix = bool(second) and block.rstrip().endswith(second.rstrip())
split_at = block.rstrip().rfind(second.rstrip()) if complete_suffix else -1
```

The returned "second topic" is trusted only if it is a **verbatim suffix**
of the exact block it was given — not a paraphrase, not a label prepended
to real text, not punctuation-normalized, not a quote pulled from the
middle. If the model paraphrases, adds a label, drops punctuation, or
returns text from the middle of the block instead of its end, `complete_suffix`
is `False`, `split_at` is `-1`, and the boundary is rejected outright — the
whole block stays one chunk (`non_suffix_rejected_kept_as_block`,
`chunking.py:234-235`).

The one-line comment at `chunking.py:217-218` explains a detail easy to get
wrong: `rfind` is used deliberately instead of `find`. Once `second` is
already confirmed to be a suffix, the only question left is *where that
suffix starts* — and if the same phrase happens to also appear earlier in
the block (a repeated heading, a recurring example phrase), `find` would
lock onto that earlier, wrong occurrence and split the block in the wrong
place. `rfind` always resolves to the suffix's actual, final occurrence,
which is the only one consistent with "this is where the block actually
ends."

Every boundary decision — which mode ran, which model, why a chunk was or
wasn't split, or that the segmenter call raised an exception and fell back
safely — is recorded on the chunk itself as `segmentation`
(`chunking.py:28-31`, `198-213`), so a caller can tell a real local-LLM
decision apart from a short-block pass-through or a failure fallback.

### Step 3: finalize the first topic

Once `complete_suffix` holds and `split_at > 0`, everything before that
point is finalized as a chunk exactly as it stood in the source —
`first = block[:split_at].strip()` (`chunking.py:221`). No overlap window
gets added on either side, and no sentence gets rewritten or summarized:
the chunk *is* a span of the original text, addressed by the
`block_start`/`first_end` character offsets already carried forward into
`DocumentChunk.source_start_char`/`source_end_char` (`chunking.py:226-227`).
"Finalized" means exactly that — this chunk will not be revisited or
re-merged later in the loop.

### Step 4: roll the suffix forward

The remaining unread source does not start over from scratch — it starts
**at the returned suffix itself**: `pending_start = block_start + split_at`
(`chunking.py:230`). The next loop iteration takes a fresh ≤512-word block
beginning exactly there, so the rolled-over second topic becomes the first
words of the new block, followed by unread source text up to the budget.
Then the same question — *does a second topic begin inside this new
block?* — gets asked again. This is what makes the whole function a
`while`-shaped loop (`chunking.py:183-237`) rather than a single pass: it
repeats until `pending_start` reaches the end of the document.

Collapsed to pseudocode, the four steps covered so far (and Step 5, next)
are one loop:

```python
while unread_text:
    block = take_up_to_512_words_without_breaking_markdown(unread_text)
    suffix = phi4.return_exact_second_topic_or_nothing(block)

    if suffix_is_verbatim_end_of(block):
        save(block_before_suffix)
        unread_text = source_starting_at(suffix)
    else:
        save(block)
        unread_text = source_after(block)

embed(saved_chunks_with_nomic)
```

Read against the real code: `take_up_to_512_words_without_breaking_markdown`
is the word-budget loop plus `_structural_end()` (Step 1);
`phi4.return_exact_second_topic_or_nothing` is `segmenter.second_topic`
(Step 2); `suffix_is_verbatim_end_of` is the `complete_suffix` check
(the no-hallucination fence); the `if` branch is Step 3 plus Step 4 above;
the `else` branch is "no boundary found — keep the whole block"
(`chunking.py:231-237`); and `embed(...)` is Step 5, below.

### Step 5: embed only after the boundaries exist

`semantic_chunks()` never touches an embedder to decide a boundary — it
only inspects the embedder's *type* to pick a default segmenter
(`chunking.py:160`). Embedding happens strictly afterward, once every chunk
in the document is already finalized (see "After boundaries, then
embeddings," below). This ordering isn't incidental: vector similarity
answers *"which meanings are near one another?"*, while chunking asks
*"where did the author stop discussing one retrievable subject and start
another?"* Those two questions are related — a good chunk boundary usually
does correspond to a shift in embedding space — but they are not identical,
and collapsing them (letting embedding distance *decide* the boundary)
would make the boundary a side effect of whichever embedding model happens
to be configured, rather than a property of the document itself.

### Why the semantic floor exists

Blocks below 40 words skip the model call entirely —
`semantic_floor = 40 if min_words is None else min_words`
(`chunking.py:161`), checked at `chunking.py:201-203`. Below that floor,
`second` is set to `""` immediately and the outcome is recorded as
`below_semantic_floor`, without ever invoking the segmenter. The reasoning
is a real cost/benefit judgment, not an arbitrary cutoff: at that size, the
latency and compute cost of asking a model for a broad-topic judgment
exceeds the plausible retrieval benefit of splitting a already-short block
— and a short trailing conclusion or final note is frequently a perfectly
valid chunk on its own. Recording `below_semantic_floor` distinctly from
`one_topic` matters precisely so a caller can tell "this was too short to
be worth asking" apart from "Phi-4 was asked and saw one topic" — the same
principle behind every other named `segmentation.outcome` in this section.

### What the manifest proves

Every `DocumentChunk` carries `ordinal`/`previous_ordinal`/`next_ordinal`,
`heading` if one is present, exact prepared-source character *and* word
spans (`source_start_char/end_char/word`), the block's word count and
segmenter mode/model, and one of the named `segmentation.outcome` values —
`suffix_rollover`, `one_topic`, `below_semantic_floor`, or a named safe
fallback (`segmenter_failed_fallback_to_block`,
`non_suffix_rejected_kept_as_block`) — all already itemized above
(`chunking.py:21-35`, `198-213`). One precision worth adding: the source and
prepared document **hashes** (`source_sha256`/`prepared_sha256`) are not
duplicated onto every individual chunk — they're recorded once per document
*version*, in the `documents` table row that version's chunks all share
(`store.py:58`, `145-185`), not as a field on `DocumentChunk` itself. The
practical effect is the same either way: every chunk is traceable back to
exactly one hashed document version.

Because chunks are addressed as non-overlapping character spans of the same
prepared source, the design supports a genuinely strong test: reconstruct
the whole document from its chunks' `source_start_char`/`source_end_char`
spans and prove nothing vanished and nothing appeared twice. The existing
suite already proves the word-count version of this precisely —
`test_rohan_v2_rolls_the_exact_second_topic_without_overlap_or_loss`
(`tests/test_rohan_semantic_chunking.py`) asserts
`sum(len(chunk.text.split()) for chunk in chunks) == len(TEXT.split())`. A
full character-span reconstruction test doesn't exist under that name yet,
but the recorded spans make writing one straightforward — which is exactly
the point: **semantic quality still needs retrieval evaluation, but source
integrity does not need an LLM judge to verify.** It's checkable with
arithmetic on the spans already being recorded.

### Segmenters

- `OllamaTopicSegmenter` (`chunking.py:63-99`) — calls local Ollama
  (`S13_CHUNK_MODEL`, default `phi4:latest`) via a blocking
  `urllib.request.urlopen` (180s timeout) with a strict prompt: return the
  exact copied second-topic text or nothing; never split
  examples/evidence/results that still discuss the same subject. `release()`
  unloads the model afterwards (`keep_alive: 0`) so a larger answer model
  isn't starved of RAM on a student laptop.
- `HeadingTopicSegmenter` (`chunking.py:102-107`) — offline/test fallback:
  the second Markdown heading in a block *is* the topic shift.

`semantic_chunks()` picks live vs. fallback via `S13_LIVE_SEMANTIC_CHUNKING`
(default on only when the configured embedder is `OllamaNomicEmbedder`,
`chunking.py:168`).

### Boundary-respecting word budget

`_structural_end()` (`chunking.py:128-151`) prevents the 512-word cutter from
opening an unclosed Markdown heading, code fence, or table row — it walks
back to the last safe structural boundary before handing the block to the
segmenter.

### Provenance on every chunk

Each `DocumentChunk` carries `ordinal`/`previous_ordinal`/`next_ordinal` (for
neighbour expansion in memory recall), plus exact source character *and*
word offsets (`source_start_char/end_char/word`, `chunking.py:21-35`) — so a
chunk can always be traced back to precisely where it came from in the
original document, and reassembled document order is unambiguous.

### After boundaries, then embeddings

Chunking never touches the embedder — `semantic_chunks(markdown, embedder,
...)` takes it only to decide `use_live_segmenter`
(`chunking.py:160`). Embedding happens downstream in
`MemoryStore.ingest_document → _write → _embed_document`
(`store.py:171-172`, `302-304`), using `OllamaNomicEmbedder` with Nomic's
`search_document:`/`search_query:` prefixing (`embeddings.py:29-33`).

### Worked example: a document is memory only once it's retrievable

**Prompt:** *"Index the file papers/attention.txt and tell me what the three
key contributions of the Transformer architecture are according to this
paper."*

The saved file (`sandbox/papers/attention.txt`) really is an arXiv abstract
*page*, not a clean paper — the actual local copy is a saved HTML-to-text
rendering of `arxiv.org/abs/1706.03762`, full of nav links, "Bibliographic
Tools," "Related Papers," and footer boilerplate around the one paragraph
that matters. Running `prepare_markdown()` against the real file confirms
the exact numbers this worked example depends on:

```
source words:   898
prepared words: 213   (kept: the "# Title:" heading through the abstract)
excluded words: 685   (nav, footer, citation widgets, submission history)
```

`_work_intent()` routes `"index (?:the )?file <path>"` to `mode="index_file"`
(`runtime.py:42-44`). The planner then builds exactly the graph the prompt
describes: `index_file` → (on success) `recall`, scoped to this run's
`MemoryScope` (`runtime.py:146-149`) → (on recall) `distill`, running under
the `paper_distiller` agent label (`runtime.py:181-184`) → `answer`
(`runtime.py:186-187`). Confirmed live against the running server — the
`trace.agents` block for that run reads `distill: {"agent":
"paper_distiller", ..., "provider": "gemini_1"}`, matching the doc's
`paper_distiller (Gemini 1)` attribution exactly (the terminal `answer`
node landed on a different real provider in this run, `nvidia`, not
`gemini_2` — a reminder that, as in §8, provider assignment is the
gateway's call each time, not a fixed mapping baked into the graph shape).

The answer identified the same three contributions this worked example
claims: an attention-only architecture that removes recurrence and
convolution entirely, its parallelizability and training-time advantage over
recurrent models, and the resulting state-of-the-art translation scores —
paraphrased differently by wording, same substance, drawn from the same
213-word extracted region.

**Re-running the identical prompt returned `idempotent: true`** and did not
create a second document version or duplicate any chunk — confirmed live,
including on a third consecutive run.

#### Where the live run diverged from the claimed chunk count — and why that's the interesting part

The specific chunk breakdown this worked example was built around — four
chunks of 46, 102, 40, and 25 words (summing to exactly the 213-word
extracted region) — is what `OllamaTopicSegmenter` produces when a healthy
`phi4:latest` call successfully finds topic boundaries inside that region.
Reproducing this run against the live server just now, `phi4:latest` (which
*is* pulled locally) returned `HTTPError: HTTP Error 500` on every one of
three attempts, and the extracted region came back as a **single 213-word
chunk** instead, each time recorded with
`segmentation.outcome: "segmenter_failed_fallback_to_block"`.

That is not a bug this session needs to chase — it is the "No-hallucination
fence" guarantee above, observed live rather than read from code: when the
segmenter call itself fails, the design keeps the whole block as one chunk
rather than fabricating a split or losing the content. Both outcomes —
Rohan's four real topic-bounded chunks on a healthy run, and this session's
one safely-kept block on a failing one — are the same code path behaving
correctly under different local-model conditions. The number that matters
for the architecture's claim isn't 4 versus 1; it's that **213 words of
real content survived either way**, exactly once, extraction having already
decided that was the useful document before chunking ever had an opinion.

---

## 4. A2A boundary

**Code:** [`s13code/core/a2a_adapter/server.py`](../s13code/core/a2a_adapter/server.py),
[`s13code/core/a2a_adapter/official.py`](../s13code/core/a2a_adapter/official.py),
[`s13code/core/a2a_adapter/trust.py`](../s13code/core/a2a_adapter/trust.py)

### Why A2A exists, and why it isn't just another tool call

MCP (Session 9) answers *which tools can this agent call?* A2A answers a
different question: *how does this agent hand a stateful task to another
autonomous agent?* A tool call is normally one request and one response,
entirely inside the caller's own control plane — the caller stays in
charge the whole time. A remote agent is not that: it may plan internally,
ask for clarification, stream progress, produce several artifacts over
time, wait on a human, and finish only after the caller's own process has
restarted. Modeling that as one big synchronous tool function throws away
exactly the state that makes it a collaboration between two agents rather
than a slow function call — which is the entire reason §4's `WAITING` node
state and `A2AGraphBridge` (below) exist as separate machinery from an
ordinary tool-calling skill.

The Agent2Agent protocol began at Google and moved under Linux Foundation
governance in June 2025. By April 2026 the foundation reported adoption
past 150 supporting organizations with integrations across the major cloud
platforms. The released spec is now **A2A 1.0** — not the older 0.2/0.3
draft still shown in many tutorials — organized into a data model, a set of
abstract operations, and three protocol bindings: JSON-RPC 2.0 over HTTPS,
gRPC, and HTTP/JSON REST. *(Verified via web search rather than asserted
from training data, since these dates fall after this assistant's knowledge
cutoff — see sources at the end of this document.)*

This repo exercises two of those three bindings, not all three: `A2ADemoServer`
is the JSON-RPC-over-HTTP path, and `OfficialA2AServer`/`OfficialA2AServicer`
add the gRPC path — both covered next, under "Two transports, one core." No
HTTP/JSON-REST binding is implemented anywhere in `s13code/core/a2a_adapter/`;
`validate_agent_card`'s own default binding filter is literally
`bindings: Iterable[str] = ("JSONRPC",)` (`schema.py:32`). The spec supports
a third transport this codebase simply doesn't need for its own demo.

### The durable A2A nouns, mapped to this repo's code

| Noun | Plain meaning | Where it actually appears here |
|---|---|---|
| Agent Card | a discoverable JSON advertisement of identity, interfaces, skills, media types, and auth requirements | `AgentCard` (from `a2a.types`), validated by `validate_agent_card()` (`schema.py:15-27`), served at `.well-known/agent-card.json` (`server.py:115,118`) |
| Message | one user or agent turn, made of typed parts (text, data) | inbound `message` dicts carrying `contextId`/`message_id` and text parts (`server.py:200`, `official.py:62`) |
| Task | the durable unit of remote work, with an id and a lifecycle | the `Task` dataclass — `id`, `context_id`, `status`, `artifacts` (`server.py:40-53`), persisted in `DurableTaskStore` |
| Artifact | a result the task produced: text, structured data, or a file-like part | `task.artifacts`, each an `artifactId` plus a list of typed `parts` (`server.py:240-243`, `official.py:27-28`) |
| Context ID | the remote conversation/collaboration a task belongs to | `context_id` on `Task`, `contextId` on inbound messages and gRPC responses (`server.py:40,200`, `official.py:26,62`) |

None of these five are this codebase's own invention — they're the actual
vocabulary the official `a2a.types` protobuf schema and this repo's own
JSON-RPC payloads use, which is what makes the rest of §4 (trust, push
delivery, the `WAITING`-node bridge) legible as an implementation of a real
external protocol rather than a bespoke one glc_v3 made up.

### The Agent Card is a menu, not a permission slip

Before any task exists, an A2A client fetches one document:
`GET /.well-known/agent-card.json`. A compact 1.0 card carries `name`,
`description`, `version`, one or more `supportedInterfaces` (each with a
`url`, `protocolBinding`, `protocolVersion`), `capabilities`
(`streaming`/`pushNotifications`), `defaultInputModes`/`defaultOutputModes`,
`skills`, and `securitySchemes`/`securityRequirements`. Every one of those
field names is real, not illustrative — confirmed directly against the
installed `a2a.types.AgentCard` protobuf descriptor in this environment,
including the nested shapes (`AgentCapabilities.streaming`/
`push_notifications`, `SecurityScheme.http_auth_security_scheme`, and a
`signatures` field carrying `protected`/`signature`/`header` for the JWS
case discussed below).

The card makes exactly three claims: **where** the agent speaks (the
interfaces), **what it says** it can do (skills, capabilities, input/output
modes), and **how** a caller authenticates (security schemes). It grants
nothing on the caller's own machine — fetching and even trusting a card
changes nothing about what happens locally until something *else* (a scope
check, a role check) decides to act on it. That's the line already drawn
elsewhere in this document: **an Agent Card is a menu. Authentication
proves who is ordering. Authorization decides what ingredients may leave
the kitchen.**

#### Validation and negotiation are two separate steps

`validate_agent_card()` (`schema.py:15-28`) parses the card through the
*official* generated `AgentCard` protobuf type with
`ignore_unknown_fields=False` — a card with an unrecognized field, a
missing `name`/`description`/`version`, no `supportedInterfaces`, or an
interface missing `url`/`protocolBinding`/`protocolVersion` is rejected
outright, before anything about *this* server's preferences enters the
picture.

`negotiate_interface()` (`schema.py:31-47`) runs only after validation
passes, and is worth reading precisely rather than assuming from the
common one-line summary ("the first supported interface is the server's
preference; the client still has to support it"). What the code actually
does: it filters the card's `supportedInterfaces` down to ones whose
binding *and* version the caller both support, then picks among those
survivors by the **caller's own stated version preference order**
(`rank[str(item["protocolVersion"])]`, `schema.py:46-47`) — not by the
order the server listed them in. The server's listed order only breaks
ties *among interfaces of equal ranked version* (Python's `min` is stable,
so the first such entry in the card's own array wins that tie). So it's
more accurate to say: the caller's version preference decides first, and
the server's listed order is the tiebreaker underneath it — not the other
way around.

#### A verified signature proves provenance, not competence or entitlement

A2A 1.0 lets an Agent Card carry a JWS signature over its own canonical
bytes (the `signatures` field above). `trust.py` implements this precisely
as detached RS256 signing over a canonical JSON form (`sign_card`,
`canonical_card`, `trust.py:33-56`) — already covered under "Trust is a
separate decision from discovery," below. Restated in this card's own
terms: a verified signature proves the signed bytes came from the holder of
that signing key and weren't altered since. **It proves nothing about
whether the advertised skill is competent, safe, or entitled to touch local
memory** — those questions need issuer policy, key rotation, revocation,
allowlisting, and task-level authorization, none of which the signature
itself can provide. This is exactly why `AgentCardTrustPolicy` and
`validate_agent_card`/`negotiate_interface` are kept as separate
mechanisms in this codebase rather than one combined "is this card okay"
check: the protocol's canonical model carries the signature and security
fields, and glc_v3 validates that official schema — but the actual trust
*decision* stays a caller-owned policy at the gateway boundary, covered
next.

### Two transports, one core

`A2ADemoServer` (`server.py`) is the local reference implementation: JSON-RPC
+ SSE over HTTP, methods `message/send`, `message/stream`, `tasks/get`,
`tasks/cancel`, plus `.well-known/agent-card.json` discovery
(`server.py:114-154`, wired at HTTP by
[`s13code/a2a_routes.py`](../s13code/a2a_routes.py)). `OfficialA2AServer` /
`OfficialA2AServicer` (`official.py:48-156`) wrap the *same* `A2ADemoServer`
core behind the official A2A 1.0 gRPC protobuf service
(`a2a.types.a2a_pb2_grpc`) — one task store, two protocol bindings, exposed
together in the Agent Card's `supportedInterfaces` (`main.py:46-50`).

### Three interaction modes, one task lifecycle

"Synchronous," "streaming," and "asynchronous push" are not three kinds of
agent — they're three ways a client can learn that the *same* durable
`Task` changed state. All three are implemented against the one
`A2ADemoServer` core (`server.py`), which is exactly why they're described
as one lifecycle with three observation modes rather than three separate
protocols.

**Synchronous** — `send()` (`server.py:164-170`), wired to the JSON-RPC
method `message/send` (`server.py:142-144`): the client gets the task's
current state back in the same request. Right for work that fits inside
one round trip.

**Streaming with SSE** — `stream_updates()` (`server.py:180-215`), wired to
`message/stream`. This is one-way, server-to-client streaming over
ordinary HTTP; a new message from the client is still a brand-new HTTP
request, not a frame sent back down the same stream. Right for work that
takes seconds to minutes where the caller benefits from watching progress
land.

**Asynchronous push** — the client registers a push/webhook configuration
and releases the connection entirely; `_notify()` (`server.py:247-280`)
is what calls back later when the task's state changes. Confirmed against
the code, clause by clause, since the description is specific enough to be
worth checking rather than trusting on summary alone:

- **receiver bearer credentials** — `A2ADemoServer` requires a bearer token
  or API key on its own inbound endpoints when either is configured
  (`server.py:131-135`), *and* it sends one itself when calling someone
  else's webhook, if a `callback_token` was registered
  (`headers["Authorization"] = f"Bearer {task.callback_token}"`,
  `server.py:263-264`) — bearer auth applies in both directions of a push
  relationship, not just one.
- **HMAC-SHA256 signatures** — `A2A-Signature: sha256=...` computed over
  the exact outgoing payload bytes when `push_signing_secret` is
  configured (`server.py:265-268`).
- **stable idempotency keys** — `event_id` is a SHA-256 hash of
  `(task.id, task.state, task.updated_at)` (`server.py:256`), sent as the
  `Idempotency-Key` header (`server.py:261`) — the same state change always
  produces the same key, so a retried delivery is recognizably the same
  event, not a new one.
- **durable duplicate-suppression ledger** — `self.store.delivery(event_id)`
  is checked *before* attempting delivery (`server.py:257-259`); a delivery
  already recorded as sent is skipped outright.
- **exponential retry** — up to `push_attempts` (default 4) tries per event,
  with backoff, every attempt recorded via `store.record_delivery(...)`
  whether it succeeds or fails (`server.py:270-280`).

Every clause in "glc_v3 uses receiver bearer credentials, HMAC-SHA256
signatures, stable idempotency keys, exponential retry, and a durable
duplicate-suppression ledger" maps onto real, checked code — none of it is
summary gloss. The reason all this machinery exists at all: webhook
delivery is at-least-once in any real distributed system, so "the receiver
got this webhook" can legitimately happen more than once, and the receiver
is the one that has to authenticate the sender, verify the signature,
suppress the duplicate, and respond quickly — this section documents the
sending side of exactly that contract.

### gRPC is a binding, not a fourth lifecycle

A2A 1.0 defines the same abstract operations over gRPC — it does not add a
fourth way for a task to behave. Confirmed directly against the installed
SDK in this environment: the canonical service is
`lf.a2a.v1.A2AService` (verified via the compiled protobuf descriptor's
`.package` attribute), and its full method set is `SendMessage`,
`SendStreamingMessage`, `GetTask`, `CancelTask`, `SubscribeToTask`,
`CreateTaskPushNotificationConfig`, `GetTaskPushNotificationConfig`,
`ListTaskPushNotificationConfigs`, `DeleteTaskPushNotificationConfig`,
`ListTasks`, and `GetExtendedAgentCard` — send, streaming send, task get,
cancel, subscribe, the four push-configuration operations, task listing,
and extended card retrieval. `OfficialA2AServicer` (`official.py:48-97`)
implements every one of these **except** `ListTasks` and
`GetExtendedAgentCard` — worth knowing precisely rather than assuming full
coverage: this repo's gRPC binding covers the operations its own graph
bridge and interoperability tests actually exercise, not literally every
RPC the service definition offers. `SubscribeToTask`
(`official.py:78-84`) is the clearest illustration of "binding, not
lifecycle": it achieves the same *subscribe* operation SSE provides over
HTTP, but as a native gRPC server-streaming call yielding
`p.StreamResponse` messages directly — different wire mechanics, identical
meaning. gRPC's actual contribution is generated protobuf types, HTTP/2
multiplexing, and native streaming; a `Task` and an `Artifact` mean exactly
what §4's nouns table above says regardless of which binding carried them.

glc_v3 uses the official generated service, not a hand-rolled approximation
— `from a2a.types import a2a_pb2_grpc` (`official.py:15`), subclassing
`pb_grpc.A2AServiceServicer` directly (`official.py:48`). One precise
correction to the version claim: `pyproject.toml` pins
`a2a-sdk[grpc]>=1.0,<2` (a range, not an exact pin), and the version
actually resolved in this environment is **1.1.1** — confirmed from the
installed package's own dist-info — not `1.1.0`. The substance of the
claim holds regardless of the exact patch version: this codebase depends
on and imports the real, official SDK types and gRPC stubs; it did not
invent Python dictionaries that merely resemble A2A.

### Durability across a process restart

Tasks persist in SQLite (`DurableTaskStore`, `server.py:57-91`). On startup,
`A2ADemoServer.start()` finds every task not in a terminal state
(`COMPLETED/FAILED/CANCELED`) and resumes it as a fresh background job
(`server.py:121-128`) — "recover non-terminal durable tasks after a process
restart," mirroring the live graph's own `resume()` story at the A2A layer.

### Not inheriting local authority

The task handler wired in `main.py:69-77` (`handle_a2a_task`) only ever
receives **text** and runs it through the *same* `S13Runtime.run()` path a
normal HTTP prompt would — under a fixed, non-privileged
`MemoryScope("a2a", "inbound", "remote-agent", "s13code")`. A remote caller
gets an answer; it never gets a session, a tool handle, or elevated scope of
its own. This is the literal meaning of "join the graph without inheriting
local authority."

### Joining a *local* live graph as a waiting node

`A2AGraphBridge.dispatch_waiting()` (`official.py:117-129`) is the seam that
lets a graph node represent outbound work on someone else's agent:

1. the planner marks a node `WAITING` (`GraphPatch(wait=(node_id,))`,
   store-enforced: only a `PENDING` node may be waited,
   `store.py:161-163`)
2. the bridge starts the remote task, subscribes until it reaches a terminal
   state, and journals a trusted `a2a_task_completed` **external** event via
   `store.record_external_event()` (`official.py:120-125`) — a durability
   seam distinct from ordinary worker completion, deliberately used before a
   transport-driven mutation touches the graph
3. if the node is still `WAITING`, the bridge applies
   `GraphPatch(resume=(node_id,))` — only a `WAITING` node may be resumed
   (`store.py:164-166`) — and the live-graph executor's next tick picks it up
   like any other ready node

### Trust is a separate decision from discovery

`trust.py` implements detached RS256 JWS signing over a canonical JSON form
of the Agent Card (`sign_card`, `canonical_card`, `trust.py:33-56`).
`AgentCardTrustPolicy.verify()` is caller-owned and explicit: "discovery
alone is never authorization" (`trust.py:65`) — an unsigned card is rejected
by default (`require_signature=True`), and a caller supplies its own
`key_resolver` rather than trusting whatever `kid` the card claims.

### Push delivery is idempotent and signed

`_notify()` (`server.py:247-280`) computes a stable `event_id` per
`(task_id, state, updated_at)`, checks `DurableTaskStore.delivery()` before
sending (so a retried delivery is a no-op), signs the payload with HMAC-SHA256
when `push_signing_secret` is configured, and retries with exponential
backoff up to `push_attempts` — every attempt, success or failure, is
journalled.

---

## 5. How a request actually flows — `S13Runtime.run()`

**Code:** [`s13code/runtime.py`](../s13code/runtime.py)

`S13Runtime` (`runtime.py:82-97`) owns exactly two durable stores rooted at
`S13_DATA_DIR` (default `~/.s13code`): `MemoryStore` and `GraphStore`. One
call to `run()` — from `POST /v1/agent/runs`
([`s13code/routes.py`](../s13code/routes.py)), from an A2A inbound task, or
from a channel message — does all of the following:

1. **New run:** writes the prompt itself into memory as an `episode`
   (provenance: the caller's `source_uri`/`source_author`), then
   `graph.start(run_id, context={...})` — the context row is what makes
   `resume=True` possible without the caller re-supplying the prompt/scope
   (`runtime.py:99-119`).
   **Resumed run:** reads `prompt`, `scope`, `source_uri`, `source_author`
   straight back out of `graph.context(run_id)` (`runtime.py:103-107`) —
   this is the literal "continue across a second conversation" mechanism:
   the second call doesn't need to resend anything.
2. `_work_intent(prompt)` picks the deterministic first frontier
   (`runtime.py:124`).
3. `LiveGraphExecutor(...).run(run_id, resume=resume)` executes the graph
   with the skill registry built in this closure — `memory_recall`,
   `remember_explicit_fact`, `web_search`, `fetch_url`, `index_file`,
   `list_directory`, `read_file`, `create_reminder`, `answer_with_evidence`,
   `researcher`, `retriever`, and the shared role worker for
   `distiller`/`summariser`/`formatter`/`coder_validator`
   (`runtime.py:404-414`).
4. The terminal `answer_with_evidence` worker (`runtime.py:247-319`)
   assembles evidence strictly from *this run's* graph snapshot (recall hits,
   fetched pages, search hits, role outputs, index reports, even visible
   failures), attributes user-sourced facts distinctly from external
   evidence in the system prompt, calls the gateway LLM, and writes its own
   answer back into memory as another `episode` — so the next turn's recall
   can see what was said.
5. The HTTP response returns `run_id`, `status`, `answer`, the full graph
   snapshot, planner trace, and the complete event journal — every example
   in this session's replays is exactly this response shape.

---

## 6. The four "continue" guarantees, traced to code

| Guarantee | Mechanism |
|---|---|
| **After one worker returns** | `LiveGraphExecutor.run()`'s `FIRST_COMPLETED` loop replans from a single outcome while sibling tasks keep running (`core.py:136-158`). |
| **After the process restarts** | `GraphStore.resume()` demotes stuck `RUNNING` nodes to `PENDING`; `_replay_pending_planner_events()` replays any terminal event with no committed patch before new work starts (`store.py:74-81`, `core.py:204-208`). `A2ADemoServer.start()` does the same for in-flight A2A tasks (`server.py:121-128`). |
| **Across a second conversation** | `graph.context(run_id)` persists prompt/scope/source identity so `resume=True` needs only a `run_id` (`runtime.py:103-119`); `MemoryStore` persists facts and prior episodes so later recall sees earlier turns. |
| **When part of the work belongs to a remote agent** | A graph node goes `WAITING`; `A2AGraphBridge.dispatch_waiting()` runs the remote task to completion, journals a trusted external event, and issues `GraphPatch(resume=...)` so the local executor picks the node back up — the remote agent only ever receives task text under a fixed, non-privileged scope, never local tool authority (`official.py:117-129`, `main.py:69-77`). |

---

## 7. What's *not* here (by design, per the session framing)

glc_v3 as run in this session keeps the Session 11 gateway/channel plumbing
but **not** the Session 12 security walls — there's no cross-component trust
boundary enforcement in this build; that returns in the post-evaluation v4
merge. The A2A trust policy (`trust.py`) and per-record scope authorization
(`store.py:_scope_where`) are the two access-control mechanisms actually
active in this session's code.

---

## 8. Five Gemini keys as workers

**Code:** [`s13code/gateway.py`](../s13code/gateway.py) (S13Code side); the
key pool itself lives in the sibling `glc_v3` repo's `glc/providers.py` and
`glc/routing.py` — S13Code never contains provider credentials.

Session 9 theoretically allowed more than one Gemini API key; student
Pradeep E. turned that into a working key pool. glc_v3 keeps that path and
makes it visible to the agent runtime.

### Where the pool actually lives

`glc/providers.py` builds the pool from `.env` at startup — `GEMINI_API_KEY_1`
through `GEMINI_API_KEY_{MAX_GEMINI_KEYS}` (`MAX_GEMINI_KEYS = 16`,
`glc/routing.py`), each discovered key registered as `gemini_1`, `gemini_2`,
... and wrapped in its own `GeminiProvider`. `glc/main.py` loads `.env` via
`python-dotenv` (`load_dotenv`). `glc/routing.py`'s `LIMITS` dict tracks
per-provider `rpm`/`rpd`/`tpm`/`cooldown`/`max_ctx` — separate, independently
metered budgets per key, not one shared quota. The `Router`/`RouterPool`
classes there (`candidates()`, `pick()`, `can_use`, `record`,
`mark_unavailable`) do the actual rotation and failover, and every recorded
attempt is keyed by provider *name* (`"provider": name`) — never by the
credential value. No `api_key` value appears in any log or print statement in
either `providers.py` or `routing.py`.

S13Code's own footprint is deliberately thin:
[`s13code/gateway.py:26-29`](../s13code/gateway.py) — `"gemini"` is a logical
provider name that GLC expands into the `gemini_1..N` pool; the comment
states plainly "S13Code never sees keys," and `GatewayClient.complete()`
returns only `body.get("provider")` (a name) back into the run — never a key.
`.env.example` in this repo states the same boundary: "S13Code contains no
provider keys. Provider credentials belong to glc_v3."

### The proof run

With all five configured keys active, the three-city prompt produced this
graph:

```
London researcher (Gemini 1) ─┐
Berlin researcher (Gemini 2) ─┼→ distiller (Gemini 4) → answer (Gemini 5)
Paris researcher  (Gemini 3) ─┘
```

All three `task_started` events appeared before the first `task_succeeded`.
The result estimated London at roughly 9.2–9.8 million, Berlin at
3.69–3.78 million, and Paris at about 2.06 million, identifying Berlin and
Paris as the closest pair by about 1.64 million.

### Parallelism is bounded, not unlimited fan-out

The gateway does not confuse parallelism with unlimited fan-out. `max_workers`
bounds the local frontier — the same parameter already covered in
[§1's execution loop](#1-live-task-graph) (`core.py:91-95,121`, default 4 via
`S13_MAX_WORKERS`, `runtime.py:414`). Provider budgets, rate state, and cost
accounting remain gateway (`glc_v3`) concerns. A planner may ask for twenty
independent researchers; the executor admits only as many as the configured
system — worker slots *and* provider budgets together — can support. Lower
`max_workers` and a third researcher waits for a slot instead of launching.

### Provider selection is infrastructure, not a prompt choice

Do not put keys in a list inside an agent prompt and ask the model to choose.
Provider selection is infrastructure. The agent receives the provider name in
its trace after routing, never the credential — the same fence described in
[§1](#1-live-task-graph) for graph mutation applies here to provider
selection: the model consumes a routing decision, it never makes one.

---

## 9. How this relates to Claude Code and Hermes

By mid-2026 the strongest coding agents converged on a shared pattern: keep a
small, inspectable memory index in startup context and load detail only when
it becomes relevant. Claude Code separates human-authored `CLAUDE.md`
instructions from agent-authored auto memory — a concise `MEMORY.md` entry
point plus optional topic files read on demand, with project/user/
organization instructions carrying explicit filesystem scopes. Its own
documentation is careful that these files are *context*, not *enforcement* —
permissions and hooks carry the actual guarantees, the memory files just
inform. Hermes keeps bounded `MEMORY.md`/`USER.md` stores, nudges the agent
to curate useful learnings, searches past sessions, and promotes successful
procedures into skills — a closed learning loop where experience can become
a reusable procedure instead of staying dead transcript.

glc_v3 takes the same shared insight and adds the guarantees a
multi-tenant gateway needs that a single inspectable file doesn't have to
provide:

| Pattern | Claude Code / Hermes insight | glc_v3 addition | Verified in this codebase? |
|---|---|---|---|
| Small startup context | keep the always-loaded memory curated | retrieve typed evidence for the current task; never inject the whole database | yes — `recall()` returns scoped, ranked hits, not a dump (§2) |
| Human rules vs. learned notes | separate instructions from agent learning | `policy` is a separate kind with operator/system-only writes | yes — `_assert_write_allowed` (`store.py:66-73`) |
| Scoped project knowledge | memory belongs to a repo/profile | tenant/project/user/agent/run ownership checked in code, not convention | yes — `_scope_where` (`store.py:202-211`) |
| On-demand detail | read topic files or session history when useful | hybrid lexical/ANN recall plus neighbouring document spans | yes — FTS5 boost + `expand_neighbors` (`store.py:239-290`) |
| Learning loop | promote experience into skills | episode → reviewed playbook promotion, with provenance | **design intent only** — `MemoryKind.PLAYBOOK` exists but no code path in this session ever writes one (§2) |
| Inspectability | plain files and a memory UI | source refs, versions, supersession, event and retrieval traces | mostly — source refs/versions/traces are real; supersession itself is real but not yet triggered automatically by an ordinary conversational correction (§2) |

Two of six rows carry an honest asterisk rather than a clean "yes," and
that's worth sitting with rather than smoothing over: this table describes
where the architecture is *heading*, not only where it already is. The
`playbook` promotion loop and fully automatic supersession are real gaps in
the current code, not just documentation debt — anyone building on this
session should know that before assuming either exists.

The point isn't that SQLite and FAISS are "more advanced" than Markdown.
Plain files are excellent when one user should inspect and edit a compact
set of project instructions — that's precisely Claude Code's and Hermes'
use case. A gateway serving many users, documents, agents, and remote
collaborators needs typed ownership, concurrent retrieval, versioning, and
auditable writes that a human isn't going to hand-edit correctly at scale.
**The architecture changes because the trust boundary changes**, not
because one representation is inherently better than the other.

### Two stores, not one winner

- **SQLite is the source of truth**: records, scopes, sources, states,
  versions, and transactions all live there, and only there.
- **FAISS is a rebuildable index**: vector ids and Nomic embeddings that
  make candidate search fast — nothing more.

This isn't asserted; it's mechanically true given how the two interact.
`PersistentFaissIndex.rebuild()` (`vector_index.py:37-45`) discards whatever
index exists and reconstructs a fresh `IndexFlatIP` from a plain list of
`(record_id, vector)` pairs. `_ensure_vector_index()`
(`store.py:116-128`) is what supplies those pairs — it queries SQLite
directly for every `current`, embedded, non-`audit`/`policy` record, and
calls `rebuild()` whenever the persisted FAISS ids disagree with that query,
which includes the case where `memory.faiss` is simply missing (a fresh
`PersistentFaissIndex._load()` finds no file, leaves `self.ids = []`, and
the very next mismatch check rebuilds the whole index from SQLite). Delete
`memory.faiss` and the next access reconstructs it correctly. There is no
equivalent path the other direction — nothing in this codebase can
reconstruct a lost SQLite row from FAISS, because FAISS never held anything
but an id and a vector. If FAISS disappears, rebuild it from current
authorized records. If SQLite disappears, the system has lost its memory.
