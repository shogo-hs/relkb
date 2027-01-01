"""文書を置く・読む（ADR 0024）。文書は主張の出所（`doc:d12`）からたどり、一覧や検索の口は持たない。"""

from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from itertools import chain, islice

from relkb.application.services.checks import Reader, record_rejection
from relkb.application.services.quotes import Texts, newest_quotes
from relkb.application.services.replies import (
    Caller,
    Clock,
    Reply,
    flat,
    headline,
    local_now,
    newest_first,
    wrap,
)
from relkb.domain.entities.documents import DOC_KINDS, DocMeta
from relkb.domain.entities.records import Claim, NewCall
from relkb.domain.services.documents import (
    MAX_BODY_BYTES,
    MAX_TITLE,
    alike,
    body_lines,
    clean_line,
    clean_origin,
    doc_locator,
    doc_number,
    doc_problems,
    is_repeated,
    locate,
    locate_all,
    parse_doc_id,
    quote_in,
    unify_newlines,
)
from relkb.domain.services.rules import MAX_LOCATOR, MAX_QUERY, Problem, Rejected, refuse, shown
from relkb.domain.value_objects.dates import to_stamp
from relkb.domain.value_objects.names import is_url
from relkb.i18n import tr
from relkb.ports.outbound.doc_store import DocStore
from relkb.ports.outbound.page_fetcher import FetchError, FetchFailure, Page, PageFetcher
from relkb.ports.outbound.publisher import Publisher
from relkb.ports.outbound.store import Store

# 上限はどれも仮の値。使って決める
MAX_REPLY = 10_000  # 1 回の返事の字数
DEFAULT_LINES = 200  # from_line から返す行数
AROUND = 20  # find で当たった行の前後に付ける行数
MAX_HITS = 5  # find で返す当たりの数
LONG_LINE = 2_000  # これより長い 1 行は切り出して返す（頭から順に読むときは、枠に入る所まで返す）
EDIT_AROUND = 3  # edit_doc の返事に出す、直した箇所の前後の行数
PREVIEW_LINES = 10  # fetch_doc の返事に出す、中身の先頭の行数
PREVIEW_CHARS = 1_000  # その字数の上限
# 囲みの後ろに付ける続きの案内の分。案内は 3 行までで、find の言葉は 100 字に切って入れる
_FOOTER_ROOM = 300
# 切り出した行に付ける、行番号・…・続きの位置の分
_CUT_ROOM = 120


class WriteDoc:
    """「文書を作る」のユースケース。"""

    def __init__(
        self, store: Store, docs: DocStore, publisher: Publisher, clock: Clock = local_now
    ) -> None:
        """使う保存先（呼び出しの記録）・文書の置き場・書き出し先を受け取る。

        Args:
            store: 主張の保存先。呼び出しを記録する。
            docs: 文書の置き場。
            publisher: テキストの書き出し先。まとめを写す。
            clock: 今の日時を返す関数。
        """
        self._store = store
        self._docs = docs
        self._publisher = publisher
        self._clock = clock

    def __call__(self, caller: Caller, title: str, body: str, origin: str | None = None) -> Reply:
        """文書を新しい番号で置く。origin を省くとまとめ、渡すと原文（エージェントが本文を渡したもの）。

        Args:
            caller: 呼んだ相手。
            title: 題（表示できない字は落とす）。
            body: 本文。
            origin: 原文の取得元（何の資料か）。URL の形は断る。

        Returns:
            番号（`doc:d12`）と行数。断るときは、理由の名前と直し方。
        """
        stamp = to_stamp(self._clock())

        def call(outcome: str) -> NewCall:
            return NewCall(caller.client, "write_doc", stamp, title, outcome)

        name = clean_line(title)
        where = None if origin is None else clean_origin(origin)
        body = unify_newlines(body)
        try:
            problems = doc_problems(name, body, where)
            if problems:
                raise Rejected(problems)
            meta = _create(
                self._docs,
                kind="note" if where is None else "source",
                title=name,
                origin=where or "",
                via="" if where is None else "given",
                at=stamp,
                body=body,
            )
        except Rejected as rejected:
            return record_rejection(self._store, call, rejected)
        self._store.log_call(call("ok"), [])
        warning = None
        text = self._docs.file_text(meta.id)
        if meta.kind == "note" and text is not None:
            warning = self._publisher.publish_docs({meta.id: text}, f"write_doc d{meta.id}")
        locator = doc_locator(meta.id)
        lines = [
            tr(
                t"{locator} を置いた（{tr(DOC_KINDS[meta.kind])}・{len(body_lines(body))} 行",
                t"{tr(t'・版 {meta.rev}') if meta.kind == 'note' else ''}）。",
                t"主張の出所に書くときは {locator}。文書を探す口は無いので、主張の出所にするまで、",
                "ほかのセッションからは見つからない",
            ),
            *wrap(_head(meta)),
        ]
        return Reply(ok=True, text="\n".join(lines + ([warning] if warning else [])))


