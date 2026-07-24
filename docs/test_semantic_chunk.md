# Testing Rohan's semantic chunking V2 — Steps 1 and 2

**Code under test:** [`s13code/core/memory/chunking.py`](../s13code/core/memory/chunking.py)
**Test file:** [`tests/test_chunking_word_budget_and_ollama_call.py`](../tests/test_chunking_word_budget_and_ollama_call.py)
**Related, pre-existing test file:** [`tests/test_rohan_semantic_chunking.py`](../tests/test_rohan_semantic_chunking.py)
**Background:** [`docs/session13_architecture.md`](session13_architecture.md), §3

## Why a second test file instead of extending the first one

`test_rohan_semantic_chunking.py` already existed and already covered the
algorithm's **Step 2** boundary decision well: it verifies that an exact
verbatim suffix is accepted and rolled into the next block, that a
paraphrased/truncated "suffix" is rejected and the block kept whole, that a
repeated phrase resolves to its *final* occurrence (the `rfind`-not-`find`
case), and that a segmenter exception falls back safely instead of crashing.
All four of those tests use hand-written fake `TopicSegmenter`s — none of
them exercise the real `OllamaTopicSegmenter` class, and none of them touch
**Step 1** (the 512-word budget, or the structural-boundary protection
around it) at all.

Rather than duplicate the existing four tests, this new file fills exactly
the gap: Step 1 end to end, and Step 2 against the *real* Ollama request
path rather than a fake standing in for it.

## What Step 1 actually needs verifying

The algorithm's first step is "take up to 512 words from the original
Markdown, preserving its exact bytes, without cutting through an open code
fence, a Markdown table, or a heading." That sentence makes three separate
claims, and each has its own test:

| Claim | Test |
|---|---|
| 512 is a cap, not a target — a block with no found boundary is capped at exactly 512 words, and the remainder rolls forward | `test_block_budget_caps_at_512_words_when_no_boundary_is_found` |
| A boundary found *before* the cap shortens the chunk to wherever the topic actually changes, not to 512 | `test_boundary_found_before_the_budget_shortens_the_first_chunk` |
| No boundary at all, under budget, keeps the whole block as one chunk | `test_no_boundary_under_budget_keeps_the_whole_block_as_one_chunk` |
| The budget yields to an open heading | `test_structural_end_backs_up_before_an_open_heading` |
| The budget yields to an open code fence | `test_structural_end_backs_up_before_an_unclosed_code_fence` |
| The budget yields to an open table row | `test_structural_end_backs_up_before_an_open_table_row` |
| Plain prose with nothing structural is a no-op (control case) | `test_structural_end_is_a_no_op_when_the_cut_lands_on_plain_prose` |

The three structural tests call `_structural_end()` directly rather than
going through the full `semantic_chunks()` pipeline, because that is the
one function actually responsible for this decision
(`chunking.py:128-151`) — testing it directly pins down its behavior
precisely instead of inferring it from a longer pipeline's output.

### A real surprise while writing the table test

The natural way to test "an open table row" is a source string that ends
right after the table's last row. That case was tried first and **failed
to trigger the pull-back at all.** The reason, found by reading
`_structural_end()` closely: it looks at the *current line* at the cut
point via `source.rfind("\n", start, nominal_end) + 1`. If the source ends
immediately after a trailing newline, the "current line" at that position
is an *empty string*, which does not start with `"|"` — so the table branch
never fires. The fix was to end the source **mid-row**, with no trailing
newline, so the cut point actually lands inside table content rather than
just past it:

```python
# Does NOT trigger the table pull-back — cut point lands on an empty line
"intro text before table\n| a | b |\n| - | - |\n| 1 | 2 |\n"

# Does trigger it — cut point lands mid-row
"intro text before table\n| a | b |\n| - | - |\n| 1 | 2 |"
```

Every assertion in the final test file was run against the real functions
first, interactively, before being written down — this table case is the
one place that empirical check caught a wrong assumption before it became a
wrong test.

## What Step 2 needed that the existing tests didn't cover

The existing suite proves the no-hallucination fence works *given* a
`second_topic()` return value. It never proves that the real
`OllamaTopicSegmenter` actually sends the request the design claims it
does. Two tests close that gap by monkeypatching `urlopen` inside the
`chunking` module and inspecting the real `Request` object the real class
builds:

- `test_ollama_segmenter_asks_at_temperature_zero_for_the_configured_model`
  — confirms the outgoing JSON body has `"temperature": 0`, `"stream":
  false`, the configured model name, and hits `POST /api/chat`.
- `test_ollama_segmenter_release_asks_to_unload_the_model` — confirms
  `release()` sends `"keep_alive": 0` to `POST /api/generate`, which is the
  mechanism that keeps a large chunking model from starving a larger answer
  model of RAM on a single machine.

Both tests patch `chunking.urlopen` (the name imported into that module's
namespace), not `urllib.request.urlopen` globally — patching the wrong
target is a common way to write a mock test that silently exercises nothing.

## Running it

```bash
python -m pytest tests/test_chunking_word_budget_and_ollama_call.py -v
```

No Ollama instance, no embedder, and no network access are required —
every test either calls pure functions (`_structural_end`,
`semantic_chunks` with a hand-written fake segmenter and
`DeterministicEmbedder`) or monkeypatches the one network call
(`urlopen`) before it would otherwise reach out. Confirmed passing
alongside the full existing suite:

```
tests/test_chunking_word_budget_and_ollama_call.py .........  [9 passed]
tests/test_rohan_semantic_chunking.py ....                    [4 passed]
...
30 passed in 4.13s   (full repo test suite)
```

## Debug mode: printing the values behind every assertion

A follow-up request was to run this file "in debug mode" and modify it so
assertions print what they're actually checking, rather than only reporting
pass/fail. Every test in the file now has a `print()` immediately before its
assertions, showing the computed value next to what it's expected to equal
— e.g.:

```python
chunk_word_counts = [len(chunk.text.split()) for chunk in chunks]
print(f"\n[budget-cap] chunk word counts = {chunk_word_counts} (expected [512, 188])")
assert len(chunks[0].text.split()) == 512
```

"Debug mode" here means pytest's own verbose/output-visible flags, not an
interactive breakpoint debugger — `-s` disables pytest's default stdout
capture (without it, prints are swallowed on a pass and only shown on
failure) and `-v` names each test individually:

```bash
python -m pytest tests/test_chunking_word_budget_and_ollama_call.py -v -s --tb=long
```

All 9 tests still pass with this instrumentation added, and the prints
surfaced a couple of values worth knowing that a bare pass/fail would have
hidden:

- The early-boundary test's block is **201** words, not the 200 you'd
  mentally compute from `150 + 50` — the literal `"BOUNDARY"` marker token
  is itself one more word, visible directly in the printed count.
- `chunk1.text[:20]` for that same test prints as
  `'BOUNDARY topicB0 top'`, confirming the rollover text starts exactly at
  the marker with nothing lost or duplicated at the seam.
- The three structural-boundary tests print exactly what's kept in the
  current block versus deferred to the next one — e.g. the fence test
  shows `'intro text before fence\n'` kept and
  `` '```python\ncode line '... `` deferred — making the pull-back visible
  as actual text rather than only an equality assertion.

The file's own docstring now carries the `-v -s` invocation too, so
re-running it later reproduces the same printed trace without having to
rediscover the right flags.
