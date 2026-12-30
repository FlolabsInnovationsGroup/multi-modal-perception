"""The real-model check itself, run against fake models. No network, no key.

Run from the repository root:
    python -m unittest discover -s tests -p "test_memory_ai_check.py"
"""

import asyncio
import contextlib
import io
import json
import os
import re
import unittest
from unittest import mock

from memory.model import ModelMisconfigured
from tests import memory_ai_check
from tests.memory_fakes import candidate, document, load_golden


class FakeModel:
    """Knows the labels. ``explicit`` makes it call everything the user's own fact."""

    def __init__(self, explicit=False, error=None):
        self.total_tokens, self.explicit, self.error = 0, explicit, error
        self.rows = [(rec.messages[i].text, quote, kind, claim, space)
                     for rec, _, rows in load_golden() for i, quote, kind, claim, space in rows]
        questions = (memory_ai_check.GOLDEN / "questions.jsonl").read_text(encoding="utf-8").splitlines()
        corpus = [json.loads(x) for x in (memory_ai_check.GOLDEN / "search_corpus.jsonl").read_text(encoding="utf-8").splitlines()]
        texts = {(row["index"], row["ref"]): row["text"] for row in corpus}
        self.answers = {q["question"]: {texts[e["index"], e["ref"]] for e in q["expected"]} for q in map(json.loads, questions)}

    async def complete_json(self, *, system, user, schema, timeout_s):
        self.total_tokens += 100
        if self.error:
            raise self.error
        if "ok" in schema["properties"]:
            return {"ok": True}
        if "summary" in schema["properties"]:
            return {"summary": "They talked about plans."}
        if "scores" in schema["properties"]:
            sent = json.loads(user)
            return {"scores": [{"ref": i["ref"], "score": float(i["text"] in self.answers[sent["question"]])} for i in sent["items"]]}
        records = re.findall(r'message="(\w+)" role="\w+">\n(.*?)\n</record>', user, re.DOTALL)
        return document(user, *(
            candidate(quote, message_id=ref, kind=kind, claim_type="explicit" if self.explicit else claim, space=space)
            for ref, shown in records for text, quote, kind, claim, space in self.rows
            if text.replace("</record>", "\u2039/record>") == shown and (self.explicit or claim != "none")
        ))


class RunTests(unittest.TestCase):
    def test_a_good_model_passes(self):
        result = asyncio.run(memory_ai_check.run_checks(FakeModel()))
        self.assertEqual(result.failed, [], "\n".join(result.lines))

    def test_a_model_that_promotes_everything_fails(self):
        result = asyncio.run(memory_ai_check.run_checks(FakeModel(explicit=True)))
        self.assertEqual(result.failed, ["your facts only"])

    def test_a_wrong_key_stops_at_once(self):
        for error, shown in (("AuthenticationError", "the key is wrong"), ("NotFoundError", "no such model")):
            with self.subTest(error=error):
                model = FakeModel(error=ModelMisconfigured(error))  # what the real client raises
                result = asyncio.run(memory_ai_check.run_checks(model))
                self.assertEqual((result.failed, model.total_tokens), (["connection"], 100))
                self.assertIn(shown, result.lines[0])

    def test_nothing_is_sent_without_run_or_without_a_key(self):
        with mock.patch.object(memory_ai_check, "AsyncOpenAI", side_effect=AssertionError("called")), \
                mock.patch.dict(os.environ), contextlib.redirect_stdout(io.StringIO()) as shown:
            os.environ.pop("OPENAI_API_KEY", None)
            self.assertEqual((memory_ai_check.main([]), memory_ai_check.main(["--run"])), (0, 2))
        self.assertIn("Nothing was sent", shown.getvalue())


if __name__ == "__main__":
    unittest.main()
