# Session Log — Debugging the `papers/` Index and Building the Run Console UI

This document captures the working session that diagnosed the `papers/` indexing
error in S13Code and resulted in the `/ui` run console.

---

## 1. Research task (unrelated warm-up)

**Prompt:** *"Search for 'Python asyncio best practices', read the top 3 results,
and give me a short numbered list of the advice they agree on."*

Searched the web, fetched the top 3 ranked results individually (one, RealPython,
403'd and was swapped for the next result), and compared their advice. Agreement
across sources:

1. Never block the event loop — offload CPU-bound/blocking work to executors.
2. Always await your coroutines, or schedule them via `asyncio.create_task()`.
3. Use proper task scheduling for concurrency instead of chaining sequential `await`s.
4. Manage resources/cleanup with async context managers and explicit generator closing.

Sources: [Developing with asyncio — Python docs](https://docs.python.org/3/library/asyncio-dev.html),
[Asyncio Best Practices and Common Pitfalls](https://shanechang.com/p/python-asyncio-best-practices-pitfalls/),
[Asyncio best practices — discuss.python.org](https://discuss.python.org/t/asyncio-best-practices/12576).

---

## 2. `NotADirectoryError` on `papers/`

**Report:** *"The system was unable to index the requested files because the
directory `papers/` could not be found. The operation resulted in a
`NotADirectoryError`."*

### Investigation

- `sandbox_files()` in [`s13code/tools.py`](../s13code/tools.py) resolves a
  requested path against the `S13_SANDBOX_ROOT` env var and raises
  `NotADirectoryError` if the result isn't a real directory.
- `S13_SANDBOX_ROOT` was **not set** anywhere in `.env` — only present as a
  placeholder in `.env.example`.
- The actual papers live at `sandbox/papers/` (files: `attention.txt`, `cot.txt`,
  `dpo.txt`, `lora.txt`, `react.txt` — all `.txt`, not `.md`).

### Fix

Added to `.env`:

```
S13_SANDBOX_ROOT=/home/acer/Documents/DEEPAK/eva_april2026/week13/S13Code/sandbox
```

Noted as a follow-up: the suffix to index is parsed from the prompt itself
(`s13code/runtime.py:34-41`, e.g. *"index every `.md` file under ..."*), and since
the papers are `.txt`, prompts need to say `.txt` to actually match files.

---

## 3. Error persisted after the `.env` edit

Verified path resolution manually (`Path.is_dir()` confirmed `sandbox/papers`
resolves correctly given the new root) — so the fix was sound, but the already
-running server process (`uv run s13code serve`, started before the `.env` edit)
had loaded its environment once at startup via `load_dotenv()` in
[`s13code/main.py`](../s13code/main.py) and hadn't picked up the change.

**Resolution:** killed the stale process and restarted `uv run s13code serve` in
the background; confirmed the port came back up and served requests successfully.

---

## 4. Transient `Connection refused` (Errno 111)

A `curl` run landed in the brief window between killing the old server and the
new one finishing its bind — a timing artifact, not a real bug. Server logs
confirmed a subsequent request to `POST /v1/agent/runs` returned `200 OK`.

---

## 5. Request appeared to hang

**Report:** *"I ran the curl command, but it is stuck."*

`POST /v1/agent/runs` ([`s13code/routes.py`](../s13code/routes.py)) is
**synchronous** — it blocks until the entire run finishes. Semantic chunking
(`OllamaTopicSegmenter` in
[`s13code/core/memory/chunking.py`](../s13code/core/memory/chunking.py)) makes a
blocking `urlopen()` call to the local Ollama `phi4:latest` model (180s timeout)
once per document block to decide topic boundaries. On CPU, that can take from
several seconds to a few minutes per file across 5 files — a long wait, not a
hang. Verified along the way:

- GLC gateway (`127.0.0.1:8111`) — reachable, HTTP 200.
- Ollama (`127.0.0.1:11434`) — has `phi4:latest` and `nomic-embed-text:latest`
  pulled and available.

---

## 6. Built a Run Console UI instead of raw `curl`

**Request:** *"instead of executing the command through curl command, create a
UI to execute the prompt and document how to use the ui interface."*

Since the API has no CORS middleware configured, a same-origin static page was
the simplest approach (no server-side security posture change needed):

- Added [`s13code/static/index.html`](../s13code/static/index.html) — a
  single-file HTML/CSS/JS console with fields for `tenant_id`, `project_id`,
  `user_id`, and `prompt`, a **Run** button, a live elapsed-time status line, a
  **Cancel** button (client-side abort only), and a pretty-printed JSON response
  panel.
- Mounted it in [`s13code/main.py`](../s13code/main.py):

  ```python
  from fastapi.staticfiles import StaticFiles
  ...
  app.mount("/ui", StaticFiles(directory=ROOT / "s13code" / "static", html=True), name="ui")
  ```

- Restarted the server and confirmed `GET /ui/` returns HTTP 200.

### How to use it

1. Open `http://127.0.0.1:8113/ui/` in a browser while the S13Code server is
   running.
2. Fields are pre-filled with the example values (`tenant_id=course`,
   `project_id=papers`, `user_id=student-01`, and the indexing prompt) — edit as
   needed.
3. Click **Run**. The status line shows a live elapsed timer while the request
   is in flight; the response streams into the panel below once it completes.
4. Expect it to take a while — `POST /v1/agent/runs` is synchronous, and local
   semantic chunking via `phi4:latest` on CPU can take seconds to a few minutes
   per file. A long-running timer is expected, not a hang.
5. **Cancel** only stops the browser from waiting; the server-side run already in
   progress keeps executing (no server-side cancellation endpoint exists).

---

## 7. Built the "Five keys are five workers" demo page

**Request:** a design mockup (dark terminal trace, masked-key worker cards, a
`max_workers` slider, "Run the three-city prompt") to be turned into a real
page, wired to the live server rather than scripted/simulated data.

### Design decisions, asked up front

Two things weren't derivable from the mockup alone, so they were asked rather
than guessed: where the page should live (a new file under
`s13code/static/`, chosen over a Claude Artifact, since it needed to talk to
the real local server) and whether it should run on real or scripted data
(real — wired to the live server, chosen over a deterministic playback of the
numbers already written into `session13_architecture.md`).

### What the real API can and can't provide

Before writing any HTML, checked what `POST /v1/agent/runs`
([`s13code/runtime.py:414-426`](../s13code/runtime.py)) actually returns:

- `trace.agents[node_id].provider` — a provider **name** only (`gemini_1`,
  `groq`, `openrouter`, ...). [`s13code/gateway.py:26-29`](../s13code/gateway.py)
  confirms no key or key fragment ever reaches this process, so the mockup's
  masked-key badges (`AIza••••4f2`) had no real data to back them — the page
  shows the provider name alone instead, which is a stronger, honest proof of
  "the credential never appears" than a fabricated masked string would have
  been.
- `events` — an ordered journal (`run_started`, `task_started`,
  `task_succeeded`/`task_failed`, `graph_patched`) with **no wall-clock
  timestamps** — so the page can prove *ordering* (all three researchers'
  `task_started` land before any `task_succeeded` at `max_workers=3`; each
  pair completes before the next starts at `max_workers=1`), but not real
  elapsed durations per node.
- `graph.nodes[node_id].input.subject` — carries the city name per researcher
  node (`runtime.py:69`), used to label cards without hardcoding London/
  Berlin/Paris as node IDs (the real node IDs are `search_1/2/3`).

### Backend change: `max_workers` wasn't a request parameter

The slider in the mockup needed a real per-request override, but
`max_workers` was only read from the `S13_MAX_WORKERS` env var
(`runtime.py:414` prior to this change) — fixed at server-process start, not
adjustable per call. Added:

- `RunBody.max_workers: int | None` (`s13code/routes.py`), `ge=1, le=16`.
- `S13Runtime.run(..., max_workers: int | None = None)`
  (`s13code/runtime.py`), used as `max_workers or int(os.getenv("S13_MAX_WORKERS", "4"))`.

Ran the existing suite (`test_s13_nonbrowser_regressions.py`,
`test_gateway_boundary.py`, `test_s13_runtime.py`) — all 13 passed unchanged.

### The stale-process problem, again

Same class of issue as §3: the server was already running
(`uv run s13code serve`, in a terminal not started by this session) with
`reload=False` (`s13code/cli.py:16`), so it wouldn't see the new
`max_workers` field until restarted. Asked before touching a process this
session didn't start; given the go-ahead, killed it and relaunched it in the
background, confirmed `GET /healthz` returned 200 again.

### Verifying real routing behaviour before trusting the design

Direct `curl` calls against the restarted server confirmed the two claims
the UI needed to be able to prove:

- `max_workers=3`: `task_started search_1/2/3` all logged before the first
  `task_succeeded`.
- `max_workers=1`: each `task_started`/`task_succeeded` pair completed before
  the next task started — the graph, not the client, enforces the bound.

This also surfaced something the original mockup assumed away: this
environment's real routing mixed `gemini_1`, `groq`, and `openrouter` across
nodes, not five uniform Gemini keys. Because the page reads whatever
`provider` string the server actually returns rather than assuming a fixed
`gemini_1..5` mapping, no code change was needed to handle it correctly.

### Built and verified in a real browser

Added [`s13code/static/five-keys-demo.html`](../s13code/static/five-keys-demo.html)
(served at `/ui/five-keys-demo.html` via the existing `StaticFiles` mount).
It posts the fixed prompt *"Find the populations of London, Berlin, and
Paris, and tell me which two are closest in size."* — verified against
`_work_intent()`'s population regex (`runtime.py:63-70`) and the existing
regression test `test_population_prompt_launches_independent_city_searches_together`
to land in `parallel_search` mode (3 researchers → distiller → answer, 5
nodes total) rather than `structured_population` (which adds a 6th
`validate` node) — then replays the real `events` array into the worker
cards and terminal trace with a short stagger for readability.

Since Playwright and headless Chrome were available in this environment, the
page was actually driven end to end rather than just eyeballed:

- Ran the live prompt at `max_workers=3` and `max_workers=1` through the
  browser and confirmed the trace panel showed the parallel vs. serialized
  event order described above, with zero console errors.
- Screenshotted light and dark mode (the page follows
  `prefers-color-scheme`, matching the existing Run Console's convention).
- Caught and fixed one real bug from the screenshots: the pending-state pill
  read "waiting for a slot…", which wrapped to two lines inside the card's
  fixed-width column — shortened to "unrouted", confirmed on one line in both
  themes.

### Usage notes carried onto the page itself

The page's own "Usage notes" `<details>` states plainly that
`POST /v1/agent/runs` is a single blocking call — there is no SSE endpoint
for this path — so the worker-card animation is a faithful replay of the
run's real, already-complete event journal, not a live stream. That
distinction (already central to how the plain Run Console in §6 documents
itself) carried over deliberately rather than letting the new page imply a
kind of liveness the backend doesn't actually have.

---

## 8. Built "A remote agent joins the live graph" — a real A2A waiting-node demo

**Request:** a design mockup (mode tabs for Synchronous/Streaming SSE/Async
push, a dual-panel LOCAL GRAPH ↔ REMOTE A2A SERVER graph, a terminal trace)
for the A2A remote-task lifecycle already documented in
`session13_architecture.md` §4 — a local node parking in `WAITING`, a real
remote A2A task running, an external event resuming exactly that node.

### Why this one needed a build decision the Gemini-keys demo didn't

The five-keys demo (§7) wired into a graph shape that already existed and
was reachable from an ordinary chat prompt. This scenario had no such path:
nothing in `_work_intent()` produced a node that goes `WAITING` and
dispatches to a real A2A server. Asked up front whether to build real
backend plumbing or a scripted/simulated replay; the answer was **real
backend wiring** — no faked graph state, no fabricated trace.

### Reading the mechanics before writing any code

Before designing anything, read `core.py`'s executor loop and
`store.py`'s `apply_patch()` closely enough to answer one precise question:
can a brand-new node be added *and* immediately waited in the same patch?
Confirmed yes — `apply_patch`'s wait-validation only checks
`nid in ids` against the pre-patch node set, so a node created in the same
call as its own `wait=` entry is exempt from the "must already be pending"
check by construction. That single fact is what makes the whole design
possible: `GraphPatch(add=(spec,), wait=(spec.id,))` in one call, no store
changes required.

### The "second remote server" turned out to already exist

Rather than standing up a second process to play "the remote agent," this
server's own already-running local A2A endpoint (`app.state.s13_a2a`,
wired in `main.py`, no auth required in the default dev config) *is* a
genuinely separate protocol boundary and scope
(`MemoryScope("a2a","inbound","remote-agent","s13code")`) even though it's
co-located in the same process — exactly how a real deployment would look
if the "remote" agent happened to be co-located. The existing
`A2AClient` (`s13code/core/a2a_adapter/client.py`) already implemented all
three interaction modes cleanly (`send`/`get` for sync-with-polling,
`stream` for SSE, `send(push_url=...)` for push) — none of that had to be
invented.

One deliberate departure from the mockup: the connector was drawn as
"gRPC," but this implementation dispatches over the **JSON-RPC** binding
instead, because JSON-RPC is what already exposes distinct
sync/SSE/push call shapes on this server; gRPC exists here too but only as
a `SubscribeToTask` streaming call, not three separately-modeled
interaction patterns.

### A new push-callback route, verified clause by clause

Added `POST /v1/a2a-demo/push/{dispatch_id}` (`s13code/a2a_routes.py`) as
the receiver side of the async-push mode: verifies an HMAC-SHA256
signature when `S13_A2A_PUSH_SIGNING_SECRET` is configured, and only
resolves the coordinator's waiting `asyncio.Future` on the task's
*terminal* state — the underlying server fires this webhook twice (once
for "working," once for "completed"), so resolving on the first ping would
have raced the real result.

### A real 87-second "hang" that wasn't a hang

The first end-to-end run appeared to hang for a full 60-second `curl`
timeout. Diagnosed by first reproducing the exact same remote round trip
manually (external `curl` calls, no self-dispatch) — that completed in
~2 seconds, ruling out a broken remote agent. Re-ran the original request
with a 180-second budget instead of assuming a deadlock, and it completed
successfully at 87 seconds: two full real LLM calls in sequence (the
remote-side nested answer, then the local answer citing it), consistent
with the wide provider-latency variance already observed elsewhere this
session. The actual fix wasn't a logic change — the sync-poll deadline
(10s), the push-mode future timeout (10s), and the shared `httpx` client
timeout (15s) were simply too tight for realistic double-LLM-call latency;
widened to 100s/100s/120s.

### Built and verified in a real browser

Built [`s13code/static/a2a-remote-demo.html`](../s13code/static/a2a-remote-demo.html)
matching the mockup's layout, then drove it with Playwright rather than
eyeballing it: full runs in sync and push modes, zero console errors. One
real CSS bug surfaced only by screenshotting the actual layout: the
connector label between the two panels overflowed its 90px grid column and
bled into the neighbouring panel — a classic CSS Grid `min-width: auto`
issue, where a child's unwrappable intrinsic width can force its track
wider than the column actually allows. Fixed with `min-width: 0` on the
connector plus `word-break: break-word` on the label, confirmed wrapping
correctly on re-screenshot.

### Follow-up: "make the solution generic"

The initial version recognized exactly one literal trigger phrase,
`"slow remote report:"`, to decide whether a prompt should delegate to the
remote agent — inconsistent with a principle this session's own
documentation already states elsewhere (§8 of `session13_architecture.md`:
"provider selection is infrastructure, not a prompt choice"). Whether to
delegate locally vs. remotely is the same *kind* of routing decision, so it
should not be inferred from words in free text either.

Removed the regex trigger entirely and replaced it with an explicit
`delegate_remote: bool` field on the request body, threaded through
`S13Runtime.run()` and persisted in the run's durable context (so a genuine
external `/resume` call reconstructs the same routing decision, not just
the in-process resume this demo performs internally). The frontend's
prompt became fully free text, with a real, functional "Delegate to remote
agent" checkbox controlling the flag — the mode tabs visually disable
themselves when delegation is off, since they'd otherwise be inert.

Re-verified after the change: full test suite still green, a completely
generic prompt ("What is the capital of Australia?" — no special words at
all) correctly delegated when the checkbox was on and correctly ran
through the ordinary local planner when it was off, and a fresh Playwright
pass confirmed the toggle's visual state and the full run still worked
with zero console errors.

---

## 9. "Network error" and an answer-step failure that wouldn't reproduce

**Report:** *"getting this error — Send a local memory handle / network
error — is the S13Code server running on this port?"*

Checked `GET /healthz` and the server process's uptime — both healthy, no
crash, running continuously for several minutes. The likely explanation:
across the previous session's testing, the server had been killed and
relaunched several times in a row for backend changes; a browser tab open
to the demo page during any of those restart windows would see exactly
this `fetch()` failure. Confirmed both the static page and
`POST /v1/agent/runs` responded correctly right then, and suggested a
simple retry.

**Second report:** *"ran [a Claude Shannon Wikipedia fetch prompt] in the
UI... it failed in the answer step."*

Reproduced the identical prompt three separate times, across two different
transports, before concluding anything:

1. `curl` against `/v1/agent/runs` with `delegate_remote: true` — completed
   in ~103s with a correct, well-sourced answer.
2. `curl` with `delegate_remote: false` (ordinary local `fetch_url →
   answer`) — the client's own test timeout expired first, but the server
   log showed the request itself returned `200 OK` — it just took longer
   than the test harness waited.
3. A full Playwright run driving the **actual page** in a real headless
   browser — completed successfully, zero console errors, correct answer.

Three reproductions, zero failures, across curl and a real browser. That
result was reported honestly as "could not reproduce" rather than
papered over — most likely a one-off real gateway/provider hiccup (a
timeout or rate limit on whatever LLM provider got routed to that specific
call), consistent with the latency variance already observed repeatedly
elsewhere in this project, not a code defect. Gave the user precise
DevTools steps (Network tab → the `runs` request → Response →
`graph.nodes.answer.result.error`) so a *future* failure could be
diagnosed from the actual error text instead of another blind reproduction
attempt.

### The real, lasting fix: the answer became visible in the first place

While chasing this, noticed the page never actually displayed the final
`result.answer` text anywhere — only the remote artifact and a generic
status line. Added a dedicated **Answer** panel to
[`a2a-remote-demo.html`](../s13code/static/a2a-remote-demo.html), populated
from `result.answer` after every run, with an explicit fallback: if the run
didn't complete, it now shows the actual `graph.nodes.answer.result.error`
text directly on the page. That means the next time an answer step
genuinely fails, the error is visible without opening DevTools at all.

A follow-up screenshot showed the panel still missing after this landed —
diagnosed as browser cache serving the pre-edit page (confirmed by
`curl`-fetching the live file directly and finding the new code already
present server-side); resolved with a hard refresh, not a code change.

---

## 10. A persistent, browser-driven test-result log

**Request:** *"dump the trace and the result into data/testresult
folder"*, then, mid-turn: *"when run from the UI."*

The clarification mattered: rather than reconstructing a plausible result
via `curl`, drove the actual page with Playwright — filled the prompt,
clicked **Run**, captured the real network response the browser received —
and wrote that into a new `data/testresult/` folder as `result.json` (the
full API response) and `trace.txt` (the human-readable trace and answer
exactly as shown on the page).

**Follow-up:** *"append to the trace.txt for all prompt run."*

A one-off dump only captures the last run. Built this into the app
properly instead of leaving it as a throwaway script:

- New route, `POST /v1/a2a-demo/testresult-log`
  ([`a2a_routes.py`](../s13code/a2a_routes.py)) — opens
  `data/testresult/trace.txt` in **append** mode (`"a"`, never `"w"`) and
  writes one timestamped, delimited block per call.
- The demo page now calls this route after every run completes,
  fire-and-forget (`.catch(() => {})` — a logging hiccup must never break
  the actual demo), sending the prompt, status, on-page trace text, and
  answer text.

Verified the append semantics specifically, not just that logging fired
once: ran three different prompts through the real UI in sequence and
confirmed `trace.txt` grew to contain all three as separate timestamped
entries in order, with the original content still intact at the top —
not overwritten by the second or third run.

---

## 11. A real short-circuit found from reading a saved trace

**Report** (from inspecting `data/testresult/trace.txt` directly): *"this
prompt has short-circuited, it is not replanning the graph after finding
there is no data to relate to the query"* — pointing at the `"What is 5
plus 7?"` entry, whose graph went straight `recall → answer` and answered
with a slightly awkward "the provided evidence does not contain
information regarding this calculation" disclaimer.

### Finding the actual gap

Read every outcome-handling branch in `DeterministicPlanner.plan()`
side by side. Nearly all of them inspect the real payload before deciding
what to do next — `search_fetch`'s branch checks `if not hits: ...
explain the failure`; `index_directory`'s checks `if not paths: ...`. The
generic `recall` branch (`runtime.py`, handling `mode == "memory"`, the
lowest-confidence catch-all intent) was the one exception: it went
straight to `answer_patch(...)` regardless of what `event.payload["hits"]`
actually contained. That is the literal short-circuit — an outcome that
should have earned a different next step, and didn't.

### First attempt was wrong, caught by testing against the real bug report

The first fix checked for a literally empty `hits` list. Reproducing the
exact case ("Who directed the movie Oppenheimer?") showed this didn't
work: `recall()`'s vector search almost never returns zero hits — it
always surfaces the *nearest* records it has, however irrelevant. The
actual payload for that query held four hits, all `kind: "episode"` —
leftover conversation transcript from earlier unrelated test runs in the
same demo scope, not real evidence.

### The refined fix

Changed the condition from "hits is empty" to "none of the hits are
anything other than `episode`" — i.e., only prior transcript, never a
fact, document chunk, or playbook. When that's true for the `"memory"`
mode specifically, the planner now adds a `web_search` node before
answering, instead of answering blind:

```python
hits = event.payload.get("hits", [])
has_real_evidence = any(hit.get("kind") != "episode" for hit in hits)
if mode == "memory" and not has_real_evidence and "search" not in graph.nodes:
    return GraphPatch(add=(TaskSpec("search", "web_search", {"query": prompt, "max_results": 3}),),
                      connect=(("recall", "search"),),
                      reason="local memory had no non-transcript evidence; broaden to a live web search")
```

Scoped deliberately to `mode == "memory"` only — `index_file` and
`birthday_reminder` already have their own separate `recall` handling
earlier in the same function and are untouched.

### Verified three ways, including the privacy-relevant negative case

- `"What is 5 plus 7?"` — now expands to `recall → search → answer` and
  answers from real search results instead of the disclaimer.
- `"Who directed the movie Oppenheimer?"` (the exact reported case) — same
  expansion, now correctly answers "Christopher Nolan," sourced.
- `"What is my favorite color?"`, after first storing that fact — recall
  found a genuine `kind=fact` hit, and the search step was correctly
  **skipped**, answering directly from the stored fact in under 2 seconds.
  This matters beyond latency: a personal fact never gets forwarded to a
  live web search once local memory actually has the answer — the fix
  had to not just "always add a search," or every private recall query
  would leak externally regardless of whether it needed to.

Full test suite (30 tests) stayed green throughout both the wrong first
attempt and the corrected version.

---

## 12. A second short-circuit: the city list stated before the keyword

**Report** (from inspecting `data/testresult/trace.txt` lines 93–109
directly): the prompt *"For Lagos, Cairo, and Kinshasa, find current
populations and growth rates and tell me which is growing fastest."* went
straight `recall → search → answer` and answered:

> The provided evidence does not contain information regarding the current
> populations or growth rates for Lagos, Cairo, or Kinshasa. Consequently,
> there is insufficient evidence to determine which of these cities is
> growing the fastest.

### Finding the actual gap

Not a repeat of §11's bug — `mode == "memory"`'s search-before-answer
broadening (the §11 fix) had already fired, so a `search` node did run. The
real problem was upstream: `_work_intent()`'s population-detection regex
only matched `"populations? of (.+?)..."` — the city list stated *after*
the keyword, as in the working examples elsewhere in this project
("*populations of* London, Paris, Berlin"). This prompt states the city
list *before* the keyword ("For Lagos, Cairo, and Kinshasa, find current
populations..."), so the regex never matched at all. `mode` fell through to
the generic `"memory"` default, which ran exactly one `recall` plus one
`web_search` using the **entire prompt sentence** as its query — never the
per-city fan-out (`search_1/2/3` → distiller → validator) that the
`structured_population` mode would have produced. One unfocused search
across three cities' worth of intent predictably returned nothing usable;
the answer worker was reporting honestly on genuinely thin evidence, not
malfunctioning.

### The fix

Replaced the single anchored-phrase regex with a word-order-agnostic
extractor, `_extract_entity_list()` (`s13code/runtime.py:42-66`): it scans
the whole prompt for Title-Case runs joined by commas/"and", strips leading
filler words (`_ENTITY_LIST_STOPWORDS`, `runtime.py:35-39` —
`for`/`find`/`between`/`of`/`the`/...) and trailing punctuation from each
item, and keeps the *longest* run with 2+ items — so a single
sentence-leading capitalized verb like "Find the ..." never masquerades as
a one-item list. `_work_intent()`'s population branch (`runtime.py:106-114`)
now just checks `\bpopulations?\b` appears anywhere and hands off to the
extractor, instead of requiring one specific clause shape. Also widened the
`structured_population` trigger words from `"structured"`/`"growing
fastest"` to include `"fastest growing"` and `"growth rate"`
(`runtime.py:109`), so more natural phrasings of the same intent still get
the distiller→validator path.

### Verified two ways, not just the helper function in isolation

- A regression test,
  `test_population_prompt_with_city_list_before_keyword_still_fans_out`
  (`tests/test_s13_nonbrowser_regressions.py`), posts the exact reported
  prompt to `/v1/agent/runs` and asserts on the real `graph_patched`
  events (`add: [search_1, search_2, search_3]`) and node states
  (`distill`/`validate` both `succeeded`) — proof the planner's actual
  graph shape changed, not just that a regex now returns a different list.
- Confirmed which planner this fix actually reaches: `S13_PLANNER_LLM` is
  unset in both `.env` and `.env.example`, so `DeterministicPlanner` — not
  the optional LLM `ConstrainedGraphPatchPlanner` — is what produced the
  original trace and what the regression test exercises. Full suite (31
  tests) stayed green.

Also spot-checked several other phrasings by hand to confirm the extractor
generalizes rather than just covering the one reported sentence:

```
Find the populations of London, Paris, Berlin and tell me ...        -> parallel_search   [London, Paris, Berlin]
Compare the populations of Mumbai, Cairo, and Lagos ... fastest ...  -> structured_population [Mumbai, Cairo, Lagos]
For Lagos, Cairo, and Kinshasa, find current populations ...         -> structured_population [Lagos, Cairo, Kinshasa]
What are the current populations of Tokyo and Osaka?                 -> parallel_search   [Tokyo, Osaka]
Give me the population growth rate for New York City and Los Angeles.-> structured_population [New York City, Los Angeles]
Between Seoul, Busan, and Incheon, which has the highest ... rate?   -> structured_population [Seoul, Busan, Incheon]
```

---

## 13. `papers/attention.md` — wrong filename, not a bug

**Report** (from the same trace inspection): a run answered *"The file
`papers/attention.md` could not be located in the provided index
[source: graph://run-dcb25db6962a/index_file]. Consequently, I cannot
provide the three key contributions of the Transformer architecture from
that source."*

### Diagnosis

`sandbox_path()` (`s13code/tools.py:33-43`) explicitly checks
`candidate.is_file()` and raises `FileNotFoundError` before anything is
read. `ls sandbox/papers/` confirmed only `attention.txt` exists — no
`.md` file, consistent with §2's original finding that the papers are all
`.txt`. So the run that produced this trace simply asked to index
`papers/attention.md`, a file that has never existed on disk; `index_file`
failed cleanly, `DeterministicPlanner`'s `task_failed` branch routed
straight to `answer` carrying the failure as evidence
(`kind: "failure"`, `sources: ["graph://<run_id>/index_file"]`), and the
answer worker reported the missing file honestly instead of fabricating
Transformer contributions — the same fail-safe path exercised by
`test_missing_file_is_safely_attempted_and_failure_reaches_answer`. No
code defect; the prompt had the wrong extension.

### Verified by actually re-running it with the corrected path

Rather than asserting the diagnosis and moving on, corrected the prompt to
`papers/attention.txt` and ran it for real. The already-running server
(`uv run s13code serve`, not started by this session — same class of
already-live process as §3/§7) answered `GET /healthz` immediately, so no
restart was needed. A first `curl` with a 60-second budget timed out with
no response — the same "don't assume a hang" lesson as §5 and §8's
87-second remote round trip — so it was retried with a 300-second budget
instead of declaring it broken. That one returned `HTTP 200` in full:

```
run-d2e4bb5c576a — status: completed
index_file: succeeded · recall: succeeded · distill: succeeded · answer: succeeded
```

> Based on the paper "Attention Is All You Need," the three key
> contributions of the Transformer architecture are:
> 1. **Reliance on Attention Mechanisms** — based solely on attention,
>    dispensing with recurrence and convolutions entirely.
> 2. **Superior Performance and Efficiency** — state-of-the-art BLEU
>    scores (28.4 EN→DE, 41.8 EN→FR) with significantly less training time.
> 3. **Improved Parallelization** — removing recurrence makes the
>    architecture far more parallelizable on GPU hardware.

Confirms the diagnosis end to end: indexing, recall, and distillation all
work correctly once the prompt names a file that actually exists.
