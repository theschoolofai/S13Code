# New Skill — Speculative Work With Deterministic Cancellation (`race_fetch`)

This document captures the working session that implemented Part 2 of the
Session 13 assignment: extend one boundary of the live graph with an
outcome-driven behavior the existing planner cannot express well.

---

## The assignment

> **Part 2: extend one boundary.** Choose one track.
>
> **Live graph track.** Add an outcome-driven behavior that the current
> planner cannot express well: speculative work with deterministic
> cancellation, a human-approval wait, a quorum, a retry policy that
> distinguishes transient from permanent failure, or a budget-aware branch.
> Prove that future nodes do not exist before their inputs and that
> cancelled work does not leak a late result into the graph.

## What the phrase actually means

**Speculative work** means starting more computation than you know you'll
need, because at the moment you start it you can't yet tell which piece
will actually pay off. You're trading wasted work for latency: instead of
figuring out which URL is likely to respond fastest and only fetching that
one, you fetch all of them at once and let the real world tell you which
one won.

**Deterministic cancellation** is the other half: once you get an answer,
the *rule* for stopping the rest is fixed and inspectable in advance — not
"ask the LLM which ones to cancel," not "whichever finishes last,
arbitrarily." In `race_fetch` the rule is exactly one sentence: *the first
fetch to succeed with non-empty text wins; everything else still pending or
running gets cancelled in that same patch.* Same inputs, same rule, same
outcome every time — which is why it fits `DeterministicPlanner` rather
than needing a model call.

Concretely, in what got built:

```
run_started
  ├── fetch_1 (races)
  └── fetch_2 (races)

fetch_1 succeeds with real text
  └── graph_patched: add [answer], connect fetch_1→answer, cancel [fetch_2]
        └── fetch_2's in-flight coroutine gets asyncio.CancelledError
```

Why this needed *both* halves, not just one:

- Speculation alone (start both, always wait for both) is just the old
  `fetch` mode — a wave-wide barrier. You still pay the latency of the
  slowest racer even though you didn't need it.
- Cancellation alone, without a deterministic trigger, would mean the
  planner (or an LLM) deciding case-by-case which sibling to kill —
  nondeterministic, harder to reason about, and exactly the kind of thing
  this codebase deliberately keeps out of the LLM's hands (§1 of
  `session13_architecture.md`: "the model decides what is useful, code
  decides what is possible").

The two invariants the assignment asks to prove fall directly out of this
combination, not out of "cancellation" as a generic feature:

1. **The winner's downstream node can't predate its own input** — `answer`
   is only added by the patch reacting to `fetch_1`'s real `task_succeeded`
   event, never at `run_started`. If it existed earlier, it wouldn't be
   *speculative* execution finding its winner — it'd be a plan committed
   before the evidence existed.
2. **A cancelled loser's result must never sneak into the graph** — because
   cancellation here isn't "the loser was slow and irrelevant," it's "the
   loser might have been about to produce something real" (that's the whole
   premise of racing multiple candidates). If a late result *could* leak
   in, you'd have a race condition deciding the outcome instead of the
   deterministic rule. That's why the proof digs down to the store layer
   (`record_outcome` refusing to write into an already-cancelled node) —
   not just "the test didn't observe a leak," but "the leak is structurally
   impossible."

## Choosing the track

Grepped `s13code/runtime.py` for `cancel`/`retry`/`quorum`/`budget`/
`approval` first, to find what `DeterministicPlanner` — the planner that
actually drives production runs (`S13_PLANNER_LLM` is unset in `.env`) —
already does. It never once emits `cancel=`. The only cancellation anywhere
in the codebase lived in the generic `live_graph` executor/store primitives
and their own low-level scripted tests
(`test_planner_cancels_running_sibling`,
`s13code/core/live_graph/tests/test_live_graph.py`) — never reached by a
real application intent. `store.py`'s own comment even names the gap
directly: *"a planner may conclude that an answer is final while a
speculative sibling is still running"* — describing the mechanism that
existed but nothing in `runtime.py` used.

**Chosen: speculative work with deterministic cancellation.** It maps onto
an existing skill (`fetch_url`) with the smallest possible surface area, and
it's the option that naturally exercises *both* invariants the assignment
asks to prove — a winner earns new graph structure from a real outcome, and
a loser's would-be result must never land in the store.

