"""ツールが共通で使う、入力の読み方・主張を指す id の確かめ方・断った呼び出しの記録（ADR 0005）。"""

import re
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime

from relkb.application.services.replies import Caller, Reply, rejection
from relkb.domain.entities.records import Claim, NewCall, NewCitation
from relkb.domain.services.documents import clean_origin, doc_locator, doc_number
from relkb.domain.services.rules import Problem, Rejected, refuse, shown
from relkb.domain.value_objects.dates import to_date, to_stamp
from relkb.domain.value_objects.names import is_url, normalize_locator, normalize_name
from relkb.i18n import tr
from relkb.ports.outbound.doc_store import DocStore
from relkb.ports.outbound.store import Store

_CLAIM_ID = re.compile(r"c([1-9][0-9]{0,8})")
# 入力の形で断った呼び出しの記録の query に入れる入力（ツールごと）。各ユースケースが記録に入れるものと同じにする
# （search は探した言葉、remember は覚えようとした本文、read_ops は絞る言葉、share_procedure は読むファイル、propose_disposal は理由、ほかは指した id）。
# 並べた入力のうち、先に文字列が渡されているものを入れる（read_doc は claim があればそれ、無ければ doc）
_QUERY_INPUT = {
    "search": ("query",),
    "remember": ("text",),
    "recheck": ("id",),
    "retire": ("id",),
    "history": ("id",),
    "ingest_run": ("source",),
    "read_ops": ("q",),
    "write_procedure": ("run",),
    "decide_procedure": ("id",),
    "share_procedure": ("path",),
    "write_doc": ("title",),
    "read_doc": ("claim", "doc"),
    "edit_doc": ("doc",),
    "fetch_doc": ("url",),
    "propose_disposal": ("reason",),
}


class Reader:
    """入力を読みながら、不備を全部ためる（入力だけで分かる不備は、まとめて返す）。"""

    def __init__(self, today: date) -> None:
        """今日の日付を受け取る。

        Args:
            today: 今日。日付の既定と、未来の日付を断るのに使う。
        """
        self.today = today
        self.problems: list[Problem] = []

    def day(self, value: str | None) -> str:
        """日付をそろえる。

        Args:
            value: 受け取った日付。None なら今日。

        Returns:
            そろえた日付。読めないときは不備をためて今日を返す。
        """
        if value is None:
            return self.today.isoformat()
        try:
            return to_date(value, self.today)
        except ValueError:
            self.problems.append(
                Problem(
                    "bad_date",
                    tr(
                        t"日付は {self.today.isoformat()} の形で、今日までの日にする",
                        t"（受け取った値: {shown(value)}）",
                    ),
                )
            )
            return self.today.isoformat()

    def claim_id(self, value: str) -> int:
        """`c12` の形の id を数にする。

        Args:
            value: 受け取った id。

        Returns:
            id の数。形が違えば不備をためて 0 を返す。
        """
        match = _CLAIM_ID.fullmatch(normalize_name(value))
        if match is None:
            self.problems.append(
                Problem(
                    "bad_value", tr(t"主張の id は c12 の形で渡す（受け取った値: {shown(value)}）")
                )
            )
            return 0
        return int(match[1])

    def citations(self, sources: Sequence[Mapping[str, str]]) -> tuple[NewCitation, ...]:
        """出所を読む。場所は、同じページが別の出所にならない形にそろえる。

        URL は、原文の取得元と同じそろえ方（見えない字と制御文字を落とす）にする。URL でない出所
        （改行を含むコマンドなど）は、前からのそろえ方のまま。

        Args:
            sources: 各要素は {locator, quote, at}。at を省くと今日。

        Returns:
            読んだ出所。
        """
        return tuple(
            NewCitation(
                locator=clean_origin(locator) if is_url(locator) else normalize_locator(locator),
                quote=source.get("quote", ""),
                at=self.day(source.get("at")),
            )
            for source in sources
            for locator in [source.get("locator", "")]
        )

    def check(self) -> None:
        """ためた不備があれば、全部まとめて断る。

        Raises:
            Rejected: 不備が 1 つでもあるとき。
        """
        if self.problems:
            raise Rejected(list(dict.fromkeys(self.problems)))


def successor(store: Store, claim_id: int) -> str:
    """閉じた主張の、今の有効な版を案内する文を作る。

    Args:
        store: 保存先。
        claim_id: 閉じた主張の id。

    Returns:
        案内の文。
    """
    current = store.current_version(claim_id)
    if current is not None:
        return tr(t"今の有効な主張は c{current}")
    if store.lineage(claim_id)[0] == claim_id:
        return tr("置き換え先は無い（やめた主張）")
    return tr(t"置き換えた先も閉じていて、今の有効な主張は無い（history c{claim_id} で経緯を見る）")


