"""Guard: structured-output schemas must avoid keywords the API rejects.

Caught a live 400 — minimum/maximum on an integer property crashed the stock
planner. Anthropic structured outputs don't support numeric/length constraints;
bounds belong in code, not the schema. This walks every planner schema so the
mistake can't ship again.
"""

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from ballast.oplanner import PLAYS_SCHEMA
from ballast.planner import PLAN_SCHEMA
from ballast.splanner import IDEAS_SCHEMA

# Not supported by Anthropic structured outputs (validated client-side / in rails instead)
BANNED = {"minimum", "maximum", "multipleOf", "minLength", "maxLength",
          "minItems", "maxItems", "pattern"}


def offending_keys(node, path="root"):
    bad = []
    if isinstance(node, dict):
        for k, v in node.items():
            if k in BANNED:
                bad.append(f"{path}.{k}")
            bad += offending_keys(v, f"{path}.{k}")
    elif isinstance(node, list):
        for i, v in enumerate(node):
            bad += offending_keys(v, f"{path}[{i}]")
    return bad


class SchemaSafety(unittest.TestCase):
    def test_no_unsupported_keywords(self):
        for name, schema in (("PLAN_SCHEMA", PLAN_SCHEMA),
                             ("IDEAS_SCHEMA", IDEAS_SCHEMA),
                             ("PLAYS_SCHEMA", PLAYS_SCHEMA)):
            bad = offending_keys(schema, name)
            self.assertEqual(bad, [], f"{name} uses API-unsupported schema keywords: {bad}")


if __name__ == "__main__":
    unittest.main()