## What the current planner can't express

The existing `fetch` mode (`_work_intent()`, `runtime.py`) always waits for
**every** URL to reach a terminal state before proceeding — a wave-wide
barrier:

```
fetch_1 ─┐
fetch_2 ─┼─ (all must finish) ─→ distill/answer
fetch_3 ─┘
```

There was no way to say *"start every candidate, but the moment one comes
back with real content, stop waiting on the rest and answer from that one"*
— `DeterministicPlanner`'s only two levers for a group of sibling tasks are
"wait for all of them" (used everywhere) or "cancel one because a specific
different task decided it's obsolete" (used nowhere by an actual intent).
Neither expresses *N candidates racing, the graph itself picking the
winner*.

## Design

### Trigger — `_work_intent()`

```python
urls = re.findall(r"https?://[^\s)>]+", prompt)
race_words = ("whichever", "race", "fastest to respond", "first to respond")
if len(urls) >= 2 and any(word in lower for word in race_words):
    return "race_fetch", [TaskSpec(f"fetch_{i + 1}", "fetch_url", {"url": url.rstrip(".,")})
                          for i, url in enumerate(urls)]
```

Placed *before* the existing broad `fetch` trigger (`"fetch"`/`"read"`/
`"tell me"`), since that one would otherwise swallow race prompts too.
Reuses the existing `fetch_url` skill verbatim — no new skill needed.

### Winner selection and cancellation — `DeterministicPlanner.plan()`

```python
if mode == "race_fetch" and event.node_id and event.node_id.startswith("fetch_"):
    won = event.kind == "task_succeeded" and bool((event.payload.get("text") or "").strip())
    if won and "answer" not in graph.nodes:
        losers = tuple(node_id for node_id, node in graph.nodes.items()
                       if node_id.startswith("fetch_") and node_id != event.node_id
                       and node["state"] in {"pending", "running"})
        return GraphPatch(add=(TaskSpec("answer", "answer_with_evidence", {"query": prompt}),),
                          connect=((event.node_id, "answer"),), cancel=losers,
                          reason=f"{event.node_id} won the fetch race with real content; "
                                 f"cancelling {len(losers)} still-racing siblings")
    racers = [node for node_id, node in graph.nodes.items() if node_id.startswith("fetch_")]
    if "answer" not in graph.nodes and all(node["state"] not in {"pending", "running"} for node in racers):
        return self.answer_patch(graph, reason="the race ended with no source returning usable content")
    return GraphPatch()
```

Two properties worth being precise about:

- **The winner rule is deterministic, not LLM-guessed** — "first
  `task_succeeded` with non-empty text" — and ties are broken by the
  executor's own pre-existing `sorted(done, key=lambda item:
  in_flight[item].id)` (`core.py`), so no new nondeterminism was introduced
  anywhere.
- **The `"answer" not in graph.nodes` guard is a belt-and-braces check, not
  the actual leak-prevention mechanism.** By the time a cancelled sibling
  could theoretically produce a late event, the executor has already
  discarded it two layers down (see "Proof" below) — this branch simply
  never gets invoked twice for the same race.

If every racer terminates with no usable content, it falls back to the
existing generic `answer_patch` helper — an honest "nothing came back"
answer, not a fabricated one.

## Proof, at two layers

The assignment's two invariants — *future nodes do not exist before their
inputs* and *cancelled work does not leak a late result* — were proven at
the two places they actually get enforced, not just observed once
end-to-end.

### 1. Store level — the persistence-layer guarantee, with no timing dependence

`s13code/core/live_graph/tests/test_live_graph.py`,
`test_record_outcome_rejects_a_result_for_an_already_cancelled_node`:
manually reproduces the exact same-tick race the executor's own `state ==
CANCELLED: continue` guard (`core.py:153`) exists to handle — a sibling
whose worker had *already computed a real result* before the cancel patch
landed:

```python
won = store.record_outcome("race", "a", True, {"real_value": "A"})
store.apply_patch("race", GraphPatch(cancel=("b",), reason="a won the race"), trigger_event=won.sequence)
assert store.node_state("race", "b") == "cancelled"

with pytest.raises(GraphMutationError):
    store.record_outcome("race", "b", True, {"real_value": "B, computed too late"})