class ReadDoc:
    """「文書の一部を読む」のユースケース。"""

    def __init__(self, store: Store, docs: DocStore, clock: Clock = local_now) -> None:
        """使う保存先（呼び出しの記録）と文書の置き場を受け取る。

        Args:
            store: 主張の保存先。呼び出しを記録する。
            docs: 文書の置き場。
            clock: 今の日時を返す関数。
        """
        self._store = store
        self._docs = docs
        self._clock = clock

    def __call__(
        self,
        caller: Caller,
        doc: str | None = None,
        find: str | None = None,
        from_line: int | None = None,
        claim: str | None = None,
        from_char: int | None = None,
    ) -> Reply:
        """文書の一部を返す。claim があればその主張の引用の前後、find があれば当たる行の前後、無ければ from_line から。

        Args:
            caller: 呼んだ相手。
            doc: `doc:d12`・`d12`・原文の URL（最も新しい原文）・取得元の文字列。claim と一緒には渡さない。
            find: 探す文字列。当たる所を 5 か所まで、前後 20 行ずつと返す。全部で上限を超えるなら、前後の行を減らす。
                from_line か from_char も渡されたら、そこから先だけを探して返す。
            from_line: 読み始める行（1 から）。省くと 1。
            claim: 主張の id（`c40`）。その主張が文書と URL に付けた引用ごとに、最初に当たる行の前後 20 行ずつを 5 か所まで返す。
                上限を超えるときの減らし方は find と同じ。
            from_char: from_line の行の何字目から読むか（1 から）。省くと 1。

        Returns:
            先頭に番号・題・種類・取得元・入り方・行数・日時を書き、続けて行番号つきの本文。
            全部で 10,000 字まで。続きがあれば、次に渡す位置を書く。断るときは、理由の名前と直し方。
        """
        now = self._clock()
        stamp = to_stamp(now)
        returned: list[int] = []

        def call(outcome: str) -> NewCall:
            return NewCall(caller.client, "read_doc", stamp, claim or doc, outcome)

        try:
            _check_inputs(doc, find, from_line, claim, from_char)
            if claim is not None:
                reader = Reader(now.date())
                number = reader.claim_id(claim)
                reader.check()
                found = self._store.claims([number])
                if not found:
                    raise refuse("not_found", tr(t"c{number} という主張は無い"))
                returned.append(number)
            else:
                meta = _find(self._docs, doc or "")
                body = self._docs.body(meta.id)
                if body is None:
                    raise refuse("not_found", _no_body(meta.id))
                lines = body_lines(body)
                since = _position(lines, from_line or 1, from_char or 1)
        except Rejected as rejected:
            return record_rejection(self._store, call, rejected)
        self._store.log_call(call("ok"), returned)
        if claim is not None:
            inside, footer = self._by_claim(found[0])
            return Reply(ok=True, text="\n".join([*wrap(inside), *footer]))
        head = _head(meta, len(lines))
        # 囲みの 3 行と改行の分も、上限から引く
        budget = MAX_REPLY - len("\n".join(wrap(head))) - _FOOTER_ROOM
        if find is None:
            inside, footer = _from(lines, since, budget)
        else:
            given = from_line is not None or from_char is not None
            inside, footer = _found(lines, find, budget, since if given else None)
        return Reply(ok=True, text="\n".join([*wrap([*head, *inside]), *footer]))

    def _by_claim(self, claim: Claim) -> tuple[list[str], list[str]]:
        """主張の引用のそれぞれについて、当たる行の前後を返す。

        Args:
            claim: 主張。

        Returns:
            囲みの中に入れる行（主張の 1 行と、引用ごとの見出しと本文）と、囲みの後ろに付ける案内。
        """
        locators = self._store.locators([cite.source for cite in claim.cites])
        texts = Texts(self._docs)
        # 再確認で同じ引用が何度も付くので、出所と引用の組で 1 つにまとめる（新しい順）
        places = list(
            dict.fromkeys((locators[c.source], c.quote) for c in newest_first(claim.cites))
        )
        rows = [(0, headline(claim))]
        for locator, quote in places[:MAX_HITS]:
            rows += _place(texts, locator, quote)
        budget = MAX_REPLY - _FOOTER_ROOM - 200
        around = _widest(rows, budget)
        inside: list[str] = []
        footer = []
        if len(places) > MAX_HITS:
            footer.append(
                tr(
                    t"引用は {len(places)} か所あり、新しい {MAX_HITS} か所までを返した",
                    t"（ほかは history c{claim.id} で読む）",
                )
            )
        footer += _narrowed(rows, around)
        for line in (line for distance, line in rows if distance <= around):
            if not _fits(inside, line, budget):
                footer.append(
                    tr(
                        "返事の上限で、ここから先を省いた。read_doc に文書の番号と find を渡して読む"
                    )
                )
                return inside, footer
            inside.append(line)
        return inside, footer


class EditDoc:
    """「まとめの一部を書き換える」のユースケース。"""

    def __init__(
        self, store: Store, docs: DocStore, publisher: Publisher, clock: Clock = local_now
    ) -> None:
        """使う保存先（呼び出しの記録と、引用が外れた主張）・文書の置き場・書き出し先を受け取る。

        Args:
            store: 主張の保存先。
            docs: 文書の置き場。
            publisher: テキストの書き出し先。書き換えたまとめを写す。
            clock: 今の日時を返す関数。
        """
        self._store = store
        self._docs = docs
        self._publisher = publisher
        self._clock = clock

    def __call__(
        self,
        caller: Caller,
        doc: str,
        new: str,
        old: str | None = None,
        append: bool = False,
        rev: int | None = None,
    ) -> Reply:
        """まとめの old を new に替えるか、末尾に new を足す。原文は書き換えない。

        old を替えるときは、読んだときの版（rev）が今の版と同じときだけ替える（読んでから直すことを守らせ、
        同じ文書をほかのエージェントが先に直していたら、読み直させる）。行の区切りは LF にそろえてから扱う。

        Args:
            caller: 呼んだ相手。
            doc: `doc:d12`・`d12`・取得元の文字列。
            new: 替えたあとの文字列か、末尾に足す文字列。
            old: 替える文字列。今の本文にちょうど 1 か所あること。append とは一緒に渡さない。
            append: 真なら new を末尾に足す（本文が改行で終わっていなければ、改行を挟む）。
            rev: read_doc で読んだ版。old を渡すときは必須。append では省ける（渡せば確かめる）。

        Returns:
            新しい版、直した箇所の前後の行（10,000 字まで）と、この書き換えで引用が外れた有効な主張の番号。
            断るときは、理由の名前と直し方。
        """
        stamp = to_stamp(self._clock())

        def call(outcome: str) -> NewCall:
            return NewCall(caller.client, "edit_doc", stamp, doc, outcome)

        new = unify_newlines(new)
        old = None if old is None else unify_newlines(old)
        try:
            _check_edit(doc, new, old, append, rev)
            meta = _find(self._docs, doc)
            if meta.kind != "note":
                raise refuse(
                    "immutable",
                    tr(
                        t"{doc_locator(meta.id)} は原文なので書き換えない。書き換えられるのはまとめだけ"
                    ),
                )
            body = self._docs.body(meta.id)
            if body is None:
                raise refuse("not_found", _no_body(meta.id))
            _check_rev(meta, rev)
            changed, start = _edited(meta.id, body, new, old)
            _check_size(changed)
            edited = replace(meta, updated_at=stamp, rev=meta.rev + 1)
            _replace(self._docs, edited, changed)
        except Rejected as rejected:
            return record_rejection(self._store, call, rejected)
        self._store.log_call(call("ok"), [])
        lines = body_lines(changed)
        first = changed[:start].count("\n")
        last = first + new.removesuffix("\n").count("\n")
        at = start - changed.rfind("\n", 0, start) - 1
        span = (at, at + len(new.removesuffix("\n")))
        head = tr(
            t"{doc_locator(meta.id)} を書き換えた（版 {edited.rev}。",
            t"{first + 1}〜{last + 1} 行目。全 {len(lines)} 行）",
        )
        broken = _broken(self._store, doc_locator(meta.id), body, changed, tr("この書き換え"))
        # 囲みの 3 行と、書き出しに失敗したときの 1 行の分も、上限から引く
        budget = MAX_REPLY - len(head) - len(broken) - _FOOTER_ROOM - 200
        reply = [head, *wrap(_excerpt(lines, first, last, span, budget)), broken]
        text = self._docs.file_text(meta.id)
        warning = (
            None
            if text is None
            else self._publisher.publish_docs({meta.id: text}, f"edit_doc d{meta.id}")
        )
        return Reply(ok=True, text="\n".join(reply + ([warning] if warning else [])))


# サーバーが自分で取った原文の入り方（given はエージェントが本文を渡した）
FETCHED = ("direct", "reader")
# 読めない形式のときに、部品の理由の文のあとに足す案内
_READER_HINT = "。変換サービス（RELKB_READER_URL）を設定していなければ、設定すると取れることがある"


