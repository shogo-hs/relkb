from typing import Any, cast

from relkb.application.services.quotes import Texts, stray_in_originals

URL = "https://example.com/a"
OTHER = "https://example.com/b"


class _Docs:
    """URL ごとに新しい順の原文の番号と本文を持つ置き場。読んだ本文の番号を覚える。"""

    def __init__(self, origins: dict[str, list[int]], bodies: dict[int, str | None]) -> None:
        self.origins = origins
        self.bodies = bodies
        self.read: list[int] = []

    def by_origin(self, origin: str) -> list[int]:
        return self.origins.get(origin, [])

    def body(self, number: int) -> str | None:
        self.read.append(number)
        return self.bodies[number]

    def meta(self, number: int) -> None:
        return None


def _strays(docs: _Docs, text: str, locators: list[str]) -> tuple[list[str], list[str]]:
    return stray_in_originals(Texts(cast(Any, docs)), text, locators)


def test_older_originals_are_read_only_when_the_newest_lacks_a_number() -> None:
    docs = _Docs({URL: [2, 1]}, {2: "上限は 12,800 円", 1: "上限は 30 万円"})

    assert _strays(docs, "上限は 12,800 円", [URL]) == ([], [])
    assert docs.read == [2]


def test_numbers_are_split_by_where_they_are_found_in_text_order() -> None:
    docs = _Docs({URL: [2, 1]}, {2: "最大 50 万円", 1: "最大 30 万円で 2.5 倍"})

    found = _strays(docs, "2.5 倍・50 万円・30 万円・75 件", [URL])

    assert found == (["75"], ["2.5", "30万"])


def test_nothing_is_said_when_any_newest_original_is_unreadable() -> None:
    # OTHER の最新が読めない。75 件はそこにあったかもしれず、30 万円も旧版にしか無いとは言えない
    docs = _Docs({URL: [3, 1], OTHER: [2]}, {3: "上限は 12,800 円", 1: "最大 30 万円", 2: None})

    assert _strays(docs, "12,800 円と 30 万円と 75 件", [URL, OTHER]) == ([], [])


def test_older_originals_of_every_url_are_checked() -> None:
    # 30 万円は 1 つ目の URL の旧版にだけある。2 つ目の URL の旧版で上書きしない
    docs = _Docs(
        {URL: [4, 3], OTHER: [2, 1]},
        {4: "上限は 12,800 円", 3: "最大 30 万円", 2: "手数料は 0 円", 1: "手数料は 50 円"},
    )

    assert _strays(docs, "12,800 円と 30 万円", [URL, OTHER]) == ([], ["30万"])
