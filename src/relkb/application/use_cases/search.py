"""探す。主張を、問いに合う順に決まった件数だけ返す。"""

from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import date
from functools import partial

from relkb.application.services.embeddings import embed_one
from relkb.application.services.quotes import Texts
from relkb.application.services.recent_list import MAX_PAGE, PAGE, RecentList, render_recent
from relkb.application.services.replies import (
    Caller,
    Clock,
    Reply,
    definition,
    detail,
    flat,
    local_now,
    overdue_check,
    rejection,
    wrap,
    zone_of,
)
from relkb.application.services.review_list import ReviewList, render_review
from relkb.domain.entities.records import KINDS, Claim, Entity, NewCall
from relkb.domain.services.freshness import StaleBases, review, stale_bases
from relkb.domain.services.ranking import fuse, split_by_match
from relkb.domain.services.rules import MAX_QUERY, Problem, Rejected, length_problems
from relkb.domain.services.tokenize import camel_names, search_terms
from relkb.domain.value_objects.dates import stamp_day, to_stamp
from relkb.domain.value_objects.names import mentions, normalize_locator, normalize_name
from relkb.i18n import tr
from relkb.ports.outbound.doc_store import DocReader
from relkb.ports.outbound.embedder import Embedder
from relkb.ports.outbound.store import Store

DEFAULT_LIMIT = 8
MAX_LIMIT = 20
# relate の全文検索は、語が 1,024 種類を超える問いを受け付けない。長い文を貼られても落ちないようにする
_MAX_TERMS = 256
# 当たりでない主張は、当たりの続きとして出すときはこの件数までにする（ADR 0023）
MAX_WEAK = 3
# 検索は中で絞り込めないので、当たりを全部取ってから絞る。続きを読んでも並びが変わらない（ADR 0023）
# ponytail: 当たりの数に比例して遅くなる。範囲・種類・閉じたかは保存先の中で絞り、主張を読むのは返す分だけにして
# ある。数万件で遅くなったら、割合を数える主張も減らす
_ALL_HITS = 100_000
# 主張の id と、問いの語のうちその主張に入っている割合（分けないときは None）
type _Rated = list[tuple[int, float | None]]
# 主張の id のうち、範囲・種類・閉じたかで絞って残すものを、渡した順に返す口
type _Keep = Callable[[Sequence[int]], list[int]]