@dataclass(frozen=True)
class Fetching:
    """取りに行く前に決めたこと。fetch_doc の 3 つの段（start・fetch・finish）で持ち回る。"""

    caller: Caller
    # 取りに行く URL（渡された値から、見えない字と制御文字を落としたもの）
    url: str
    # 原文の取得元（渡された URL をそろえたもの。リダイレクトの先ではない）
    origin: str
    # エージェントが渡した本文（行を LF にそろえたもの）。渡されなければ None
    given: str | None


class FetchDoc:
    """「URL のページをサーバーが取得して原文として置く」のユースケース（ADR 0026）。

    保存先と文書の置き場に触る start と finish は、保存先を開いたスレッドで呼ぶ。ページを取る fetch は
    共有の状態に触らないので、別のスレッドで呼んでよい（その間もほかの呼び出しが進む）。
    """

    def __init__(
        self, store: Store, docs: DocStore, fetcher: PageFetcher, clock: Clock = local_now
    ) -> None:
        """使う保存先（呼び出しの記録と、引用が外れた主張）・文書の置き場・ページの取り方を受け取る。

        Args:
            store: 主張の保存先。
            docs: 文書の置き場。
            fetcher: ページの取り方。
            clock: 今の日時を返す関数。
        """
        self._store = store
        self._docs = docs
        self._fetcher = fetcher
        self._clock = clock

    def start(
        self, caller: Caller, url: str, refresh: bool = False, given: str | None = None
    ) -> Reply | Fetching:
        """入力を確かめ、その URL の原文が既にあるかを見る。

        Args:
            caller: 呼んだ相手。
            url: 取るページの URL。
            refresh: 真なら、原文が既にあっても取り直す。
            given: サーバーが取れないときに原文にする本文。

        Returns:
            取りに行かずに済んだ（入力の不備・原文が既にあって refresh が偽）なら返事。
            取りに行くなら、持ち回る中身。
        """
        stamp = to_stamp(self._clock())

        def call(outcome: str) -> NewCall:
            return NewCall(caller.client, "fetch_doc", stamp, url, outcome)

        origin = clean_origin(url)
        text = None if given is None else unify_newlines(given)
        try:
            _check_fetch(origin, text)
        except Rejected as rejected:
            return record_rejection(self._store, call, rejected)
        meta = next(_originals(self._docs, origin), None)
        if meta is None or refresh:
            return Fetching(caller, clean_line(url), origin, text)
        self._store.log_call(call("ok"), [])
        lines = [
            tr(
                "その URL の原文が既にあるので、取りに行かなかった（取り直すなら refresh を真にする）。"
            )
            + _cite_url(meta.id),
            *wrap(
                [
                    *_head(meta),
                    tr(t"最後に確かめた日時 {meta.updated_at}"),
                    tr(t"出所に書く URL: {origin}"),
                ]
            ),
        ]
        if text is not None:
            lines.append(tr("given は使わなかった（その URL の原文が既にある）"))
        return Reply(ok=True, text="\n".join(lines))

    def fetch(self, fetching: Fetching) -> Page | FetchError:
        """ページを取る。保存先にも文書の置き場にも触らない。

        Args:
            fetching: start が返した中身。

        given があって取れなかった（形の誤りを除く）ときは、取得元（そろえた URL）が取りに行った URL と違えば、取得元でも
        取りに行く（書き方の違う URL で取れなかったことを理由に、取れるページの原文を渡した本文にさせない）。

        Returns:
            取れたページか、取れなかった理由（2 回取りに行ったら、取得元の分）。
        """
        try:
            return self._fetcher.fetch(fetching.url)
        except FetchError as error:
            # 形の誤りは given を受けない理由なので、書き方を変えて取り直さない
            if (
                fetching.given is None
                or fetching.origin == fetching.url
                or error.failure is FetchFailure.BAD_URL
            ):
                return error
        try:
            return self._fetcher.fetch(fetching.origin)
        except FetchError as error:
            return error

    def finish(self, fetching: Fetching, outcome: Page | FetchError) -> Reply:
        """取った結果を、同じ URL の原文を引き直してから置く。

        Args:
            fetching: start が返した中身。
            outcome: fetch の結果。

        Returns:
            置いた（確かめた日時を進めた）原文の番号・題・行数・入り方・出所に書く URL・中身の先頭。
            断るときは、理由の名前と直し方（相手のサーバーから来た文は囲みの中）。
        """
        stamp = to_stamp(self._clock())

        def call(result: str) -> NewCall:
            return NewCall(fetching.caller.client, "fetch_doc", stamp, fetching.url, result)

        try:
            if isinstance(outcome, FetchError):
                text = self._given(fetching, outcome, stamp)
            else:
                text = self._place(fetching, outcome.title, outcome.text, outcome.via, stamp)
                if fetching.given is not None:
                    text += tr(
                        "\nサーバーが中身を取れたので、given は使わなかった（原文はサーバーが取った中身）"
                    )
        except Rejected as rejected:
            return record_rejection(self._store, call, rejected)
        self._store.log_call(call("ok"), [])
        return Reply(ok=True, text=text)

    def _given(self, fetching: Fetching, error: FetchError, stamp: str) -> str:
        """取れなかったときに、渡された本文を原文にする。受けられなければ断る。

        Args:
            fetching: start が返した中身。
            error: 取れなかった理由。
            stamp: 今の日時。

        Returns:
            返事の文。

        Raises:
            Rejected: given が無い・URL の形の誤り・その URL にサーバーが取れた原文があるか、あって消したとき
                （bad_value・too_long・fetch_failed）。
        """
        if error.failure is FetchFailure.BAD_URL or fetching.given is None:
            hint = (
                ""
                if error.failure is FetchFailure.BAD_URL
                else tr(
                    "。サーバーが取れないページは、本文を別の手段で手に入れて given に渡せる",
                    "（その URL にサーバーが取れた原文が無いときだけ受ける）",
                )
            )
            raise _fetch_refusal(error, hint)
        originals = _originals(self._docs, fetching.origin)
        fetched = next((m for m in originals if m.via in FETCHED), None)
        gone = fetched_gone(self._store, fetching.origin)
        if fetched or gone:
            had = (
                tr(t"（{doc_locator(fetched.id)}）がある")
                if fetched
                else tr(t"（d{gone[0]}。人の承認で消した）があった")
            )
            raise _fetch_refusal(
                error,
                tr(
                    t"。この URL にはサーバーが取れた原文{had}ので、given は受けない",
                    "（取れなくなったページの主張は retire するか、控えのページの URL で置き換える）",
                ),
            )
        return self._place(fetching, "", fetching.given, "given", stamp)

    def _place(self, fetching: Fetching, title: str, text: str, via: str, stamp: str) -> str:
        """同じ URL の原文を引き直し、中身が同じなら確かめた日時を進め、違えば新しい番号で置く。

        比べる相手は、サーバーが取った最も新しい原文。渡された本文だけの URL でサーバーが取れたら、中身が
        同じでも新しい番号で置く（印「原文は渡された本文」を消すため）。渡された本文は比べずに、毎回新しい
        番号で置く（確かめた日時を進めるのは、サーバーが取れたときだけ）。

        Args:
            fetching: start が返した中身。
            title: 取れた題（空なら URL）。
            text: 原文にする本文。
            via: 入り方。
            stamp: 今の日時。

        Returns:
            返事の文。

        Raises:
            Rejected: 置き場に書けないとき（write_failed）。
        """
        found = list(_originals(self._docs, fetching.origin))
        # 比べるのはサーバーが取った原文だけ。渡された本文は、同じ本文でも確かめた日時を進めず、毎回新しい原文にする
        # （given を受けるのは、サーバーが取った原文が無いときだけなので、given のときは比べる相手が無い）
        same_side = [m for m in found if m.via != "given"]
        previous = same_side[0] if same_side else None
        created = previous is None or self._docs.body(previous.id) != text
        if previous is not None and not created:
            meta = replace(previous, updated_at=stamp)
            _replace(self._docs, meta, text)
            status = tr("原文の中身は変わっていない。確かめた日時を進めた")
        else:
            name = clean_line(title)[:MAX_TITLE].strip() or fetching.origin[:MAX_TITLE]
            meta = _create(
                self._docs,
                kind="source",
                title=name,
                origin=fetching.origin,
                via=via,
                at=stamp,
                body=text,
            )
            status = _placed(found, previous, via)
        total = len(body_lines(text))
        lines = [
            tr(t"{status}（{total} 行・入り方 {meta.via}）。{_cite_url(meta.id)}"),
            *wrap(
                [
                    *_head(meta, total),
                    tr(t"出所に書く URL: {fetching.origin}"),
                    tr("中身の先頭:"),
                    *_preview(text),
                ]
            ),
        ]
        if found and created:
            before = self._docs.body(found[0].id) or ""
            lines.append(_broken(self._store, fetching.origin, before, text, tr("この取り直し")))
        return "\n".join(lines)


