"""足す。別の relkb から対象で絞って書き出した主張のうち、足す先に無いものだけを足す（ADR 0030）。

足す先に今ある主張は、1 件も変えない（置き換えない・閉じない・出所も足さない）。元で変わった・閉じた主張は、挙げるだけに
する。番号は保存先ごとの連番なので、渡された番号は使わず、同じ主張かは範囲と本文が同じかで見る。覚えるのは remember を
通すので、決まりの検査と呼び出しの記録は、エージェントが覚えたときと同じになる。テキストの書き出しは、終わりに 1 回だけ
行う（1 件ごとに書き出して git にコミットすると、待ち時間の大半になる）。途中で止まっても、次に開いたときに書き出しがそろい、
もう一度流せば続きから足される。
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from relkb.application.services.quotes import Texts
from relkb.application.services.replies import Caller, Clock, flat, headline, local_now
from relkb.application.use_cases.documents import fetched_gone
from relkb.application.use_cases.remember import SIMILAR, RememberClaim, RememberRequest
from relkb.application.use_cases.transfer import ImportRefusedError
from relkb.domain.entities.documents import DocMeta
from relkb.domain.entities.records import Claim, Entity, Snapshot
from relkb.domain.services.documents import clean_origin, doc_locator, doc_number
from relkb.domain.services.ranking import compared, squash, word_dice
from relkb.domain.services.rules import MAX_ITEMS, snapshot_problems
from relkb.domain.value_objects.names import is_url, normalize_name
from relkb.i18n import tr
from relkb.ports.outbound.doc_store import DocReader, DocStore
from relkb.ports.outbound.publisher import Publisher
from relkb.ports.outbound.store import Store

# 呼び出しの記録に残す名前
CALLER = Caller(client="relkb-merge")
type Key = tuple[str, str]


@dataclass
class Merged:
    """足した結果。件数と、人に見せる行。"""

    added: int = 0
    same: int = 0
    # 新しく作った対象の名前（似た名前の対象が二重にできたら、人が気づけるように）
    entities: list[str] = field(default_factory=list)
    # 外した引用と根拠
    dropped: list[str] = field(default_factory=list)
    # 元では変わったか閉じたか、足す先で閉じてあるもの
    changed: list[str] = field(default_factory=list)
    # 断られたもの。人が決める
    refused: list[str] = field(default_factory=list)
    # 書き出しに失敗したときの 1 行。足したことは変わらない
    warnings: list[str] = field(default_factory=list)


class _Pack:
    """渡された中身と、足す先の様子。1 件足すごとに全部を読み直すと、件数の 2 乗で遅くなるので、足しながら書き足す。"""

    def __init__(self, snapshot: Snapshot, originals: DocReader, store: Store) -> None:
        """渡された中身を番号で引けるようにし、足す先の様子を読む。

        Args:
            snapshot: 渡された中身。
            originals: 渡された文書。
            store: 足す先の保存先。
        """
        self.originals = originals
        self.claims = {claim.id: claim for claim in snapshot.claims}
        self.entities = {entity.id: entity for entity in snapshot.entities}
        self.locators = {source.id: source.locator for source in snapshot.sources}
        # 元で有効な主張（前に閉じた同じ本文の主張があっても、そちらで扱う）
        self.current = {_key(c) for c in snapshot.claims if c.closed_at is None}
        mine = store.snapshot(with_calls=False).claims
        # 足す先の有効な主張と、閉じたものも含めた主張
        self.opened = {_key(c): c.id for c in mine if c.closed_at is None}
        self.known = {_key(c) for c in mine}
        # 足す先にある、元でも有効な主張の番号。元で別の主張として覚えてあったもの同士は、似ていても別物
        self.theirs = {number for key, number in self.opened.items() if key in self.current}
        # 足す先の対象の名前と別名（そろえた形）
        self.names = {
            normalize_name(name) for e in store.entities() for name in (e.name, *e.aliases)
        }
        # 足す先の有効な主張の本文。範囲ごとに、初めて使うときに読む
        self.texts: dict[str, dict[int, str]] = {}


class MergeClaims:
    """「足す」のユースケース。"""

    def __init__(
        self,
        store: Store,
        remember: RememberClaim,
        docs: DocStore,
        publisher: Publisher,
        clock: Clock = local_now,
    ) -> None:
        """使う保存先・ユースケース・文書の置き場・書き出し先を受け取る。

        Args:
            store: 足す先の保存先。
            remember: 「覚える」。
            docs: 足す先の文書の置き場。
            publisher: テキストの書き出し先。足したまとめを写す。
            clock: 今の日時を返す関数。
        """
        self._store = store
        self._remember = remember
        self._docs = docs
        self._publisher = publisher
        self._clock = clock
        # 置いたまとめのうち、まだ書き出しに写していないもの
        self._unpublished: dict[int, str] = {}

    def __call__(self, snapshot: Snapshot, originals: DocReader) -> Merged:
        """渡された中身のうち、足す先に無い有効な主張を足す。

        Args:
            snapshot: 足す中身（対象で絞った書き出し）。
            originals: 足す中身と一緒に渡された文書。

        Returns:
            足した結果。

        Raises:
            ImportRefusedError: 渡された中身が決まりに外れているとき。何も足さない。
            OSError: 文書を書けないとき。
        """
        problems = snapshot_problems(snapshot, self._clock().date())
        if problems:
            raise ImportRefusedError(problems)
        pack = _Pack(snapshot, originals, self._store)
        before = {normalize_name(e.name) for e in self._store.entities()}
        result = Merged()
        try:
            self._add_all(pack, result)
        finally:
            # 途中で失敗しても、足せた分は書き出す
            self._publish(result)
        result.entities = [
            e.name for e in self._store.entities() if normalize_name(e.name) not in before
        ]
        return result

    def _publish(self, result: Merged) -> None:
        """足した主張と置いたまとめを、まとめて書き出す。

        Args:
            result: 結果。失敗したときの 1 行を書き足す。
        """
        message = f"merge {result.added} claims"
        notes, self._unpublished = self._unpublished, {}
        warnings = [
            self._publisher.publish_docs(notes, message) if notes else None,
            self._publisher.publish(self._store.snapshot(with_calls=False), message)
            if result.added
            else None,
        ]
        result.warnings += [warning for warning in warnings if warning]

    def _add_all(self, pack: _Pack, result: Merged) -> None:
        """足す先に無い主張を足し、元と違うものを挙げる。

        Args:
            pack: 渡された中身と、足す先の様子。足したら書き足す。
            result: 結果。書き足す。
        """
        claims, opened = pack.claims, pack.opened
        older = {claim.supersedes for claim in claims.values()}
        for head in claims.values():
            if head.id in older:
                continue
            if head.closed_at is None and _key(head) in opened:
                result.same += 1
                for rest in _chain(head, claims)[1:]:
                    number = opened.get(_key(rest))
                    if number is not None and _key(rest) not in pack.current:
                        result.changed.append(
                            tr(t"元の {headline(head)}\n  {_difference(head, rest, number)}")
                        )
                continue
            old = _first_known(_chain(head, claims), pack.known, pack.current)
            if old is not None:
                why = _difference(head, old, opened.get(_key(old)))
                result.changed += [tr(t"元の {headline(head)}\n  {why}")] if why else []
            elif head.closed_at is None and self._add(head, pack, result):
                result.added += 1

    def _add(self, claim: Claim, pack: _Pack, result: Merged) -> bool:
        """主張を 1 件足す。似た主張に断られると分かっているものの文書は置かない。

        Args:
            claim: 元で有効な主張。
            pack: 渡された中身と、足す先の様子。足したら書き足す。
            result: 結果。書き足す。

        Returns:
            足せたら真。
        """
        if claim.scope not in pack.texts:
            pack.texts[claim.scope] = self._store.open_texts(claim.scope)
        words = set(compared(claim.text)[1])
        similar = {
            n
            for n, text in pack.texts[claim.scope].items()
            if word_dice(words, compared(text)[1]) >= SIMILAR
        }
        dropped: list[str] = []
        request = self._request(
            claim,
            pack,
            similar & pack.theirs,
            dropped,
            place=similar <= pack.theirs and len(claim.cites) <= MAX_ITEMS,
        )
        if claim.kind == "inference" and not request.based_on:
            # 根拠の無い推論は remember が断る（ADR 0035）。足す側で取れる手を、merge の言葉で挙げる
            result.refused.append(tr(t"元の {headline(claim)}\n  {_no_basis(claim, pack.claims)}"))
            return False
        reply = self._remember(CALLER, request, check_originals=False, publish=False)
        if not reply.ok:
            result.refused.append(tr(t"元の {headline(claim)}\n  足す先の返事: {reply.text}"))
            return False
        result.dropped += dropped
        self._note_added(claim, pack)
        return True

    def _note_added(self, claim: Claim, pack: _Pack) -> None:
        """足した主張の番号と対象を、足す先の様子に書き足す。

        Args:
            claim: 足した主張。
            pack: 足す先の様子。書き足す。
        """
        texts = self._store.open_texts(claim.scope)
        # 足すあいだは置き場のロックを持っているので、増えた主張は、いま足した 1 件だけ
        for number in texts.keys() - pack.texts[claim.scope].keys():
            pack.opened[_key(claim)] = number
            pack.theirs.add(number)
        pack.texts[claim.scope] = texts
        pack.names |= {normalize_name(pack.entities[i].name) for i in claim.about}

    def _request(
        self, claim: Claim, pack: _Pack, distinct: Iterable[int], dropped: list[str], *, place: bool
    ) -> RememberRequest:
        """覚えるの入力を作る。

        Args:
            claim: 元で有効な主張。
            pack: 渡された中身と、足す先の様子。
            distinct: 似ているが別物の、足す先の主張の番号。
            dropped: 外した引用と根拠。書き足す。
            place: 真なら、出所の文書を足す先に置く。偽なら、断られると分かっているので置かない。

        Returns:
            入力。根拠は、元で有効で、足す先にも同じ主張があるものだけ。
        """
        sources = []
        for cite in claim.cites:
            given = pack.locators[cite.source]
            locator = self._locator(given, pack.originals) if place else given
            if locator is None:
                dropped.append(tr(t"元の {headline(claim)}\n  引用: {given}"))
            else:
                sources.append({"locator": locator, "quote": cite.quote, "at": cite.at})
        based_on = []
        for basis in claim.based_on:
            base = pack.claims[basis.claim]
            number = pack.opened.get(_key(base))
            if number is not None and base.closed_at is None:
                based_on.append({"claim": f"c{number}", "effect": basis.effect})
            else:
                dropped.append(tr(t"元の {headline(claim)}\n  根拠: 元の c{basis.claim}"))
        return RememberRequest(
            text=claim.text,
            kind=claim.kind,
            sources=sources,
            about=[_about(pack.entities[i], pack.names) for i in claim.about],
            scope=claim.scope,
            valid_from=claim.valid_from,
            recheck_days=claim.recheck_days,
            based_on=based_on,
            distinct_from=[f"c{n}" for n in sorted(distinct)],
        )

    def _locator(self, locator: str, originals: DocReader) -> str | None:
        """出所が指す文書を足す先に置き、足す先での場所を返す。

        渡された番号（`doc:d12`）は足す先では別の文書を指すので、足す先の番号に書き換える。

        Args:
            locator: 元での場所。
            originals: 渡された文書。

        Returns:
            足す先での場所。渡された中に無い文書を指すものは None（足す先の別の文書を指してしまうより、出所が減るほうがよい）。

        Raises:
            OSError: 書けないとき。
        """
        number = doc_number(locator)
        if number is None:
            if is_url(locator):
                self._place_originals(locator, originals)
            return locator
        meta, body = originals.meta(number), originals.body(number)
        if meta is None or body is None:
            return None
        origin = clean_origin(meta.origin)
        if is_url(origin):
            # 前の版では、URL の原文を番号で引けた。手で直した 1 行目の取得元も、出所と同じ形にそろえて照らす
            return self._locator(origin, originals)
        return doc_locator(self._place(meta, body))

    def _place_originals(self, url: str, originals: DocReader) -> None:
        """URL の原文を、足す先の最新より新しくて中身の違うものだけ置く。

        足す先の最新より古い原文を置くと、最新の原文が古くなり、足す先の主張に「引用が今の文書に無い」の印が付く。
        サーバーが取れた原文があるとき（消した原文の痕跡を含む）に渡された原文（given）を置かないのと、変換サービスが
        返したエラーページなどを原文に数えないのは、fetch_doc と同じ。

        Args:
            url: 取得元。
            originals: 渡された文書。
        """
        texts = Texts(self._docs)
        for number in reversed(list(Texts(originals).originals(url))):
            meta, body = originals.meta(number), originals.body(number)
            if meta is None or body is None:
                continue
            mine = [m for n in texts.originals(url) if (m := texts.meta(n)) is not None]
            if meta.via == "given" and (
                any(m.via != "given" for m in mine) or fetched_gone(self._store, url)
            ):
                continue
            if mine and (
                meta.updated_at <= mine[0].updated_at or self._docs.body(mine[0].id) == body
            ):
                continue
            self._create(meta, body)

    def _place(self, meta: DocMeta, body: str) -> int:
        """まとめか、URL でない資料を置く。同じもの（種類・題・そろえた取得元・本文が同じ）があれば、それを使う。

        Args:
            meta: 渡された文書の欄。
            body: 本文。

        Returns:
            足す先での番号。
        """
        origin = clean_origin(meta.origin)
        for number in self._docs.by_origin(origin) if origin else self._docs.notes():
            mine = self._docs.meta(number)
            same = mine is not None and (mine.kind, mine.title) == (meta.kind, meta.title)
            if same and self._docs.body(number) == body:
                return number
        return self._create(meta, body)

    def _create(self, meta: DocMeta, body: str) -> int:
        """文書を足す先の新しい番号で置く。取得元は、置くときと引くときで同じ形にそろえる。まとめは、あとで書き出しにも写す。

        Args:
            meta: 渡された文書の欄。
            body: 本文。

        Returns:
            足す先での番号。
        """
        made = self._docs.create(
            kind=meta.kind,
            title=meta.title,
            origin=clean_origin(meta.origin),
            via=meta.via,
            at=meta.updated_at,
            body=body,
        )
        text = self._docs.file_text(made.id)
        if made.kind == "note" and text is not None:
            self._unpublished[made.id] = text
        return made.id


def _about(entity: Entity, names: set[str]) -> str | dict[str, str]:
    """対象を、足す先の名前か、新しく作る形にする。

    ponytail: 新しく作る対象に元の別名は足さない（別名のある対象は実データで 4 つ）。元の別名が足す先の別の対象の名前と
    重なることがあり、合わせると別物が 1 つになって戻せない。困ったら alias_of で足す

    Args:
        entity: 渡された対象。
        names: 足す先の対象の名前と別名（そろえた形）。

    Returns:
        名前が足す先の名前か別名にあればその名前、無ければ名前と定義。
    """
    if normalize_name(entity.name) in names:
        return entity.name
    return {"name": entity.name, "definition": entity.definition}


def _no_basis(claim: Claim, claims: Mapping[int, Claim]) -> str:
    """根拠をひとつも足せない推論について、根拠ごとの理由と直し方の文を作る。

    Args:
        claim: 元の推論。
        claims: 元の主張の番号から主張への対応。

    Returns:
        1 行。根拠ごとに、元で閉じている（置き換えた先があればその番号）か、足す先に足せていないかを書く。
    """
    successors = {c.supersedes: c.id for c in claims.values() if c.supersedes is not None}
    why = []
    for basis in claim.based_on:
        # 渡された中に無い主張を指す根拠は、足す前の検査（snapshot_problems）が断っている
        base = claims[basis.claim]
        if base.closed_at is not None:
            after = successors.get(base.id)
            why.append(
                tr(t"元の c{base.id} は元で閉じている")
                + (tr(t"（元の c{after} に置き換え）") if after else "")
            )
        else:
            why.append(tr(t"元の c{base.id} を足す先に足せていない"))
    return tr(
        t"根拠の無い推論になるので足さない（{tr('、').join(why)}）。",
        "根拠が閉じた推論は元で見直してから、足せていない根拠は先にそれを直してから、書き出し直す",
    )


def _chain(head: Claim, claims: Mapping[int, Claim]) -> list[Claim]:
    """置き換えの列を、新しい順に返す。

    Args:
        head: 列のいちばん新しい主張。
        claims: 番号から主張への対応。

    Returns:
        head と、その前の主張。
    """
    found = [head]
    while (older := found[-1].supersedes) is not None:
        found.append(claims[older])
    return found


def _first_known(chain: Sequence[Claim], known: set[Key], current: set[Key]) -> Claim | None:
    """足す先にある（閉じたものを含む）主張のうち、いちばん新しいものを返す。

    Args:
        chain: 置き換えの列（新しい順）。
        known: 足す先の主張。
        current: 元で有効な主張。前の版と同じ本文の主張が別の列で有効なら、そちらで扱う。

    Returns:
        足す先にある主張。無ければ None。
    """
    head = chain[0]
    return next(
        (
            claim
            for claim in chain
            if _key(claim) in known
            and (_key(claim) not in current or (claim is head and head.closed_at is None))
        ),
        None,
    )


def _difference(head: Claim, old: Claim, number: int | None) -> str:
    """元と足す先の違いを、人に見せる文にする。

    Args:
        head: 元の、いちばん新しい主張。
        old: 足す先にある版。
        number: old の足す先での番号。閉じてあれば None。

    Returns:
        文。元でも足す先でも閉じているなら空。
    """
    if number is None:
        return "" if head.closed_at is not None else tr("足す先で閉じてある（前の版を含む）")
    if head.closed_at is not None:
        why = tr(t"{flat(head.close_reason or '')}、{head.valid_to}")
        return tr(t"元では閉じた（{why}）。足す先の c{number} は有効なまま（{flat(old.text)}）")
    why = flat(old.close_reason or "")
    return tr(
        t"元では新しい版になった（{why}）。足す先の c{number} は前の版のまま（{flat(old.text)}）"
    )


def _key(claim: Claim) -> Key:
    """同じ主張かを見る組を返す（remember の same_exists と同じ見方）。

    Args:
        claim: 主張。

    Returns:
        範囲（空なら common）と、空白を落とした本文。
    """
    return claim.scope.strip() or "common", squash(claim.text)
