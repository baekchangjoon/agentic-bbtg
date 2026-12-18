"""Read a runner prompt back into (schema name, instructions, inputs).

Both prompt builders in the package (``runners/local_http.py`` and
``runners/acp.py``) write ``<instructions>\\n\\nInputs (JSON):\\n<json>`` and embed
the answer schema, whose ``$id`` is ``urn:agentic-bbtg:schema:<name>``. The fake
model server and the ACP tap use this to route and to key cassettes. If the
prompt format changes, change it here only.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass

INPUTS_MARK = "\n\nInputs (JSON):\n"
_SCHEMA_ID = re.compile(r"urn:agentic-bbtg:schema:([a-z0-9-]+)")
_RETRY_MARK = "\n\nYour previous answer was rejected."

# Values that differ between two runs of the same scenario and must not change
# the cassette key: temp paths, timestamps, run ids, durations.
_VOLATILE = (
    (re.compile(r"/(?:tmp|private/var|var/folders)/[^\s\"']*"), "<TMP>"),
    (re.compile(r"\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?"), "<TS>"),
    (re.compile(r"\be2e-[0-9a-f]{8,}\b"), "<RUN>"),
)


class PromptFormatError(ValueError):
    pass


@dataclass(frozen=True)
class ParsedPrompt:
    schema_name: str
    instructions: str
    inputs: object
    # 1 for a first ask, 2 for a retry. ask_json builds every retry from the
    # original request plus one rejection note that quotes the previous answer, so
    # retries are told apart by that quote (in the key), not by a counter.
    attempt: int

    @property
    def is_retry(self) -> bool:
        return self.attempt > 1

    def _material(self, instructions: str) -> str:
        material = json.dumps({
            "schema": self.schema_name,
            "instructions": scrub(instructions),
            "inputs": json.loads(scrub(json.dumps(self.inputs, sort_keys=True,
                                                  ensure_ascii=False))),
        }, sort_keys=True, ensure_ascii=False)
        return "sha256:" + hashlib.sha256(material.encode("utf-8")).hexdigest()

    def key(self) -> str:
        """Stable cassette key: schema, normalised instructions (with any rejection
        note and the quoted previous answer), normalised inputs."""
        return self._material(self.instructions)

    def base_key(self) -> str:
        """The question without any rejection note: same for a first ask and its retries."""
        return self._material(self.instructions.split(_RETRY_MARK, 1)[0])


def scrub(text: str) -> str:
    for pattern, repl in _VOLATILE:
        text = pattern.sub(repl, text)
    return text


def parse(prompt_text: str, system_text: str = "") -> ParsedPrompt:
    m = _SCHEMA_ID.search(system_text) or _SCHEMA_ID.search(prompt_text)
    if not m:
        raise PromptFormatError("no urn:agentic-bbtg:schema id in the prompt")
    head, sep, rest = prompt_text.partition(INPUTS_MARK)
    if not sep:
        raise PromptFormatError("no 'Inputs (JSON):' block in the prompt")
    try:
        inputs, _ = json.JSONDecoder().raw_decode(rest)
    except ValueError as exc:
        raise PromptFormatError(f"inputs are not JSON: {exc}") from None
    return ParsedPrompt(m.group(1), head, inputs, 1 + head.count(_RETRY_MARK))