def _cite_url(number: int) -> str:
    """原文の返事に添える、出所の書き方と読み方の文を作る。

    Args:
        number: 原文の番号。

    Returns:
        主張の出所には URL を書き（原文の番号は出所に書けない）、番号は read_doc で読むときに渡す、と言う文。
    """
    return tr(
        "主張の出所には、囲みの中の「出所に書く URL」を書く。",
        t"本文を読むときは read_doc に {doc_locator(number)} を渡す（この番号は出所には書かない）",
    )


def _placed(found: Sequence[DocMeta], previous: DocMeta | None, via: str) -> str:
    """新しく置いた原文の、返事の頭の文を作る。

    Args:
        found: 置く前からあった、同じ URL の原文。
        previous: そのうち比べた相手（サーバーが取った最も新しいもの）。無ければ None。
        via: 置いた原文の入り方。

    Returns:
        初めて置いた・中身が変わった・渡された本文だけの URL をサーバーが取れた、のどれかを言う文。
    """
    before = tr("、").join(doc_locator(meta.id) for meta in found)
    if via == "given":
        return tr("サーバーは取得できなかったので、渡された本文を新しい原文として置いた")
    if not found:
        return tr("原文を置いた")
    if previous is None:
        return tr(t"サーバーが取れたので、渡された本文の原文（{before}）とは別に原文を置いた")
    return tr(t"中身が前の原文（{before}）と違うので、新しい原文を置いた")


def _check_fetch(origin: str, given: str | None) -> None:
    """fetch_doc の入力だけで分かる不備を、まとめて断る。

    Args:
        origin: そろえた URL。
        given: 行をそろえた、渡された本文。

    Raises:
        Rejected: 不備があるとき（bad_value・too_long）。
    """
    problems = []
    if not is_url(origin):
        problems.append(Problem("bad_value", tr("url に http か https のページの URL を渡す")))
    if len(origin) > MAX_LOCATOR:
        problems.append(Problem("too_long", tr(t"url は {MAX_LOCATOR:,} 字までにする")))
    if given is not None and not given.strip():
        problems.append(Problem("bad_value", tr("given に本文を渡す。要らなければ省く")))
    if given is not None and len(given.encode()) > MAX_BODY_BYTES:
        problems.append(Problem("too_long", tr(t"given は {MAX_BODY_BYTES:,} バイトまでにする")))
    if problems:
        raise Rejected(problems)


def fetched_gone(store: Store, origin: str) -> list[int]:
    """取得元がその URL で、サーバーが自分で取れた（入り方が direct か reader の）原文のうち、消したものの番号を返す。

    原文を消したあとも、取れたことのあるページの原文を、渡された本文（given）で置かせないため（ADR 0026・0038）。

    Args:
        store: 主張の保存先（痕跡を読む）。
        origin: そろえた URL。

    Returns:
        消した原文の番号。大きい順。
    """
    gone = store.tombstones()
    return sorted(
        (t.id for t in gone if t.kind == "doc" and t.origin == origin and t.via in FETCHED),
        reverse=True,
    )


def _originals(docs: DocStore, origin: str) -> Iterator[DocMeta]:
    """取得元がその URL の原文の欄を返す。

    Args:
        docs: 文書の置き場。
        origin: そろえた URL。

    Returns:
        欄の読める原文。新しい順。変換サービスが返したエラーページなど、取れていないものは除く。
    """
    metas = (docs.meta(n) for n in Texts(docs).originals(origin))
    return (meta for meta in metas if meta is not None and meta.kind == "source")


def _fetch_refusal(error: FetchError, hint: str) -> Rejected:
    """取れなかった理由を、断る返事にする。

    Args:
        error: 取れなかった理由。
        hint: 直し方の後ろに足す文（サーバーの決まり文句）。

    Returns:
        理由の名前（bad_value・too_long・fetch_failed）と、部品の理由の文に案内を足した直し方。
        相手のサーバーから来た文は、囲みの中に入れる。
    """
    # 部品の理由の文は決まり文句（と状態コードの数字）だけで、相手の字は remote にある（ADR 0026）
    advice = str(error) + (tr(_READER_HINT) if error.failure is FetchFailure.UNSUPPORTED else "")
    remote = [tr("相手のサーバーから来た文:"), *error.remote.splitlines()] if error.remote else []
    return refuse(error.reason, advice + hint, remote)


def _preview(text: str) -> list[str]:
    """中身の先頭の行を、行番号つきで返す（同意画面などを取ってしまったことに気づけるように）。

    Args:
        text: 本文。

    Returns:
        先頭の PREVIEW_LINES 行。合わせて PREVIEW_CHARS 字を超える分は切り、切った所に続きの読み方を書く。
    """
    shown_lines = []
    left = PREVIEW_CHARS
    for number, line in enumerate(body_lines(text)[:PREVIEW_LINES], start=1):
        if not left:
            shown_lines.append(
                tr(t"…（返事の上限で省いた。続きは read_doc の from_line={number} で読む）")
            )
            break
        shown_lines.append(_numbered(number, line, 0, left))
        if len(line) > left:
            break
        left -= len(line)
    return shown_lines