assert store.snapshot("race").nodes["b"]["result"] is None
```

`record_outcome`'s `UPDATE ... WHERE state=?` requires `RUNNING`
(`store.py:121-124`); once `apply_patch` has flipped a node to `CANCELLED`,
that `UPDATE` matches zero rows and `record_outcome` raises
`GraphMutationError` — deterministically, with no dependence on asyncio
scheduling order.

### 2. Runtime level — the real behavior, driven through the actual HTTP path

`tests/test_race_fetch.py`,
`test_race_fetch_cancels_the_loser_and_the_answer_only_sees_the_winner`:
drives a real `S13Runtime` run through `/v1/agent/runs` with a fast winner
and a loser that blocks forever on an unset `asyncio.Event` — genuinely
interrupted mid-flight, not merely left unawaited:

```python
async def fetch(url):
    if url == "https://fast.test/ok":
        return {"url": url, "status": 200, "content_type": "text/plain", "text": "FAST WINNER CONTENT"}
    if url == "https://slow.test/ok":
        try:
            await asyncio.Event().wait()  # never set: only cancellation ends this
        except asyncio.CancelledError:
            slow_cancelled.set()
            raise
```

**Invariant 1 — future nodes don't exist before their inputs**, checked
against the real event journal, not just the final state:

```python
winner_succeeded = next(e for e in events if e["kind"] == "task_succeeded" and e["node_id"] == "fetch_1")
add_answer = next(e for e in events if e["kind"] == "graph_patched" and "answer" in e["payload"]["add"])
assert add_answer["payload"]["trigger_event"] == winner_succeeded["sequence"]
assert add_answer["payload"]["connect"] == [["fetch_1", "answer"]]
assert add_answer["payload"]["cancel"] == ["fetch_2"]
earlier = [e for e in events if e["sequence"] < add_answer["sequence"]]
assert not any(e["kind"] == "graph_patched" and "answer" in e["payload"]["add"] for e in earlier)
```

`answer`'s own creating patch is causally the winner's real outcome — not
run_started, not any earlier event — and nothing in the journal ever added
it before that.

**Invariant 2 — cancelled work doesn't leak**:

```python
nodes = result["graph"]["nodes"]
assert nodes["fetch_2"]["state"] == "cancelled"
assert nodes["fetch_2"]["result"] is None
assert slow_cancelled.is_set()  # the coroutine was actually interrupted

evidence = captured["prompt"].split("Authorized memory evidence:\n", 1)[1]
assert "FAST WINNER CONTENT" in evidence
assert "slow.test" not in evidence
```

One precision worth calling out from actually writing this test: an
earlier version asserted `"slow.test" not in captured["prompt"]` over the
*whole* LLM prompt and failed — because the user's own request text
naturally still names both URLs (`"Whichever of these loads first,
https://fast.test/ok https://slow.test/ok, ..."`). The real claim isn't
"the loser's URL never appears anywhere" — the user said it, that's
expected — it's "the loser's URL never appears in the *evidence* section,"
which is what an LLM would actually treat as grounding. Narrowed the
assertion to the evidence slice specifically.

A second test,
`test_race_fetch_explains_when_every_racer_comes_back_empty`, covers the
no-winner fallback: both racers return `text: ""`, and the graph still
reaches a real `answer` node rather than hanging.

## Result

Full suite: **57/57 passing** (`pytest tests/ s13code/`), including the two
new proof tests and the pre-existing `test_planner_cancels_running_sibling`
/ `test_planner_cancels_future_work_after_outcome` executor-level tests
that this feature's cancellation semantics build directly on top of.

---

## Worked example: does it apply to the Lagos/Cairo/Kinshasa prompt?

A natural question once `race_fetch` existed: does this new behavior change
anything about *"For Lagos, Cairo, and Kinshasa, find current populations
and growth rates and tell me which is growing fastest"* — the same prompt
already covered by `docs/session13_architecture.md`'s §1 worked example and
`docs/prompt_ui.md` §12? Checked directly:

```python
from s13code.runtime import _work_intent
mode, tasks = _work_intent("For Lagos, Cairo, and Kinshasa, find current "
                           "populations and growth rates and tell me which is growing fastest.")
```

```
mode: structured_population
  search_1 researcher {'query': 'current population and population growth rate of Lagos', ...}
  search_2 researcher {'query': '... of Cairo', ...}
  search_3 researcher {'query': '... of Kinshasa', ...}
```