class SearchClaims:
    """「探す」のユースケース。"""

    def __init__(
        self,
        store: Store,
        docs: DocReader,
        clock: Clock = local_now,
        embedder: Embedder | None = None,
    ) -> None:
        """使う保存先と文書の置き場を受け取る。

        Args:
            store: 保存先。
            docs: 文書の置き場。印（引用が今の文書に無いなど）と確かめた日の数え方に使う。
            clock: 今の日時を返す関数。
            embedder: 埋め込みモデル。あれば、ベクトル検索の順位を全文検索の順位に足し合わせる。
        """
        self._store = store
        self._docs = docs
        self._clock = clock
        self._embedder = embedder

    def __call__(
        self,
        caller: Caller,
        query: str | None,
        *,
        scope: str | None = None,
        kind: str | None = None,
        limit: int | None = None,
        offset: int = 0,
        include_closed: bool = False,
        needs_review: bool = False,
        since: str | None = None,
        until: str | None = None,
    ) -> Reply:
        """主張を探して返す。呼び出しと、返した主張を記録する。

        Args:
            caller: 呼んだ相手。
            query: 探す言葉。文でも単語でも URL でもよい。None にできるのは needs_review・since・until のときだけ。
            scope: 範囲で絞る。None なら全部。
            kind: 種類で絞る。None なら全部。
            limit: 返す件数。None なら 8（since・until の一覧は 50）。20（一覧は 100）を超える値は、その数として扱う。
            offset: 上から何件を飛ばすか。続きを読むときに使う。
            include_closed: 真なら閉じた主張も返す。needs_review とは一緒に渡せない。
            needs_review: 真なら、見直しの一覧（ADR 0045）を返す。query を省くと全部、渡すと当たりだけ。
            since: この日から後に覚えた主張を、新しい順に全部並べる（ADR 0048）。needs_review とは一緒に渡せない。
            until: この日までに覚えた主張を並べる。since と一緒に渡すと、両端を含む期間になる。

        Returns:
            当たった主張。問いに文字も数字も無いとき、kind が決まった値でないとき、
            問いか範囲が長すぎるとき、日付の形か前後が違うとき、一緒に渡せない引数を渡したときは拒否。
        """
        missing, query = query is None, query or ""
        # 長すぎる問いは、語に区切る前に断る（とても長い問いは、区切るだけで時間がかかる）
        long_query = len(query) > MAX_QUERY
        terms = [] if long_query else search_terms(query)[:_MAX_TERMS]
        # 空の範囲は、絞らないのと同じに扱う
        scope = (scope.strip() or None) if scope is not None else None
        listing = bool(needs_review or since or until)
        problems = []
        if not terms and not long_query and not (listing and not query.strip()):
            problems.append(_no_query(missing))
        problems += _bad_list(since, until, needs_review, include_closed)
        problems += _bad_kind(kind)
        problems += length_problems(queries=[query], scopes=[scope or ""])
        if problems:
            rejected = Rejected(problems)
            self._log(caller, query, ",".join(rejected.reasons), [])
            return rejection(rejected)

        offset = max(0, offset)
        if since or until:
            size = max(1, min(PAGE if limit is None else limit, MAX_PAGE))
            return self._recent(
                caller, query, scope, kind, (since, until), size, offset, include_closed
            )
        limit = max(1, min(DEFAULT_LIMIT if limit is None else limit, MAX_LIMIT))
        if needs_review:
            return self._review(caller, query, scope, kind, limit, offset)

        def narrow(within: str | None, sort: str | None) -> _Keep:
            return partial(
                self._store.narrow, scope=within, kind=sort, include_closed=include_closed
            )

        keep, anywhere = narrow(scope, kind), narrow(None, None)

        def count(within: str | None, sort: str | None) -> int:
            return self._by_words(query, narrow(within, sort), anywhere, 0, _ALL_HITS)[1]

        # ベクトルにするのは、渡された探す言葉そのまま。計算に失敗したら全文検索だけで探す
        vector = embed_one(self._embedder, query) if self._embedder is not None else None
        if vector is None:
            rated, strong, total = self._by_words(query, keep, anywhere, offset, limit)
        else:
            # ponytail: 埋め込みの当たりは語が重ならないので、一致の割合で分けない。使うと決めたら測って決める
            first = self._store.citing(normalize_locator(query))
            hits = self._hits(terms, vector, first, keep)
            rated = [(claim_id, None) for claim_id in hits[offset : offset + limit]]
            strong, total = len(rated), len(hits)
        rates = dict(rated)
        page = [(claim, rates[claim.id]) for claim in self._store.claims(list(rates))]
        self._log(caller, query, "ok", [claim.id for claim, _ in page])
        lines = self._render(query, page, strong, offset, total)
        if not strong and not offset:
            # 範囲や種類が合わないだけのときに、前に調べた結果が「無い」と読ませない。1 行目のすぐ下（資料の外）に書く
            lines[1:1] = self._filter_notes(scope, kind, count)
        lines += _cut_note(query)
        return Reply(ok=True, text="\n".join(lines))

    def _review(
        self,
        caller: Caller,
        query: str,
        scope: str | None,
        kind: str | None,
        limit: int,
        offset: int,
    ) -> Reply:
        """見直しの一覧を返す。呼び出しと、返した主張を記録する。

        Args:
            caller: 呼んだ相手。
            query: 探す言葉。空なら絞らない。
            scope: 範囲。None なら絞らない。
            kind: 種類。None なら絞らない。
            limit: 返す件数の上限。
            offset: 飛ばす件数。

        Returns:
            見直しが要る主張（決定が先）と、その続きに、理由の事実がつながっていない決定。
        """
        claims = {c.id: c for c in self._store.snapshot(with_calls=False).claims}
        found = review(list(claims.values()), self._store.rechecked_at())
        listed = [*found.changed, *found.unlinked]

        def keep(ids: Sequence[int]) -> list[int]:
            return self._store.narrow(ids, scope=scope, kind=kind, include_closed=False)

        kept = set(keep(listed))
        if query.strip():
            # ふだんの検索と同じ分け方で、当たりだけを残す
            rated, strong, _ = self._by_words(query, keep, keep, 0, _ALL_HITS)
            kept &= {claim_id for claim_id, _ in rated[:strong]}
        # 直すのは決定なので、根拠が閉じた事実や推論が多くても、決定を先に読めるようにする
        changed = sorted(kept & set(found.changed), key=lambda i: (claims[i].kind != "decision", i))
        unlinked = [i for i in found.unlinked if i in kept]
        rows = ReviewList(
            [(claims[i], found.changed[i]) for i in changed],
            [claims[i] for i in unlinked],
            settled=len(found.settled),
            settled_unlinked=len(found.settled_unlinked),
            left_out=len(listed) - len(changed) - len(unlinked),
        )
        page = [*changed, *unlinked][offset : offset + limit]
        self._log(caller, query, "ok", page)
        lines = render_review(rows, claims, found.latest, offset, limit) + _cut_note(query)
        return Reply(ok=True, text="\n".join(lines))

    def _recent(
        self,
        caller: Caller,
        query: str,
        scope: str | None,
        kind: str | None,
        period: tuple[str | None, str | None],
        limit: int,
        offset: int,
        include_closed: bool,
    ) -> Reply:
        """覚えた日が期間に入る主張を、新しい順に全部並べる。呼び出しと、返した主張を記録する。

        Args:
            caller: 呼んだ相手。
            query: 探す言葉。空なら絞らない。
            scope: 範囲。None なら絞らない。
            kind: 種類。None なら絞らない。
            period: 最初の日と最後の日（両端を含む）。
            limit: 返す件数の上限。
            offset: 飛ばす件数。
            include_closed: 真なら閉じた主張も並べる。

        Returns:
            件数と、主張を 1 行ずつ。
        """
        zone = zone_of(self._clock)
        first, last = period[0] or "", period[1] or "9999-12-31"
        everything = self._store.snapshot(with_calls=False)
        claims = {claim.id: claim for claim in everything.claims}
        days = {i: stamp_day(claim.recorded_at, zone) or "" for i, claim in claims.items()}
        inside = [i for i, day in days.items() if first <= day <= last]
        within = set(inside)

        def keep(ids: Sequence[int]) -> list[int]:
            return self._store.narrow(
                [i for i in ids if i in within],
                scope=scope,
                kind=kind,
                include_closed=include_closed,
            )

        found = keep(inside)
        kept, untagged = set(found), None
        topic = _topic(query, everything.entities)
        if topic is not None:
            tagged, named = _about(topic, [claims[i] for i in found])
            kept, untagged = tagged | named, len(named)
        elif query.strip():
            # ふだんの検索と同じ分け方で、当たりだけを残す
            rated, strong, _ = self._by_words(query, keep, keep, 0, _ALL_HITS)
            kept = {claim_id for claim_id, _ in rated[:strong]}
        order = sorted(kept, key=lambda i: (claims[i].recorded_at, i), reverse=True)
        self._log(caller, query, "ok", order[offset : offset + limit])
        listed = RecentList(
            [(days[i], claims[i]) for i in order],
            since=period[0],
            until=period[1],
            with_closed=include_closed,
            unmatched=len(found) - len(order),
            # 言葉で絞った一覧には、話題ごとの件数を付けない
            topics=None if query.strip() else {e.id: e for e in everything.entities},
            untagged=untagged,
        )
        lines = render_recent(listed, self._clock().date(), offset, limit) + _cut_note(query)
        return Reply(ok=True, text="\n".join(lines))

    def _hits(
        self,
        terms: Sequence[str],
        vector: Sequence[float],
        first: Sequence[int],
        keep: _Keep,
    ) -> list[int]:
        """全文検索とベクトル検索の順位を足し合わせ（RRF）、絞り込んだ主張を問いに合う順に返す。

        どちらも当たりを全部取ってから足し合わせる。取る件数を変えると順位が変わり、続きを読んだときに
        主張が抜けたり 2 回出たりする。

        Args:
            terms: 問いの語。
            vector: 問いのベクトル。
            first: 先頭に置く主張の id（問いが出所の場所と一致したとき、その出所を引く主張）。
            keep: 主張の id を絞り込む口。

        Returns:
            絞り込んだあとの主張の id の全部。
        """
        text = self._store.search_text(terms, _ALL_HITS)
        near = self._store.search_vector(vector, _ALL_HITS)
        ids = list(dict.fromkeys([*first, *fuse(text, near)]))
        return keep(ids)

    def _by_words(
        self,
        query: str,
        keep: _Keep,
        anywhere: _Keep,
        offset: int,
        limit: int,
    ) -> tuple[_Rated, int, int]:
        """全文検索だけで探し、当たりを先に、それ以外を後ろに並べて offset から返す。

        1 件も無ければ、記号でつながった語を部品に分けて探し直す。`GPT-5.2` で `gpt-5.2-mini` の主張が当たらない
        ときのためで、はじめから分けると、`1.2.0` が `1.0.1` にも当たる。それでも当たりが無く、範囲と種類の
        絞りを外しても無ければ、大文字でつないだ名前（`NotesApp`）も、問いの語（`notes app`）を含むとみなして
        探し直す（ADR 0006）。

        並びは offset によらず決まるので、続きを読んでも主張が抜けたり 2 回出たりしない。
        当たりの続きとしてそれ以外を出すときは MAX_WEAK 件までにする。当たりの境を越えて
        読み進めた（offset が当たりの件数より大きい）ときは、limit 件まで出す。

        Args:
            query: 探す言葉。
            keep: 主張の id を絞り込む口。
            anywhere: 範囲と種類で絞らないときの keep。
            offset: 飛ばす件数。
            limit: 返す件数の上限。

        Returns:
            返す主張の id と割合、そのうち先頭から何件が当たりか、並べた主張の全部の件数。
        """
        first = self._store.citing(normalize_locator(query))
        terms = search_terms(query)[:_MAX_TERMS]
        strong, weak = self._split(terms, first, keep, {})
        if not strong and not weak:
            split = search_terms(query, parts=True)[:_MAX_TERMS]
            if split != terms:
                terms = split
                strong, weak = self._split(terms, first, keep, {})
        # ponytail: 当たりの無い問いのたびに、本文を全部読む（主張 約 6,000 件で 0.17 秒）。遅くなったら、名前の一覧を
        # 保存先に持つ
        if (
            not strong
            and (names := camel_names(terms, self._written()))
            # 絞ったせいで当たりが無いだけのときに分けると、名前の一部が合うだけの主張が、外せば当たることを隠す
            and not self._split(terms, first, anywhere, {})[0]
        ):
            strong, weak = self._split(terms, first, keep, names)
        end = offset + limit
        if offset <= len(strong):
            end = min(end, len(strong) + MAX_WEAK)
        page = [*strong, *weak][offset:end]
        return page, max(0, min(len(strong) - offset, len(page))), len(strong) + len(weak)

    def _written(self) -> Iterator[str]:
        """主張の本文と、対象の名前・別名を全部返す。閉じた主張も含む。"""
        yield from self._store.texts()
        for entity in self._store.entities():
            yield from (entity.name, *entity.aliases)

    def _filter_notes(
        self, scope: str | None, kind: str | None, count: Callable[[str | None, str | None], int]
    ) -> list[str]:
        """範囲や種類で絞って当たりが無いときに、絞ったせいかどうかを知らせる行を作る。

        Args:
            scope: 絞った範囲。None なら絞っていない。
            kind: 絞った種類。None なら絞っていない。
            count: 範囲と種類を渡すと、それで絞ったときの、全文検索の当たりの件数を返す関数。

        Returns:
            その範囲に有効な主張が無いことと、何を外すと何件当たるかの行。絞っていなければ空。
        """
        name = flat(scope or "")
        lines = []
        # 外すもの・省く引数の名前・外したときの件数
        ways: list[tuple[str, str, int]] = []
        if scope is not None:
            if not self._store.open_texts(scope):
                lines.append(tr(t"範囲「{name}」に有効な主張は 1 件も無い"))
            ways.append((tr(t"範囲「{name}」"), "scope", count(None, kind)))
        if kind is not None:
            ways.append((tr(t"種類「{kind}」"), "kind", count(scope, None)))
        if len(ways) > 1 and not any(found for *_, found in ways):
            both = tr(t"範囲「{name}」と種類「{kind}」の両方")
            ways = [(both, tr("scope と kind"), count(None, None))]
        for what, given, found in ways:
            if found:
                lines.append(tr(t"{what}を外すと {found} 件当たる（{given} を省いて探し直す）"))
            elif len(ways) == 1 and self._embedder is None:
                # 埋め込みを使うときは、外せば、語が重ならなくても意味の近い主張が返る
                lines.append(tr(t"{what}を外しても当たりは無い"))
        return lines

    def _split(
        self,
        terms: Sequence[str],
        first: Sequence[int],
        keep: _Keep,
        names: Mapping[str, Sequence[str]],
    ) -> tuple[_Rated, _Rated]:
        """全文検索で当たった主張を全部取り、当たりとそれ以外に分ける。

        Args:
            terms: 問いの語。
            first: 問いが出所の場所と一致した主張の id。割合によらず当たりにする。
            keep: 主張の id を絞り込む口。
            names: 問いの語から、その語の代わりに書いてあってもよい名前への対応。

        Returns:
            当たりと、それ以外。どちらも主張の id と割合の組で、全文検索の得点の順。
        """
        # 1 つの語に合う名前がいくつあっても、relate が受け付ける語の数を超えないようにする
        also = sorted({name for found in names.values() for name in found})[:_MAX_TERMS]
        found_ids = self._store.search_text([*terms, *also], _ALL_HITS)
        hits = keep(list(dict.fromkeys([*first, *found_ids])))
        counts = self._store.count_terms([[t, *names.get(t, ())] for t in terms], hits)
        rates = {i: counts[i] / len(terms) for i in hits}
        strong, weak = split_by_match(hits, rates, set(first))
        return [(i, rates[i]) for i in strong], [(i, rates[i]) for i in weak]

    def _render(
        self,
        query: str,
        page: Sequence[tuple[Claim, float | None]],
        strong: int,
        offset: int,
        total: int,
    ) -> list[str]:
        """返事の行を作る。

        Args:
            query: 探した言葉。
            page: 返す主張と、問いの語のうちその主張に入っている割合（分けないときは None）。
            strong: page の先頭から何件が当たりか。
            offset: 飛ばした件数。
            total: 当たった件数。続きがあるかを見るための数で、埋め込みを使うときは全部の件数ではない。

        Returns:
            当たりとそれ以外の境の知らせ、主張の行（印つき）、問いに出てきた対象の定義、
            続きがあるかの知らせ。
        """
        entities = self._store.entities()
        content = []
        claims = [claim for claim, _ in page]
        if page:
            by_id = {entity.id: entity for entity in entities}
            locators = self._store.locators([c.source for claim in claims for c in claim.cites])
            now = self._clock()
            today = now.date()
            texts = Texts(self._docs)
            # 同じ根拠を共有する主張が並ぶので、根拠とその出所の場所はページの中で 1 回だけ読む
            fetch = _cached(self._store.claims, {claim.id: claim for claim in claims})
            overdue = overdue_check(today, texts, _cached_locators(self._store.locators, locators))
            content = [
                line
                for claim, rate in page
                for line in detail(
                    claim,
                    by_id,
                    locators,
                    # 閉じた主張には「閉じた」の印しか付けないので、根拠をたどらない
                    StaleBases([], [])
                    if claim.closed_at is not None
                    else stale_bases(claim, fetch, overdue),
                    today,
                    rate,
                    texts,
                    zone_of(self._clock),
                )
            ]
        content += [definition(entity) for entity in entities if _mentioned(query, entity)]
        lines = [] if page else [tr("これより後は無い") if offset else tr("当たる主張は無い")]
        lines += _boundary(strong, len(page) - strong, offset)
        lines += wrap(content) if content else []
        if total > offset + len(page):
            # 付けないと、切られたのか全部なのかをエージェントが区別できない
            lines.append(
                tr(t"続きがある（offset={offset + len(page)} で次を読む。絞るなら scope・kind）")
            )
        return lines

    def _log(self, caller: Caller, query: str, outcome: str, returned: Sequence[int]) -> None:
        """呼び出しを記録する。当たらなかった検索も、拒否も残す。

        Args:
            caller: 呼んだ相手。
            query: 探した言葉。
            outcome: `ok` か、拒否の理由の名前。
            returned: 返した主張の id。
        """
        call = NewCall(
            client=caller.client,
            tool="search",
            at=to_stamp(self._clock()),
            query=query,
            outcome=outcome,
        )
        self._store.log_call(call, returned)


