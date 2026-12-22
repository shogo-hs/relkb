"""記録した結果との突き合わせ。

固定の主張 30 件に固定の問いを流し、返る主張の並びを、記録しておいた並びと比べる。
語の区切り方・順位の付け方・relate の版が変わって結果が動いたら、ここで落ちる。
意図して変えたときは、`RELKB_UPDATE_GOLDEN=1 uv run pytest tests/integration/test_golden_search.py`
で記録を作り直し、差分を目で確かめてからコミットする。
"""

import json
import os
import re
from pathlib import Path

from relkb.adapters.home import KnowledgeBase

from .conftest import CALLER, fact

GOLDEN = Path(__file__).with_name("golden_search.json")


def test_search_results_match_the_recorded_order(kb: KnowledgeBase) -> None:
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    known: set[str] = set()
    for claim in golden["claims"]:
        about = [
            name if name in known else {"name": name, "definition": golden["entities"][name]}
            for name in claim.get("about", [])
        ]
        known.update(claim.get("about", []))
        assert kb.remember(CALLER, fact(claim["text"], kind=claim["kind"], about=about)).ok

    found = {
        query: [int(n) for n in re.findall(r"^c(\d+) \[", kb.search(CALLER, query).text, re.M)]
        for query in golden["queries"]
    }

    if os.environ.get("RELKB_UPDATE_GOLDEN"):
        golden["queries"] = found
        GOLDEN.write_text(json.dumps(golden, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    assert found == golden["queries"]