**`race_fetch` never triggers here.** Its trigger requires two things
together: 2+ literal `http(s)://` URLs in the prompt, plus a racing word
(`"whichever"`/`"race"`/`"fastest to respond"`/`"first to respond"`). This
prompt has zero URLs — "Lagos, Cairo, and Kinshasa" are city names, not
links to fetch — so the check fails before the racing word even matters.
The prompt falls through to the `\bpopulations?\b` branch instead (the
`_extract_entity_list()` fix from earlier in this session), which pulls out
`[Lagos, Cairo, Kinshasa]`, and `"growing fastest"` selects
`structured_population` mode.

**What this prompt actually gets is the opposite shape from racing.**
`structured_population` fans out `search_1`/`search_2`/`search_3` — one
researcher per city, in parallel — but then *waits for all three* before
adding `distill` → `validate` → `answer`. That's the same wave-wide-barrier
pattern `race_fetch` exists to get away from, just applied to city research
instead of URL fetching. Nothing here gets cancelled; a slow or empty
result for, say, Kinshasa isn't raced against or dropped — `validate`
(`coder_validator` role) exists specifically to refuse a "fastest growing"
conclusion if any city's data is missing or incomparable, rather than
silently picking a winner the way a race would.

**Why racing would be the wrong tool here, not just an unused one.**
`race_fetch` picks *one* winner among redundant sources for the *same*
fact. This prompt needs *all three* cities' data to answer honestly —
racing would silently break the comparison the user asked for, by dropping
Kinshasa's search the instant Lagos's came back first. The two behaviors
solve different problems and neither is more "advanced" than the other;
they're the correct shape for genuinely different situations.

**Where speculative cancellation could still apply, one level down.** Not
across cities, but *within* a single city's lookup — if each city's
population were resolved via multiple redundant search strategies or
providers racing each other, with the first substantive hit winning and the
rest cancelled. That's not implemented; today each `search_i` is a single
`researcher` call per city, not a race. It would be a legitimate follow-up
extension, not a retrofit of this one.

---

## Sample queries to test this skill

Ten prompts, each run through `_work_intent()` directly to confirm the
actual trigger before listing them — not guessed from reading the regex.

> **Correction, added after this doc was first written:** the table below
> was verified for *routing* only — does the prompt select `race_fetch`
> mode? — via `_work_intent()`, which never makes a network call. It was
> **not** verified end-to-end against live URLs, and running query 1
> live surfaced exactly that gap: `example.com/one` and `example.com/two`
> both 404 (`example.com` only serves content at its root), and the
> `.test` TLD used in queries 2 and 4 is reserved by RFC 2606 to never
> resolve at all. Both are correctly-routed `race_fetch` runs that
> honestly report "no source returned usable content" — not a hang, not a
> bug, not "no result" in the sense of nothing coming back — but they will
> **not** show a working race-and-summarize outcome if actually run,
> despite sitting under "real winner expected" below. The one query in
> this whole document actually confirmed end-to-end, live, with a genuine
> winner and a genuinely cancelled 4-second-slow loser, is the one in the
> README's `race_fetch` section (`https://www.python.org` vs.
> `https://postman-echo.com/delay/4`, run `run-3e46747a351a`) — use that
> pair, or another pair of URLs you've confirmed actually resolve, to see
> a real winning race rather than a routing check.

**Trigger the race (`race_fetch` mode) — routing verified; live outcome depends on the URLs actually resolving**

1. `Whichever of these two loads first, https://example.com/one https://example.com/two, fetch it and summarize what it says.` — ⚠️ both URLs 404 live; correctly routes to `race_fetch` and correctly reaches the no-winner fallback, not a working summary.
2. `Race these three pages and tell me about whichever responds first: https://a.test/page https://b.test/page https://c.test/page` — ⚠️ `.test` never resolves (RFC 2606); same caveat as 1.
3. `Fetch whichever of https://news.ycombinator.com and https://lobste.rs loads first and summarize the front page.` — real, publicly reachable domains; not independently re-verified live in this session, but plausible to actually race.
4. `I want the fastest to respond of these mirrors: https://mirror1.test/doc https://mirror2.test/doc https://mirror3.test/doc — fetch and summarize it.` — ⚠️ `.test` again; same caveat as 1–2.
5. `First to respond wins: https://api.github.com https://api.gitlab.com https://bitbucket.org — fetch whichever answers first and describe it.` — real domains; not independently re-verified live.