def _cut_note(query: str) -> list[str]:
    """問いの語が多すぎて、後ろの語を使わなかったことを知らせる行を作る。

    黙って切ると、後ろの語でしか当たらない主張を「無い」「当たらない」と読ませてしまう。

    Args:
        query: 探した言葉。

    Returns:
        知らせの行。切っていなければ空。
    """
    if len(search_terms(query)) <= _MAX_TERMS:
        return []
    return [tr(t"問いが長いので、先頭の {_MAX_TERMS} 語だけで探した。問いを短くして探し直す")]


def _no_query(missing: bool) -> Problem:
    """探す言葉が無い問いを断る不備を作る。

    Args:
        missing: 引数を省いたか（渡したが、文字も数字も無かったのなら偽）。

    Returns:
        理由の名前と直し方。
    """
    fix = (
        tr(t"{'query'} を渡す（省けない）")
        if missing
        else tr("query に、探す言葉（文字か数字）を入れる")
    )
    return Problem("empty_query", fix)


def _bad_kind(kind: str | None) -> list[Problem]:
    """種類の名前の不備を返す。

    Args:
        kind: 絞る種類。None なら絞らない。

    Returns:
        理由の名前と直し方。決まった値か None なら空。
    """
    if kind is None or kind in KINDS:
        return []
    return [Problem("bad_value", tr(t"kind は {tr('・').join(KINDS)} のどれかにする"))]


