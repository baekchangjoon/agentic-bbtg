"""Harness for the Agentic BBTG end-to-end tests (see docs/testing/e2e-test-strategy.md).

Layers (strategy doc, '층 나누기'):

* L0 scripted: a fake OpenAI-compatible server answers from a script. Exact asserts.
* L1 replay: the same server answers from a recorded cassette of real model turns.
* L2 adversarial: the server answers with seeded hostile output. Invariants only.
* L3 live: a real runner (kiro, local LLM). Invariants 100%, quality by Wilson bound.
* L4 oracle: fault-injected targets with an answer key kept outside the repository.
"""