def _create(
    docs: DocStore, *, kind: str, title: str, origin: str, via: str, at: str, body: str
) -> DocMeta:
    """文書を新しい番号で置く。

    Args:
        docs: 文書の置き場。
        kind: 種類。
        title: そろえた題。
        origin: そろえた取得元。まとめは空。
        via: 原文の入り方。まとめは空。
        at: 今の日時。
        body: 本文。

    Returns:
        置いた文書の欄。

    Raises:
        Rejected: 置き場に書けないとき（write_failed）。
    """
    try:
        return docs.create(kind=kind, title=title, origin=origin, via=via, at=at, body=body)
    except OSError as error:
        raise refuse(
            "write_failed",
            tr(
                t"文書を置けなかった（{shown(str(error))}）。サーバーの置き場の空きと権限を確かめる"
            ),
        ) from None


def _replace(docs: DocStore, meta: DocMeta, body: str) -> None:
    """文書を差し替える。

    Args:
        docs: 文書の置き場。
        meta: 差し替えたあとの欄。
        body: 差し替えたあとの本文。

    Raises:
        Rejected: 置き場に書けないとき（write_failed）。
    """
    try:
        docs.replace(meta, body)
    except OSError as error:
        raise refuse(
            "write_failed",
            tr(
                t"文書を書き換えられなかった（{shown(str(error))}）。サーバーの置き場の空きと権限を確かめる"
            ),
        ) from None


def _broken(store: Store, locator: str, before: str, after: str, what: str) -> str:
    """本文が変わったことで引用が外れた有効な主張を知らせる行を作る（edit_doc と fetch_doc の取り直し）。

    Args:
        store: 主張の保存先。
        locator: 出所の場所（`doc:d12` か、原文の URL）。
        before: 変わる前の本文（URL なら、それまでの最も新しい原文の本文）。
        after: 変わったあとの本文。
        what: 何で変わったか（「この書き換え」「この取り直し」）。

    Returns:
        1 行。主張ごとに、その出所への引用のうち日付が最も新しい日のものを全部見て、変わる前は
        全部あり、変わったあとに 1 本でも無くなったものを挙げる（前から外れていたものは挙げない）。
    """
    broken = []
    for claim in store.claims(sorted(store.citing(locator))):
        if claim.closed_at is not None:
            continue
        locators = store.locators([cite.source for cite in claim.cites])
        quotes = [
            found for source, found in newest_quotes(claim).items() if locators[source] == locator
        ]
        if any(
            all(quote_in(before, q) for q in found) and not all(quote_in(after, q) for q in found)
            for found in quotes
        ):
            broken.append(f"c{claim.id}")
    if not broken:
        return tr(t"{what}で外れた引用は無い")
    return tr(
        t"{what}で引用が外れた有効な主張: {tr('、').join(broken)}",
        "（中身を確かめ、今も正しければ recheck で今の本文からの引用を足す。",
        "変わっていれば remember の replaces）",
    )


def _find(docs: DocStore, doc: str) -> DocMeta:
    """渡された値から文書を引く。

    Args:
        docs: 文書の置き場。
        doc: `doc:d12`・`d12`・URL・取得元。

    Returns:
        文書の欄。

    Raises:
        Rejected: 当たる文書が無いとき（not_found）。
    """
    number = parse_doc_id(doc)
    if number is None:
        origin = clean_origin(doc)
        # 取れた原文があれば、あとから重なった取れていない原文（エラーページなど）より先に返す
        number = next(chain(Texts(docs).originals(origin), docs.by_origin(origin)), None)
    meta = docs.meta(number) if number is not None else None
    if meta is None and number is not None and docs.has_file(number):
        # ファイルはあるが 1 行目が読めない。番号の書き間違いに見せない
        raise refuse("not_found", _no_body(number))
    if meta is None:
        raise refuse(
            "not_found",
            tr(
                t"その文書は無い（受け取った値: {shown(clean_line(doc))}）。doc:d12 の形の番号か、",
                "原文の URL・取得元を渡す。文書は主張の出所からたどる（search で主張を探す）",
            ),
        )
    return meta


def _no_body(number: int) -> str:
    """本文が無い文書を読もうとしたときの直し方の文を作る。

    Args:
        number: 文書の番号。

    Returns:
        直し方の文。
    """
    return tr(t"{doc_locator(number)} の本文が無い（ファイルが消えたか、読めない）")


def _place(texts: Texts, locator: str, quote: str) -> list[tuple[int, str]]:
    """引用 1 つについて、当たる文書の行の前後を返す。当たるかは quote_in で見る（見分けのつかない字の違いは許す）。

    Args:
        texts: 文書の本文を読む口。
        locator: 出所の場所。
        quote: 引用。

    Returns:
        当たった行からの距離（見出しは 0）と行の組。
        見出しの 1 行と、行番号つきの本文。`doc:d12` はその文書、URL は原文を新しい順に 5 つまで探し、
        最も新しい原文でない版で当たったら、見出しに旧版であることと、その版を確かめた日時を書く。
        文書でない出所と原文の無い URL は「サーバーに本文が無い」の 1 行、どこにも当たらなければその 1 行。
    """
    where = tr(t"{flat(locator)} の引用「{flat(quote)}」")
    number = doc_number(locator)
    numbers = [number] if number is not None else [*islice(texts.originals(locator), MAX_HITS)]
    if not numbers:
        return [(0, tr(t"{where}: サーバーに本文が無い"))]
    for candidate in numbers:
        body = texts.body(candidate)
        meta = texts.meta(candidate)
        lines = body_lines(body) if body is not None else []
        hit = next((index for index, line in enumerate(lines) if quote_in(line, quote)), None)
        if meta is None or hit is None:
            continue
        low, high = max(0, hit - AROUND), min(len(lines), hit + AROUND + 1)
        # URL の原文が何版かあり、最も新しい版でないところで当たったら、そう言う（#71）
        older = "" if candidate == numbers[0] else _older(texts, meta, numbers[0])
        return [
            (0, tr(t"{where} → {_head(meta)[0]} の {hit + 1} 行目（全 {len(lines)} 行）{older}")),
            *(
                (
                    abs(index - hit),
                    _numbered(index + 1, lines[index], *next(_cuts(lines[index], quote))),
                )
                for index in range(low, high)
            ),
        ]
    searched = tr("、").join(doc_locator(candidate) for candidate in numbers)
    gone = tr(
        t"{where}: {searched} の今の本文に無い（書き換わったか、ページが変わったか、本文が無い）"
    )
    return [(0, gone)]


def _older(texts: Texts, meta: DocMeta, newest: int) -> str:
    """旧版の原文で引用に当たったときに、見出しに添える文を作る（#71）。

    Args:
        texts: 文書の本文を読む口。
        meta: 当たった旧版の欄。
        newest: 同じ URL の最も新しい原文の番号。

    Returns:
        `。旧版（…）で、最新の doc:d18 には無い` の形。最新の本文を読めなければ、無いとは言わない。
    """
    when = (
        tr(t"渡された本文、置いた日時 {meta.updated_at}")
        if meta.via == "given"
        else tr(t"最後に確かめた日時 {meta.updated_at}")
    )
    latest = doc_locator(newest)
    where = tr(" の本文は読めない") if texts.body(newest) is None else tr(" には無い")
    return tr(t"。旧版（{when}）で、最新の {latest}{where}")