def _bad_list(
    since: str | None, until: str | None, needs_review: bool, include_closed: bool
) -> list[Problem]:
    """一覧（見直し・覚えた日）の頼み方の不備を返す。黙って無視すると、頼んだとおりの一覧だと読ませる。

    Args:
        since: 最初の日。None か空なら絞らない。
        until: 最後の日。None か空なら絞らない。
        needs_review: 見直しの一覧を頼んだか。
        include_closed: 閉じた主張も頼んだか。

    Returns:
        理由の名前と直し方。無ければ空。
    """
    problems = []
    if needs_review and include_closed:
        fix = tr(
            "needs_review の一覧に、閉じた主張は出ない。",
            "閉じた主張も見るなら、needs_review を省いて、",
            "query か since・until と一緒に include_closed を渡す",
        )
        problems.append(Problem("bad_value", fix))
    if needs_review and (since or until):
        fix = tr("needs_review と since・until は、一緒に渡せない。どちらかにする")
        problems.append(Problem("bad_value", fix))
    if not all(_is_day(day) for day in (since, until) if day):
        problems.append(Problem("bad_date", tr("since と until は 2026-11-25 の形の日付にする")))
    elif since and until and since > until:
        problems.append(Problem("bad_date", tr("since は、until と同じ日か、それより前にする")))
    return problems


