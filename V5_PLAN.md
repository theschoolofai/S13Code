# V5 Mixture & Curriculum Plan

## 1. Budget Allocation by Capability Slot

| Capability Slot | Budget Share | Target Benchmarks | Primary Datasets | Justification |
|-----------------|--------------|-------------------|------------------|---------------|
| **Reasoning** | 18% | GSM8K, MATH, HumanEval, Big-Bench Hard | math_proof_v3, logic_puzzle_v2, code_contest_v1 | Core differentiator; 18% balances depth vs over-specialization |
| **Agentic** | 12% | AgentBench, WebArena, ToolBench | tool_use_v1, planning_traces_v2, api_calls_v1 | Essential for V5's agentic capabilities; limited by real tool-use data supply |
| **Long-Context** | 10% | LongBench, NarrativeQA, Multi-doc QA | long_doc_v2, book_summary_v1, legal_docs_v1 | Enables 128K+ context; data quality is the constraint |
| **Instruction Following** | 8% | MT-Bench, AlpacaEval | instruction_v3, user_queries_v2 | Critical for chat; sufficient high-quality supply |
| **Multilingual (Non-Indic)** | 8% | FLORES, XNLI | multilingual_web_v2, translation_pairs_v1 | Covers top 10 non-Indic languages; 8% reflects data availability |
| **Safety & Alignment** | 7% | Safety benchmarks, Toxicity, Bias | safe_alignment_v1, refusal_traces_v1 | Protected floor; 7% is minimal effective dose |
| **Factuality & Knowledge** | 10% | MMLU, TriviaQA, Natural Questions | wikipedia_v3, web_qa_v2, knowledge_graph_v1 | Broad coverage; 10% maintains world knowledge |
| **Creativity & Open-Ended** | 5% | Creative writing, Story generation | stories_v2, poetry_v1, dialogue_v1 | Low priority; synthetic generation will supplement |
| **Indic** | 12% | IndicGLUE, FLORES-indic, IndicSentiment | See Indic split below | Deliberate investment in Indian languages |
| **Anneal Reserve** | 5% | — | — | Held back for final cooldown |
| **Protected Floor** | 25% | — | — | Always-on: Safety + Knowledge + Instruction |

---

## 2. Indic Slot Breakdown

| Tier | Share | Target Languages | Datasets | Gap Strategy |
|------|-------|------------------|----------|--------------|
| **Verified** | 3% | Hindi, Tamil, Telugu, Bengali, Marathi | indic_verified_v1 (human-annotated) | Manual annotation will continue; focus on high-value tasks |
| **Unverified** | 4% | 22 scheduled languages + others | indic_web_v2 (crawled), indic_news_v1 | 4% is upper bound of acceptable quality; filtering is aggressive |
| **Translated** | 3% | All major Indian languages | indic_translated_v1 (from English), indic_parallel_v1 | 3% is constrained by translation quality; will prioritize safety-critical content |
| **Synthetic** | 2% | Low-resource languages | indic_synth_v1 (generated), indic_backtranslation_v1 | 2% is placeholder; will scale only if proxy runs show quality |
| **Total** | **12%** | — | — | 12% reflects real supply; cannot exceed without quality degradation |

**Why 12%?** Real supply from inventory supports 8-10% high-quality data. 12% is achievable only with moderate synthetic generation and repeated high-quality examples. The proxy runs will validate whether 12% is effective or if it dilutes quality.

---

## 3. Curriculum Guardrails

### Protected Always-On Floor
**25% minimum** across:
- Safety & Alignment (7%)
- Factuality & Knowledge (10%)
- Instruction Following (8%)

The selector **cannot** drop below this floor during training.

### Anneal Reserve
**5%** of total budget held back exclusively for the final cooldown phase. This reserve will be drawn from all capability slots proportionally and applied only in the last 5% of training steps.

---

## 4. Difficulty & Reasoning-Length Bands