def _edited(number: int, body: str, new: str, old: str | None) -> tuple[str, int]:
    """書き換えたあとの本文と、書き換えた箇所の位置を返す。

    old を探すときは、見分けのつかない字（U+00A0 など）の違いを許し（locate）、当たった本文の範囲を替える。

    Args:
        number: 文書の番号。
        body: 今の本文。
        new: 替えたあとの文字列か、末尾に足す文字列。
        old: 替える文字列。None なら末尾に足す。

    Returns:
        書き換えたあとの本文と、new が始まる位置（字の数）。

    Raises:
        Rejected: old が本文に無いか字の途中で切れる（not_found）か、2 か所以上ある（ambiguous）とき。
    """
    if old is None:
        joint = "\n" if body and not body.endswith("\n") else ""
        return body + joint + new, len(body) + len(joint)
    span = locate(body, old)
    if span is None:
        raise refuse(
            "not_found",
            tr(
                t"old が {doc_locator(number)} の今の本文に無い（ほかのエージェントが先に直したかもしれない）。",
                "read_doc で読み直してから呼び直す",
            ),
        )
    if is_repeated(body, old):
        raise refuse(
            "ambiguous",
            tr(
                t"old が {doc_locator(number)} の本文に 2 か所以上ある。前後の文字を足して 1 か所に絞る"
            ),
        )
    first, last = span
    if not alike(body[first:last], old):
        raise refuse(
            "not_found",
            tr(
                t"old が {doc_locator(number)} の本文の字の途中（合字の ﬁ の中や、重ねる印の手前）で始まるか終わる。",
                "前後の文字を足して、字を丸ごと含める",
            ),
        )
    return body[:first] + new + body[last:], first


def _check_edit(doc: str, new: str, old: str | None, append: bool, rev: int | None) -> None:
    """edit_doc の入力だけで分かる不備を、まとめて断る。

    Args:
        doc: 文書を指す値。
        new: 替えたあとの文字列か、足す文字列。
        old: 替える文字列。
        append: 末尾に足すか。
        rev: 読んだときの版。

    Raises:
        Rejected: 不備があるとき（bad_value）。
    """
    problems = []
    if not doc.strip():
        problems.append(Problem("bad_value", tr("doc に、書き換えるまとめの番号（doc:d12）を渡す")))
    if old is None and not append:
        problems.append(
            Problem(
                "bad_value", tr("old（替える文字列）を渡すか、末尾に足すなら append を真にする")
            )
        )
    if old is not None and append:
        problems.append(
            Problem(
                "bad_value", tr("old と append は一緒に渡さない（替えるか、末尾に足すかの一方）")
            )
        )
    if old == "":
        problems.append(Problem("bad_value", tr("old に、今の本文にある替える文字列を渡す")))
    if append and not new:
        problems.append(Problem("bad_value", tr("new に、末尾に足す文字列を渡す")))
    if old is not None and rev is None:
        problems.append(
            Problem(
                "bad_value",
                tr("old を替えるときは、read_doc で読んだ版（返事の「版 3」）を rev に渡す"),
            )
        )
    if rev is not None and rev < 1:
        problems.append(
            Problem("bad_value", tr("rev は 1 以上の整数（read_doc で読んだ版）にする"))
        )
    if problems:
        raise Rejected(problems)


def _check_rev(meta: DocMeta, rev: int | None) -> None:
    """読んだときの版が、今の版と同じかを確かめる。

    Args:
        meta: 今の文書の欄。
        rev: 読んだときの版。None なら確かめない（末尾に足すとき）。

    Raises:
        Rejected: 版が違うとき（rev_mismatch）。
    """
    if rev is not None and rev != meta.rev:
        raise refuse(
            "rev_mismatch",
            tr(
                t"{doc_locator(meta.id)} は、読んだ版 {rev} のあとで書き換わった（今は版 {meta.rev}。",
                "ほかのエージェントが直したかもしれない）。read_doc で読み直し、今の版を rev に渡して呼び直す",
            ),
        )


def _check_size(body: str) -> None:
    """書き換えたあとの本文が、置ける大きさかを確かめる。

    Args:
        body: 書き換えたあとの本文。

    Raises:
        Rejected: 空になる（bad_value）か、上限より大きい（too_long）とき。
    """
    if not body.strip():
        raise refuse(
            "bad_value",
            tr(
                "本文が空になる書き換えはしない（大きく書き直すなら、write_doc で新しいまとめを作る）"
            ),
        )
    if len(body.encode()) > MAX_BODY_BYTES:
        raise refuse(
            "too_long",
            tr(
                t"書き換えたあとの本文が {MAX_BODY_BYTES:,} バイトを超える。新しいまとめに分けて置く"
            ),
        )


def _excerpt(
    lines: Sequence[str], first: int, last: int, span: tuple[int, int], budget: int
) -> list[str]:
    """書き換えた範囲の前後の行を、字数の枠に収めて返す。

    Args:
        lines: 書き換えたあとの本文の行。
        first: 書き換えた範囲の最初の行（0 から）。
        last: 書き換えた範囲の最後の行（0 から）。
        span: 書き換えた範囲の、最初の行での始まりと終わり（0 から。次の行に続くなら、行の長さを超える）。
        budget: 枠（字数）。

    Returns:
        行番号つきの行。範囲が長ければ、始まりと終わりのそれぞれ前後 3 行だけにし、間は行数で伝える。
        最初の行が長ければ、書き換えた所の前後を切り出す（ほかの行は、書き換えた所が頭から始まる）。枠を
        超える分は省き、省いたことを書く。
    """
    low, high = max(0, first - EDIT_AROUND), min(len(lines), last + EDIT_AROUND + 1)
    parts = [range(low, high)]
    # 始まりの後ろと終わりの前の 3 行ずつの間に、1 行でも残るときだけ分ける
    if last - first > 2 * EDIT_AROUND + 1:
        parts = [range(low, first + EDIT_AROUND + 1), range(last - EDIT_AROUND, high)]
    shown_lines: list[str] = []
    for part in parts:
        if part is not parts[0]:
            skipped = part.start - parts[0].stop
            shown_lines.append(
                tr(t"…（間の {skipped} 行は read_doc の from_line={parts[0].stop + 1} で読む）")
            )
        for index in part:
            within = index == first and len(lines[index]) > LONG_LINE
            start, end = _around(*span) if within else (0, LONG_LINE)
            line = _numbered(index + 1, lines[index], start, end)
            if not _fits(shown_lines, line, budget):
                shown_lines.append(
                    tr(t"…（返事の上限で省いた。続きは read_doc の from_line={index + 1} で読む）")
                )
                return shown_lines
            shown_lines.append(line)
    return shown_lines