def _is_day(value: str) -> bool:
    """文字列が `2026-11-25` の形の日付かを返す。

    Args:
        value: 確かめる文字列。

    Returns:
        形どおりなら真。`20261125` のような別の書き方は偽（文字列の比較が外れるため）。
    """
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _about(topic: Entity, claims: Sequence[Claim]) -> tuple[set[int], set[int]]:
    """主張のうち、ある話題についてのものを選ぶ。

    Args:
        topic: 話題（対象）。
        claims: 選ぶ元の主張。

    Returns:
        その対象が付いた主張の id と、付いていないが本文に名前か別名が出る主張の id（付け漏れを拾う）。
    """
    names = [normalize_name(name) for name in (topic.name, *topic.aliases)]
    tagged = {claim.id for claim in claims if topic.id in claim.about}
    named = {
        claim.id
        for claim in claims
        if claim.id not in tagged
        and any(mentions(normalize_name(claim.text), name) for name in names)
    }
    return tagged, named


def _topic(query: str, entities: Sequence[Entity]) -> Entity | None:
    """問いが、ある対象の名前か別名とちょうど同じなら、その対象を返す。

    Args:
        query: 探す言葉。
        entities: 対象の全部。

    Returns:
        その対象。無ければ None。
    """
    asked = normalize_name(query)
    for entity in entities:
        if asked and asked in {normalize_name(n) for n in (entity.name, *entity.aliases)}:
            return entity
    return None