**Trigger the race — no-winner fallback expected** (exercises the
`answer_patch` fallback branch, not a real race — this is the *intended*
behavior for these two, not a caveat)

6. `Whichever of these loads first — https://this-domain-does-not-exist-12345.test/x https://this-other-domain-also-fake-98765.test/y — fetch it and summarize it.` — both should fail, so the graph should reach an honest "no source responded" answer instead of hanging.
7. `Whichever of these responds first, https://httpstat.us/200 https://httpstat.us/500, fetch it and tell me the result.` — designed as one real winner, one guaranteed 500; ⚠️ `httpstat.us` itself failed to connect from this working environment when checked (separately from this feature — a network reachability issue, not a `race_fetch` bug), so treat this one as unverified rather than confirmed.

**Negative controls — should *not* enter `race_fetch`** (confirms the
trigger stays scoped rather than over-firing)

8. `Fetch https://example.com/only-one-url and tell me what it says.` — only 1 URL, falls to plain `fetch` mode.
9. `Read these two pages and summarize both: https://example.com/a https://example.com/b` — 2 URLs but no racing word, falls to plain `fetch` mode (both fetched, both used, nothing cancelled).

**Scope check — confirms racing doesn't leak into unrelated intents**

10. `For Lagos, Cairo, and Kinshasa, find current populations and growth rates and tell me which is growing fastest.` — no URLs at all, stays on `structured_population` (the wave-wide-barrier mode from §1's worked example). Proves the literal word "fastest" in a prompt doesn't accidentally trip the race trigger on its own — the URL-count gate has to fail first.

Verified mode selection for all ten directly against `_work_intent()`, in
this exact order:

```
1.  race_fetch          -> ['fetch_1', 'fetch_2']
2.  race_fetch          -> ['fetch_1', 'fetch_2', 'fetch_3']
3.  race_fetch          -> ['fetch_1', 'fetch_2']
4.  race_fetch          -> ['fetch_1', 'fetch_2', 'fetch_3']
5.  race_fetch          -> ['fetch_1', 'fetch_2', 'fetch_3']
6.  race_fetch          -> ['fetch_1', 'fetch_2']
7.  race_fetch          -> ['fetch_1', 'fetch_2']
8.  fetch               -> ['fetch_1']
9.  fetch               -> ['fetch_1', 'fetch_2']
10. structured_population -> ['search_1', 'search_2', 'search_3']
```

Queries 1–5 exercise the winning path (cancellation of live siblings); 6–7
exercise the fallback and mixed-failure paths; 8–10 are the regression
guardrails proving the new trigger doesn't over-fire — 8 and 9 fall
correctly to the plain `fetch` mode (one URL is too few to race; two URLs
with no racing word is an ordinary "fetch both" request), and 10 has no
URLs at all, so it can't reach `race_fetch` regardless of the word
"fastest" appearing in the prompt — matching the worked example above.

---

## Tests

`tests/test_race_fetch.py` now has three layers, each proving something the
layer below it can't:

### 1. One test case per sample query — intent routing

`test_sample_query_selects_the_documented_mode` is `@pytest.mark.parametrize`d
over a `SAMPLE_QUERIES` table holding exactly the ten queries listed above,
each paired with the mode and task ids `_work_intent()` was directly
verified to produce for it. Parametrizing rather than writing ten separate
`def test_...` functions means each query still gets its own named,
independently-failing test node — a routing regression on query 6 fails as
`test_sample_query_selects_the_documented_mode[race_fallback_both_unreachable]`,
not a generic "some query changed" failure:

```
test_sample_query_selects_the_documented_mode[race_two_urls_whichever]                         PASSED
test_sample_query_selects_the_documented_mode[race_three_urls_race_word]                        PASSED
test_sample_query_selects_the_documented_mode[race_two_urls_whichever_named_sites]              PASSED
test_sample_query_selects_the_documented_mode[race_three_urls_fastest_to_respond]                PASSED
test_sample_query_selects_the_documented_mode[race_three_urls_first_to_respond]                  PASSED
test_sample_query_selects_the_documented_mode[race_fallback_both_unreachable]                    PASSED
test_sample_query_selects_the_documented_mode[race_mixed_success_and_failure]                    PASSED
test_sample_query_selects_the_documented_mode[negative_single_url_falls_to_plain_fetch]           PASSED
test_sample_query_selects_the_documented_mode[negative_two_urls_no_race_word_falls_to_plain_fetch] PASSED
test_sample_query_selects_the_documented_mode[negative_no_urls_stays_structured_population]        PASSED
```

These call `_work_intent()` directly — no HTTP, no mocked LLM, no mocked
`fetch_url` — so they're fast and can only ever fail for one reason: the
regex/mode-selection logic in `_work_intent()` changed. They prove *which
mode a query lands in*, not what that mode then does once running.

### 2. Two tests proving what the winning mode actually does

The two tests already in the file before this addition —
`test_race_fetch_cancels_the_loser_and_the_answer_only_sees_the_winner` and
`test_race_fetch_explains_when_every_racer_comes_back_empty` — are the
deep, mechanism-level proof: a real `S13Runtime` run through
`/v1/agent/runs`, a genuinely in-flight loser interrupted mid-fetch, the
event journal showing `answer` was only added by the winner's real outcome,
and the loser's content confirmed absent from both the store and the
evidence handed to the LLM. Query 1 in `SAMPLE_QUERIES` and the prompt in
`test_race_fetch_cancels_the_loser_...` describe the same scenario in
different words on purpose — the parametrized table is intentionally
*shallow and broad* (does routing pick the right mode, across many
phrasings?), while these two are intentionally *narrow and deep* (once
`race_fetch` is chosen, does cancellation actually behave correctly?).
Adding full HTTP-level winner/loser mechanics for all ten sample queries
would mostly duplicate that same proof ten times over for no new coverage
— the routing table already establishes each query reaches the right mode.

### 3. The store-level proof underneath both

`s13code/core/live_graph/tests/test_live_graph.py`'s
`test_record_outcome_rejects_a_result_for_an_already_cancelled_node` sits
below both of the above — it isn't specific to `race_fetch` at all, but to
the `GraphStore` primitive every cancellation-based feature (this one
included) depends on: once a node is cancelled, `record_outcome` refuses to
write a late result into it, deterministically, independent of asyncio
scheduling.

**Result:** 67/67 passing (`pytest tests/ s13code/`) — 10 new parametrized
routing cases plus the two existing `race_fetch` mechanism tests and the
store-level guarantee test, on top of the pre-existing suite.

---

## Part 3: attack the exact claim just proved

> Write one adversarial test against the exact feature you added. Try a
> duplicate event, stale document version, wrong tenant, malformed model
> patch, paraphrased semantic suffix, tampered card, replayed webhook, or
> result arriving after cancellation. Show the failure before the fix and
> the same attack failing afterward.

Of that list, **"result arriving after cancellation"** is the one that
maps directly onto this feature — it's the literal second invariant this
whole document already claims to have proven. Attacking it honestly means
not just re-running the existing proof and calling it an attack; it means
actually trying to break the specific guarantee before accepting it holds.

### Hunting for a real hole first

Before writing anything adversarial, spent real effort trying to break the
shipped code through *normal* operation, the way an actual bug would: a
same-tick double-completion where two racers finish in the same
`asyncio.wait()` batch (already covered — the sort-by-id tie-break plus the
`state == CANCELLED: continue` guard in `core.py` handles it, and is what
`test_record_outcome_rejects_a_result_for_an_already_cancelled_node`
already isolates); a crash between `record_outcome` and `apply_patch`
(covered by `GraphStore.resume()` demoting orphaned `RUNNING` nodes back to
`PENDING`, then `_replay_pending_planner_events` re-deriving the same
patch deterministically); a duplicate/replayed event (`apply_patch`'s own
`patches` table makes every `trigger_event` idempotent). None of these
break, because `race_fetch` doesn't reimplement cancellation — it reuses
primitives that were already hardened and tested *before* this feature
existed.

That search came up empty in a useful way: it pointed at a real gap one
layer up, in code this feature *does* own. `answer()`'s evidence-gathering
loop (`runtime.py`) scans every node in the run's snapshot unconditionally:

```python
elif node["skill"] == "fetch_url" and result.get("text"):
    evidence.append({"text": result["text"][:12_000], "sources": [result["url"]], "kind": "web_page"})
```

Nothing here checks whether the node is actually **graph-connected** to
`answer`. The `connect=` edge in the winning patch only controls
*scheduling order* (`store.ready()`), not what evidence gets read. Which
means the entire "cancelled work does not leak" guarantee rests on exactly
**one** thing: the winning patch's `cancel=losers` actually reaching the
store. There is no second, independent line of defense at the evidence
layer. That's the real, honest attack surface — not a contrived one.

### The attack

`tests/test_race_fetch.py`, `_defeat_cancellation()`: wraps the real,
unmodified `GraphStore.apply_patch` and strips `cancel` from every patch
before applying it, leaving `add`/`connect`/`finish` untouched. This isn't
a reimplementation of the feature — the actual `runtime.py`
`DeterministicPlanner` still runs unmodified; only the store's honoring of
one field is defeated, standing in for the realistic class of bug this
represents: a careless refactor that drops a kwarg, a transport/serialization
bug that loses a field, a tampered or partially-applied patch.

```python
def _defeat_cancellation(monkeypatch) -> None:
    original_apply_patch = GraphStore.apply_patch
    def neutered_apply_patch(self, run_id, patch, *, trigger_event):
        neutered = GraphPatch(add=patch.add, connect=patch.connect, cancel=(), wait=patch.wait,
                              resume=patch.resume, finish=patch.finish, reason=patch.reason)
        return original_apply_patch(self, run_id, neutered, trigger_event=trigger_event)
    monkeypatch.setattr(GraphStore, "apply_patch", neutered_apply_patch)
```

Same race scenario as the earlier proof tests, but the "loser" this time
finishes for real after a short, genuine delay (`await asyncio.sleep(0.02)`)
instead of blocking forever — because to observe what happens when it
*isn't* cancelled, it has to actually be allowed to complete.

### Failure before the fix

`test_ATTACK_defeated_cancellation_leaks_the_loser_into_the_graph`, run
with `_defeat_cancellation()` active:

```python
nodes = result["graph"]["nodes"]
assert nodes["fetch_2"]["state"] == "succeeded"  # should have been "cancelled"
assert nodes["fetch_2"]["result"]["text"] == "LOSER CONTENT THAT SHOULD NEVER APPEAR"
```

With the one line of defense compromised, the loser is never actually
interrupted — its `await asyncio.sleep(0.02)` returns normally, its outcome
is recorded as an ordinary success, and this run's graph state is now
durably contaminated with content the race protocol requires be discarded.
The second assertion applies `answer()`'s own evidence predicate,
verbatim, to the real returned node data:

```python
would_be_evidence = [node["result"]["text"] for node in nodes.values()
                     if node["skill"] == "fetch_url" and (node.get("result") or {}).get("text")]
assert "LOSER CONTENT THAT SHOULD NEVER APPEAR" in would_be_evidence
```

This passes — the loser clears the filter cleanly, proving the filter
itself carries no protection.

**One honest correction made while building this test:** the first draft
also asserted the forbidden text appeared in the actual LLM prompt
`answer()` was called with, and that assertion *failed* even with
cancellation defeated. Investigating why revealed a genuine, useful
finding rather than a test bug to paper over: `answer()` takes its evidence
snapshot synchronously the instant it starts running — which happens right
after the winner succeeds, before the loser's 0.02s delay has elapsed,
*regardless* of whether cancellation is compromised. That's a timing
accident, not a defense — it doesn't depend on cancellation working at all,
and a slower winner or a longer-running loser closes the gap trivially. The
test was corrected to assert what's actually, unconditionally true (the
graph-state leak and the filter's lack of a connectivity check) instead of
a claim that only happened to hold by scheduling luck.

### The same attack failing afterward

`test_the_same_attack_fails_against_the_real_shipped_cancellation`: byte-
for-byte identical scenario, no monkeypatch — the real `apply_patch` and
the real `cancel=losers` this feature actually ships with:

```python
assert nodes["fetch_2"]["state"] == "cancelled"
assert nodes["fetch_2"]["result"] is None
would_be_evidence = [...]
assert "LOSER CONTENT THAT SHOULD NEVER APPEAR" not in would_be_evidence
evidence = captured["prompt"].split("Authorized memory evidence:\n", 1)[1]
assert "LOSER CONTENT THAT SHOULD NEVER APPEAR" not in evidence
```

Here the loser is genuinely cancelled — `future.cancel()` interrupts its
`asyncio.sleep(0.02)` well before it returns — so `record_outcome` is never
called for it at all. It fails the evidence filter for the most direct
possible reason: there's no result to pass it. And because cancellation
here is fast and real rather than timing-dependent, the live LLM-prompt
assertion holds too, not just the two graph-state ones.

Both tests re-run five times in a row with no flakiness (`pytest -k
"ATTACK or same_attack"`, 5×). **Full suite: 69/69 passing.**

### What this attack actually establishes

Not "the feature is broken" — the real, shipped code defends correctly, as
the second test shows. What it establishes is *where* the defense actually
lives: entirely in one field of one patch reaching the store, with no
redundant check downstream. That's a legitimate, load-bearing design fact
worth having a regression test for — if a future edit to
`DeterministicPlanner`'s race_fetch branch ever drops `cancel=losers`, or a
refactor of `apply_patch` ever stops honoring it, `test_ATTACK_*` fails
immediately and specifically, instead of the bug surfacing later as a
subtly wrong answer with no obvious cause.

---

## What you submit

> Submit one pull request and one README section inside it. Do not create
> a folder of explanatory reference documents.
>
> The README section contains: the user-visible capability in one
> paragraph, the exact prompt or API request, the graph and ordered event
> trace, the actual final result, the evidence and provider/agent
> assignments, the adversarial failure and fix, the commands that
> reproduce everything from a fresh checkout.
>
> Secrets, .env, raw credentials, personal memory, and unrestricted local
> paths never enter the pull request. Synthetic test identities are
> mandatory.

Everything under `docs/` in this session — this file, `session13_architecture.md`,
`prompt_ui.md` — is exploratory working notes, useful for following *how*
the feature and its proof were built, but explicitly **not** what this
instruction asks to be submitted. The actual deliverable is a single new
subsection added to the repository's existing root `README.md`, under its
own pre-existing "Student contribution" section (`README.md` already
specified this exact seven-point checklist before this session started —
it wasn't invented here).

### Getting a real run instead of a fabricated one

The README's own established norm throughout this project (see
`docs/prompt_ui.md` §7: *"no faked graph state, no fabricated trace"*) is
to drive the real server and capture what actually happened, not write
plausible-looking output by hand. Followed that here:

- The already-running `S13Code` server was started *before* today's
  `runtime.py` changes (`uv run s13code serve`, started 10:44, `runtime.py`
  last modified 12:02) — the same stale-process trap already documented in
  `prompt_ui.md` §3 and §7. Killed and relaunched it so the live demo would
  actually exercise `race_fetch`.
- Needed a genuinely slow, real racer to demonstrate a real mid-flight
  cancellation rather than two near-instant fakes. `httpbin.org/delay/5`
  and `httpstat.us/200?sleep=4000` both failed to connect from this
  environment; `postman-echo.com/delay/4` responded reliably in ~4.3s and
  was used as the deliberately-losing racer against `https://www.python.org`.
- Ran the real prompt against the real server: `run-3e46747a351a` completed
  in **3.16 seconds** — before the 4-second loser could possibly have
  finished — with `fetch_2` genuinely cancelled mid-flight, not merely
  unused. The full ordered event trace, the real answer text (from
  `gemini_1`/`gemini-3.1-flash-lite-preview`), and the real node/evidence
  table now in `README.md` all come directly from that one run's actual
  JSON response — none of it hand-written.
- Every reproduction command written into the README section was then
  independently re-run to confirm it actually works verbatim:
  `pytest tests/test_race_fetch.py -v` (14 passed), `pytest
  s13code/core/live_graph/tests/test_live_graph.py -v` (8 passed), and the
  full suite (69 passed) — not assumed correct because it was typed
  correctly.

### Synthetic identities and secrets

The demo request uses `tenant_id: "course"`, `project_id:
"race-fetch-demo"`, `user_id: "student-01"`, `agent_id: "assistant"` —
synthetic, matching the identities the README's own pre-existing examples
already use, not any real personal identifier. No `.env` contents, API
keys, or absolute paths specific to this machine were written into the
README section; the reproduction commands use `$PWD`-relative paths and a
generic `<this-fork-url>` placeholder for the clone step, consistent with
"unrestricted local paths never enter the pull request."