| Band | Reasoning Steps | Example |
|------|-----------------|---------|
| **Easy** | 1-2 steps | "What is the capital of France?" |
| **Medium** | 3-5 steps | "Solve: 3x + 7 = 22. Show your work." |
| **Hard** | 6-10 steps | "Prove that the square root of 2 is irrational." |
| **Very Hard** | 10+ steps | "Design a multi-agent system for inventory management and explain the failure modes." |

### Reasoning Length Distribution
| Length | Share of Reasoning Slot | Justification |
|--------|-------------------------|---------------|
| Short (1-2) | 20% | Required for quick reasoning tasks |
| Medium (3-5) | 40% | Majority of reasoning data falls here |
| Long (6-10) | 30% | Focus for V5's advanced reasoning |
| Very Long (10+) | 10% | Expensive to generate; proxy runs will guide |

---

## 5. Proxy Experiments

### Proxy Run 1: 1B Scale (Hypothesis Test)

| Parameter | Value |
|-----------|-------|
| **Model Size** | 1B parameters |
| **Objective** | Test the 18% Reasoning allocation |
| **Metrics** | GSM8K (≥35%), MATH (≥15%), HumanEval (≥20%) |
| **Success Criterion** | All metrics exceed baseline by 5% |
| **Refusal Criterion** | If any metric falls below baseline, reduce Reasoning to 15% and re-test |

### Proxy Run 2: 3B Scale (Full Mixture Validation)

| Parameter | Value |
|-----------|-------|
| **Model Size** | 3B parameters |
| **Objective** | Validate full mixture |
| **Metrics** | Average across all target benchmarks |
| **Success Criterion** | Average ≥ baseline + 10% |
| **Refusal Criterion** | If average < baseline + 5%, re-balance by moving 3% from underperforming slots to Reasoning |

### Proxy Run 3: Indic Slot Validation (If Time Permits)

| Parameter | Value |
|-----------|-------|
| **Model Size** | 1B parameters |
| **Objective** | Test 12% Indic allocation |
| **Metrics** | IndicGLUE, FLORES-indic |
| **Success Criterion** | ≥ baseline on all metrics |
| **Refusal Criterion** | Reduce to 8% if metrics degrade vs no-Indic baseline |

**Timeline:** Proxy runs will complete within 3 days. Results will be documented and used to adjust final mixture.

---

## 6. Data Supply & Limitations

| Slot | Required Share | Available Clean Data | Gap | How to Fill |
|------|---------------|---------------------|-----|-------------|
| Reasoning | 18% | 12% | 6% | Repeat high-quality reasoning traces; generate synthetic for coding |
| Agentic | 12% | 8% | 4% | Simulate tool-use traces; generate synthetic planning data |
| Long-Context | 10% | 10% | 0% | Sufficient data available |
| Indic | 12% | 8% | 4% | 3% from synthetic generation, 1% from repeated high-quality data |
| Others | 48% | 48% | 0% | Sufficient data available |
| **Total** | **100%** | **86%** | **14%** | **14% from repeating data (7%) + synthetic (7%)** |

**Risk Assessment:**
- **Reasoning Gap (6%):** Mitigated by repeating high-quality traces and generating synthetic code problems.
- **Indic Gap (4%):** Mitigated by backtranslation and synthetic generation. Proxy runs will validate quality.
- **Agentic Gap (4%):** Mitigated by simulated tool-use traces and planning from existing datasets.

**Worst-Case Contingency:** If any slot shows quality degradation in proxy runs, reduce that slot's share and redistribute to high-performing slots.

---

## 7. Cleaning Strategy & Feedback Loop

### Ongoing Cleaning Targets

1. **Phase 1 (Week 1):** Clean Reasoning data (focus on math and logic)
   - Target: 12% → 15% for proxy run
   
2. **Phase 2 (Week 2):** Clean Indic data (verified and unverified tiers)
   - Target: 8% → 10% for proxy run

3. **Phase 3 (Week 3):** Clean Agentic data (tool-use and planning)
   - Target: 8% → 10% for proxy run

### Feedback Loop