def _cached(
    read: Callable[[Sequence[int]], Sequence[Claim]], known: Mapping[int, Claim]
) -> Callable[[Sequence[int]], list[Claim]]:
    """主張を id で読む口に、読んだ主張を覚える層をかぶせる。

    Args:
        read: 保存先から主張を読む口。
        known: 既に読んだ主張（コピーして使う）。

    Returns:
        渡した id の順に、見つかった主張を返す口。まだ聞いていない id だけを保存先に聞く（見つからなかった id も
        覚えて、聞き直さない）。
    """
    claims: dict[int, Claim | None] = dict(known)

    def fetch(ids: Sequence[int]) -> list[Claim]:
        missing = [i for i in dict.fromkeys(ids) if i not in claims]
        if missing:
            claims.update(dict.fromkeys(missing))
            claims.update((claim.id, claim) for claim in read(missing))
        return [claim for i in ids if (claim := claims[i]) is not None]

    return fetch


def _cached_locators(
    read: Callable[[Sequence[int]], Mapping[int, str]], known: Mapping[int, str]
) -> Callable[[Sequence[int]], dict[int, str]]:
    """出所の場所を読む口に、読んだ場所を覚える層をかぶせる。

    Args:
        read: 保存先から出所の場所を読む口。
        known: 既に読んだ場所（コピーして使う）。

    Returns:
        渡した id のうち見つかったものの場所を返す口。まだ聞いていない id だけを保存先に聞く（見つからなかった
        id も覚えて、聞き直さない）。
    """
    places: dict[int, str | None] = dict(known)

    def locate(ids: Sequence[int]) -> dict[int, str]:
        missing = [i for i in dict.fromkeys(ids) if i not in places]
        if missing:
            places.update(dict.fromkeys(missing))
            places.update(read(missing))
        return {i: place for i in ids if (place := places[i]) is not None}

    return locate


def _boundary(strong: int, weak: int, offset: int) -> list[str]:
    """当たりとそれ以外の境を知らせる行を作る。

    Args:
        strong: 返す主張のうち、当たりの件数。
        weak: 返す主張のうち、当たりでない主張の件数。
        offset: 飛ばした件数。

    Returns:
        当たりでない主張が入っていれば 1 行。無ければ空。
    """
    if not weak:
        return []
    what = tr("当たり（問いの語の半分以上を含むか、問いと同じ場所を出所にする主張）")
    if strong:
        return [
            tr(
                t"上の {strong} 件が{what}。続く {weak} 件はそれ以外で、前に調べた結果ではないことが多い"
            )
        ]
    where = tr("これより後に") if offset else ""
    return [
        tr(
            t"{what}は{where}無い。それ以外の主張を {weak} 件挙げる（前に調べた結果ではないことが多い）"
        )
    ]


def _mentioned(query: str, entity: Entity) -> bool:
    """問いに、対象の名前か別名が入っているかを返す。

    Args:
        query: 探した言葉。
        entity: 対象。

    Returns:
        入っていれば真。
    """
    text = normalize_name(query)
    return any(mentions(text, normalize_name(name)) for name in (entity.name, *entity.aliases))