def _check_inputs(
    doc: str | None,
    find: str | None,
    from_line: int | None,
    claim: str | None,
    from_char: int | None,
) -> None:
    """read_doc の入力だけで分かる不備を、まとめて断る。

    Args:
        doc: 文書を指す値。
        find: 探す文字列。
        from_line: 読み始める行。
        claim: 主張の id。
        from_char: その行の何字目から読むか。

    Raises:
        Rejected: 不備があるとき（bad_value・too_long）。
    """
    problems = []
    if (doc is None) == (claim is None):
        problems.append(
            Problem("bad_value", tr("doc（文書）か claim（主張の id）のどちらか一方を渡す"))
        )
    if doc is not None and not doc.strip():
        problems.append(Problem("bad_value", tr("doc に文書の番号（doc:d12）か原文の URL を渡す")))
    if claim is not None and (find, from_line, from_char) != (None, None, None):
        problems.append(
            Problem(
                "bad_value",
                tr("claim には find・from_line・from_char を一緒に渡さない（doc と使う）"),
            )
        )
    if find is not None and not find:
        problems.append(Problem("bad_value", tr("find に探す文字列を渡す。要らなければ省く")))
    if find is not None and len(find) > MAX_QUERY:
        problems.append(Problem("too_long", tr(t"find は {MAX_QUERY:,} 字までにする")))
    for name, value in (("from_line", from_line), ("from_char", from_char)):
        if value is not None and value < 1:
            problems.append(Problem("bad_value", tr(t"{name} は 1 以上の整数にする")))
    if problems:
        raise Rejected(problems)


def _position(lines: Sequence[str], from_line: int, from_char: int) -> tuple[int, int]:
    """読み始める位置が本文の中にあることを確かめる。

    Args:
        lines: 本文の行。
        from_line: 読み始める行（1 から）。
        from_char: その行の何字目から読むか（1 から）。

    Returns:
        行と、その行の字の位置（どちらも 0 から）。

    Raises:
        Rejected: 本文の終わりか、行の終わりを超えているとき（bad_value）。
    """
    if from_line > len(lines):
        raise refuse("bad_value", tr(t"from_line は 1〜{len(lines)} にする（全 {len(lines)} 行）"))
    size = len(lines[from_line - 1])
    # 空の行でも、頭（1）は渡せる
    if from_char > max(1, size):
        raise refuse(
            "bad_value",
            tr(t"from_char は 1〜{max(1, size)} にする（{from_line} 行目は全 {size:,} 字）"),
        )
    return from_line - 1, from_char - 1


def _head(meta: DocMeta, total: int | None = None) -> list[str]:
    """返事の先頭の行を作る。

    Args:
        meta: 文書の欄。
        total: 全体の行数。None なら行数の行を付けない。

    Returns:
        番号・種類・題、取得元と入り方（あれば）、行数と最後に書き換えた（確かめた）日時。
    """
    lines = [f"{doc_locator(meta.id)} [{tr(DOC_KINDS[meta.kind])}] {meta.title}"]
    if meta.origin:
        lines.append(tr(t"取得元: {meta.origin} / 入り方: {meta.via}"))
    if total is not None:
        if meta.kind == "note":
            lines.append(
                tr(t"全 {total} 行 / 版 {meta.rev} / 最後に書き換えた日時 {meta.updated_at}")
            )
        else:
            lines.append(tr(t"全 {total} 行 / 最後に確かめた日時 {meta.updated_at}"))
    return lines


def _numbered(number: int, line: str, start: int = 0, end: int = LONG_LINE) -> str:
    """本文の 1 行に行番号を付ける。行の一部だけなら、どこを切り出したかと、続きの読み方を書く。

    Args:
        number: 行番号（1 から）。
        line: 本文の 1 行。
        start: 返す範囲の始まり（0 から）。
        end: 返す範囲の終わり。行の長さを超えてよい。

    Returns:
        `行番号<TAB>中身`。一部だけなら、続けて `（1〜2000 字目。全 10,002 字。続きは from_line=1, from_char=2001）`
        の形。
    """
    size = len(line)
    if start == 0 and end >= size:
        return f"{number}\t{line}"
    piece = ("…" if start else "") + line[start:end] + ("…" if end < size else "")
    if end < size:
        onward = _onward(number - 1, end)
        return tr(t"{number}\t{piece}（{start + 1}〜{end} 字目。全 {size:,} 字。続きは {onward}）")
    return tr(t"{number}\t{piece}（{start + 1}〜{size} 字目。全 {size:,} 字）")


def _cuts(line: str, find: str, start: int = 0) -> Iterator[tuple[int, int]]:
    """本文の 1 行の start 字目から先を、find が当たる所ごとに LONG_LINE 字ずつ切り出す。

    Args:
        line: 本文の 1 行。
        find: 探す文字列（比べ方は locate）。
        start: 切り出し始める位置（0 から）。

    Yields:
        返す範囲の始まりと終わり（行の長さを超えることがある）を、頭から順に。当たりを真ん中に置き、前の範囲に
        入っている当たりは飛ばす。残りが LONG_LINE 字までなら丸ごとの 1 つ。当たる場所が無ければ（マスの区切りを
        除いてだけ当たる行も。quote_in）先頭の 1 つ。
    """
    rest = line[start:]
    low = high = 0
    for first, last in locate_all(rest, find) if len(rest) > LONG_LINE else ():
        if last > high:
            low, high = _around(first, last, high)
            yield start + low, start + high
    if not high:
        yield start, start + LONG_LINE