def open_claim(store: Store, claim_id: int) -> Claim:
    """有効な主張を、id で読む。

    Args:
        store: 保存先。
        claim_id: 主張の id。

    Returns:
        有効な主張。

    Raises:
        Rejected: その id の主張が無いとき（not_found）と、既に閉じているとき（already_closed）。
    """
    found = store.claims([claim_id])
    if not found:
        raise refuse("not_found", tr(t"c{claim_id} という主張は無い"))
    if found[0].closed_at is not None:
        raise refuse(
            "already_closed", tr(t"c{claim_id} は既に閉じている。{successor(store, claim_id)}")
        )
    return found[0]


def check_docs(docs: DocStore, cites: Sequence[NewCitation]) -> None:
    """文書を指す出所（`doc:d12`）が、どれも今ある文書を指しているかを確かめる。

    取り込み（`relkb import`）には当てない（前からある主張が、消した文書のせいで入らなくなるため）。

    Args:
        docs: 文書の置き場。
        cites: そろえたあとの出所。

    Raises:
        Rejected: 無い文書（本文の無い文書も含む）を指す出所があるとき（not_found）と、取得元が URL の
            原文を指す出所があるとき（bad_value。出所にはその URL を書く）。
    """
    numbers = dict.fromkeys(doc_number(cite.locator) for cite in cites)
    missing = [doc_locator(n) for n in numbers if n is not None and docs.meta(n) is None]
    if missing:
        raise refuse(
            "not_found",
            tr(
                t"{tr('、').join(missing)} という文書は無い。write_doc の返事の番号（doc:d12）を確かめる"
            ),
        )
    # URL から取得した原文は URL を出所に書く（ADR 0025）。doc: で引くと、確かめた日の決まりと
    # 「原文は渡された本文」の印をすり抜ける
    fetched = [
        meta
        for n in numbers
        if n is not None and (meta := docs.meta(n)) is not None and meta.kind == "source"
        if is_url(meta.origin)
    ]
    if fetched:
        raise refuse(
            "bad_value",
            tr(
                t"{tr('、').join(doc_locator(meta.id) for meta in fetched)} は URL から取得した原文。",
                "出所には doc: の番号ではなく、その URL（下に挙げる）を書く",
            ),
            content=[f"{doc_locator(meta.id)}: {meta.origin}" for meta in fetched],
        )


def record_rejection(store: Store, call: Callable[[str], NewCall], rejected: Rejected) -> Reply:
    """断った呼び出しを記録して、拒否の返事を作る。

    Args:
        store: 保存先。
        call: 結果（outcome）を渡すと、この呼び出しの記録を作る関数。
        rejected: 断る理由。

    Returns:
        拒否の返事。
    """
    store.log_call(call(",".join(rejected.reasons)), [])
    return rejection(rejected)


def record_bad_input(
    store: Store,
    caller: Caller,
    tool: str,
    arguments: Mapping[str, object],
    rejected: Rejected,
    now: datetime,
) -> Reply:
    """入力の形（型・名前・必須の欠け）で断った呼び出しを記録して、拒否の返事を作る。

    ユースケースに渡る前に入口で断った呼び出しも、ユースケースが断ったときと同じ形で記録に残す。

    Args:
        store: 保存先。
        caller: 呼んだ相手。
        tool: ツールの名前。
        arguments: 受け取った入力（形を確かめる前のもの）。
        rejected: 断る理由。
        now: 今の日時。

    Returns:
        拒否の返事。記録の query は、ツールが記録に入れる入力のうち、先に並べた文字列の値（無ければ None）。
    """
    values = [arguments.get(name) for name in _QUERY_INPUT[tool]]
    query = next((value for value in values if isinstance(value, str)), None)

    def call(outcome: str) -> NewCall:
        return NewCall(caller.client, tool, to_stamp(now), query, outcome)

    return record_rejection(store, call, rejected)


def record_read(store: Store, caller: Caller, uri: str, outcome: str, now: datetime) -> None:
    """スキル（MCP の resources）の読み出しを、ツールの呼び出しと同じ記録に残す。

    配っていない場所を読もうとして読めなかったものも残す。

    どのエージェントがどの版のスキルを読んでからツールを呼んだかを、あとで呼び出しと並べて数えるため
    （ADR 0028）。ツールの欄は `read_resource`、問いの欄は読んだ場所。

    Args:
        store: 保存先。
        caller: 読んだ相手。
        uri: 読んだ場所。読めたときは、中身の版（`@sha256:` と先頭 12 桁）を後ろに付けたもの。
        outcome: `ok` か、読めなかった理由の名前（`not_found`）。
        now: 今の日時。
    """
    store.log_call(NewCall(caller.client, "read_resource", to_stamp(now), uri, outcome), [])