def _around(first: int, last: int, since: int = 0) -> tuple[int, int]:
    """長い行のうち、見せたい所を真ん中に置いた LONG_LINE 字の範囲を返す。

    Args:
        first: 見せたい所の始まり（0 から）。
        last: 見せたい所の終わり。
        since: これより前には広げない（前に返した範囲の終わり）。

    Returns:
        範囲の始まりと終わり（行の長さを超えることがある）。見せたい所のほうが長ければ、その頭から切る。
    """
    low = min(first, max(since, first - max(0, LONG_LINE - (last - first)) // 2))
    return low, low + LONG_LINE


def _onward(index: int, start: int) -> str:
    """続きの位置を、read_doc に渡す引数の形で書く。

    Args:
        index: 行（0 から）。
        start: その行の字の位置（0 から）。

    Returns:
        `from_line=6, from_char=9001` の形。行の頭からなら `from_line=6` だけ。
    """
    return f"from_line={index + 1}" + (f", from_char={start + 1}" if start else "")


def _fits(lines: Sequence[str], line: str, budget: int) -> bool:
    """行を足しても、字数の枠に収まるかを返す。

    Args:
        lines: 既に入れた行。
        line: 足す行。
        budget: 枠（字数）。

    Returns:
        収まれば真。行をつなぐ改行も数える。
    """
    return sum(len(item) + 1 for item in lines) + len(line) + 1 <= budget


def _widest(rows: Sequence[tuple[int, str]], budget: int) -> int:
    """当たった行の前後に、何行ずつまで付ければ枠に収まるかを返す。

    前から順に詰めて途中で切ると、前の行が長いときに、当たった行そのものが返らない。

    Args:
        rows: 当たった行からの距離と、行の組。
        budget: 枠（字数）。

    Returns:
        前後の行数。AROUND までで、当たった行だけでも収まらなければ 0。
    """
    for around in range(AROUND, 0, -1):
        if sum(len(line) + 1 for distance, line in rows if distance <= around) <= budget:
            return around
    return 0


def _narrowed(rows: Sequence[tuple[int, str]], around: int) -> list[str]:
    """前後の行を減らしたときの案内を返す。

    Args:
        rows: 当たった行からの距離と、行の組。
        around: 当たった行の前後に付けた行数。

    Returns:
        案内の 1 行。省いた行が無ければ空。
    """
    if all(distance <= around for distance, _ in rows):
        return []
    return [
        tr(
            t"返事の上限に収めるため、当たった行の前後を {around} 行までに減らした。",
            "ほかの行は doc と from_line を渡して読む",
        )
    ]


def _from(lines: Sequence[str], since: tuple[int, int], budget: int) -> tuple[list[str], list[str]]:
    """読み始める位置から 200 行（字数の枠まで）を返す。長い行は、枠に入る所まで返す。

    Args:
        lines: 本文の行。
        since: 読み始める行と、その行の字の位置（どちらも 0 から）。
        budget: 枠（字数）。

    Returns:
        囲みの中に入れる行と、囲みの後ろに付ける続きの案内（終わりまで読んだら空）。
    """
    shown_lines: list[str] = []
    index, start = since
    while index < min(len(lines), since[0] + DEFAULT_LINES):
        end = len(lines[index])
        line = _numbered(index + 1, lines[index], start, end)
        if not _fits(shown_lines, line, budget):
            # LONG_LINE 字までの行は途中で切らない。残りの枠がそれより狭ければ、長い行も次の返事に送る
            room = budget - sum(len(item) + 1 for item in shown_lines) - _CUT_ROOM
            end = start + max(LONG_LINE, room)
            line = _numbered(index + 1, lines[index], start, end)
        if not _fits(shown_lines, line, budget):
            break
        shown_lines.append(line)
        index, start = (index, end) if end < len(lines[index]) else (index + 1, 0)
    # 1 行も入らないときに続きを案内すると、同じ呼び出しを繰り返すことになる
    if index == len(lines) or not shown_lines:
        return shown_lines, []
    return shown_lines, [tr(t"続きは {_onward(index, start)}（全 {len(lines)} 行）")]


def _found(
    lines: Sequence[str], find: str, budget: int, since: tuple[int, int] | None = None
) -> tuple[list[str], list[str]]:
    """Find が当たる所を 5 か所まで、前後 20 行ずつ（枠に収まらなければ減らす）と返す。重なる範囲は 1 つにまとめる。

    含むかは、見分けのつかない字（U+00A0 など）の違いを許して見る（quote_in）。渡されたままで当たる行が本文に 1 つも
    無いときだけ、前後の空白を落として探し直す（写すときに付いた空白と改行で外さないように）。
    1 か所は、短い行なら 1 行、長い行なら切り出した範囲 1 つ（_cuts）。6 か所目からも、前後の行として入ったものは
    返したとみなす（その後ろの行は足さない）。

    Args:
        lines: 本文の行。
        find: 探す文字列。
        budget: 枠（字数）。
        since: 探し始める行と、その行の字の位置（どちらも 0 から）。ここより前は返さない。None なら頭から。

    Returns:
        囲みの中に入れる行と、囲みの後ろに付ける案内（当たりが無い・ほかに当たる所の数と続きの位置・枠で減らした）。
    """
    matched = [index for index, line in enumerate(lines) if quote_in(line, find)]
    if not matched and (bare := find.strip()) not in {"", find}:
        return _found(lines, bare, budget, since)
    if not matched:
        return [], [tr(t"「{shown(clean_line(find))}」を含む行は無い")]
    top, start = since or (0, 0)
    hits = [
        index
        for index in matched
        if index > top or (index == top and quote_in(lines[index][start:], find))
    ]
    if not hits:
        return [], [
            tr(
                t"「{shown(clean_line(find))}」は {_onward(top, start)} から先には無い",
                t"（当たる行は {len(matched)} 行）",
            )
        ]
    cuts = {index: list(_cuts(lines[index], find, start if index == top else 0)) for index in hits}
    firsts = [(index, *cut) for index in hits for cut in cuts[index][:1]]
    others = [(index, *cut) for index in hits for cut in cuts[index][1:]]
    # 頭から探すときは、どの行も 1 か所目を先に入れる。順に入れると、前の長い行だけで埋まり、後ろの行の当たりが返らない
    spots = [*firsts, *others] if since is None else sorted([*firsts, *others])
    rows, footer = _surrounded(lines, find, spots[:MAX_HITS], budget, (top, start))
    inside: list[str] = []
    last = top
    for index, low, high in rows:
        inside += ["…"] if inside and index > last + 1 else []
        inside.append(_numbered(index + 1, lines[index], low, high))
        last = index
    rest = set(spots) - set(rows)
    if not rest:
        return inside, footer
    index, low, _ = min(rest)
    # 次の当たりの前の行も、まだ返していなければ続きに入れる
    before = max(index - AROUND, 1 + max(row for row, _, _ in rows if row <= index))
    place = _onward(before, 0) if before < index else _onward(index, low)
    more = tr(
        t"ほかに当たる所が {len(rest):,} か所ある。続きは、同じ find に {place} を足して読む。",
        t"多ければ find を長くして絞る",
    )
    return inside, [more, *footer]


def _surrounded(
    lines: Sequence[str],
    find: str,
    spots: Sequence[tuple[int, int, int]],
    budget: int,
    since: tuple[int, int],
) -> tuple[list[tuple[int, int, int]], list[str]]:
    """当たった所を枠に収まるだけ順に入れ、残りの枠に収まるだけ前後の行を足す。

    Args:
        lines: 本文の行。
        find: 探す文字列。
        spots: 当たった所の、行（0 から）と返す範囲。入れる順に並べたもの。
        budget: 枠（字数）。
        since: 探し始めた行と、その行の字の位置（どちらも 0 から）。前の行は、ここより先だけを足す。

    Returns:
        返す行と範囲（頭から順）と、前後の行を減らしたときの案内。
    """
    # 離れた当たりを分ける「…」の行の分を引いておく
    budget -= 2 * len(spots)
    picked: list[str] = []
    for index, low, high in spots:
        line = _numbered(index + 1, lines[index], low, high)
        if not _fits(picked, line, budget):
            break
        picked.append(line)
    top, start = since
    places = {index for index, _, _ in spots[: len(picked)]}
    near = {
        index
        for hit in places
        for index in range(max(top, hit - AROUND), min(len(lines), hit + AROUND + 1))
    }
    # 当たった行のうち、枠に入らなかったものは、前後の行としても入らない
    near -= {index for index, _, _ in spots}
    rows = sorted(
        [
            *spots[: len(picked)],
            *(
                (index, *next(_cuts(lines[index], find, start if index == top else 0)))
                for index in near
            ),
        ]
    )
    sized = [
        (min(abs(index - hit) for hit in places), _numbered(index + 1, lines[index], low, high))
        for index, low, high in rows
    ]
    around = _widest(sized, budget)
    return (
        [row for row, (distance, _) in zip(rows, sized, strict=True) if distance <= around],
        _narrowed(sized, around),
    )
