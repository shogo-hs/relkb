"""覚える。決まりを守った主張だけを保存先に入れる（ADR 0005）。"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date

from relkb.application.services.checks import Reader, check_docs, record_rejection, successor
from relkb.application.services.embeddings import embed_one
from relkb.application.services.quotes import (
    NUMBERS,
    NUMBERS_ADVICE,
    OLD_NUMBERS,
    OLD_NUMBERS_ADVICE,
    Texts,
    check_quotes,
    stray_in_originals,
)
from relkb.application.services.replies import (
    Caller,
    Clock,
    Reply,
    definition,
    dependents_line,
    flat,
    headline,
    local_now,
    wrap,
)
from relkb.domain.entities.records import (
    Basis,
    Claim,
    Entity,
    NewAlias,
    NewCall,
    NewCitation,
    NewClaim,
    NewEntity,
)
from relkb.domain.services.documents import locator_problems
from relkb.domain.services.freshness import all_dependents
from relkb.domain.services.ranking import compared, name_likeness, word_dice
from relkb.domain.services.rules import (
    MAX_ITEMS,
    MAX_NAME,
    Problem,
    Rejected,
    claim_problems,
    count_problems,
    definition_problem,
    is_entity_id,
    length_problems,
    name_problem,
    refuse,
    shown,
)
from relkb.domain.services.tokenize import claim_index
from relkb.domain.value_objects.dates import to_stamp
from relkb.domain.value_objects.names import normalize_name
from relkb.i18n import tr
from relkb.ports.outbound.doc_store import DocStore
from relkb.ports.outbound.embedder import Embedder
from relkb.ports.outbound.publisher import Publisher
from relkb.ports.outbound.store import Store

# しきい値は仮の値。実際の主張で測ってから決める
SIMILAR = 0.6  # これ以上似た有効な主張があれば止める
NEAR = 0.3  # これ以上なら、止めずに「近い主張」として見せる
ENTITY_NEAR = 0.5  # これ以上似た名前の対象を、unknown_entity の候補に出す
# 返事に並べる、近い主張・似た対象の件数（似た主張は、distinct_from に渡せるだけ全部を並べる）
MAX_LISTED = 3
PROCEDURE_RECHECK_DAYS = 180


@dataclass(frozen=True)
class RememberRequest:
    """「覚える」の入力。"""

    text: str
    kind: str
    # 各要素は {locator, quote, at}。quote は原文のまま。at を省くと今日
    sources: Sequence[Mapping[str, str]]
    # 既にある対象の名前・別名・`e3`。新しく作るなら {name, definition}。
    # 既にある対象に別名を足すなら {name, alias_of: "e3"}
    about: Sequence[str | Mapping[str, str]] = ()
    scope: str = "common"
    valid_from: str | None = None
    # 事実は必須。手順は省くと 180 日。決定と教訓は省くと期限なし
    recheck_days: int | None = None
    # 各要素は {claim: "c5", effect: "何に効いたか"}
    based_on: Sequence[Mapping[str, str]] = ()
    replaces: str | None = None
    replace_reason: str | None = None
    was_wrong: bool = False
    distinct_from: Sequence[str] = ()


@dataclass(frozen=True)
class _AliasOf:
    """about で渡された、既にある対象に足す別名。足す先は、渡された文字列のまま持つ。"""

    name: str
    target: str


@dataclass(frozen=True)
class _Draft:
    """入力だけで分かる検査を通り、形をそろえた主張。"""

    kind: str
    text: str
    scope: str
    valid_from: str
    recheck_days: int | None
    cites: tuple[NewCitation, ...]
    about: tuple[str | NewEntity | _AliasOf, ...]
    based_on: tuple[Basis, ...]
    replaces: int | None
    replace_reason: str | None
    was_wrong: bool
    distinct_from: tuple[int, ...]


class _Reader(Reader):
    """「覚える」の入力を読む。共通の読み方に、対象の読み方を足す。"""

    def about(
        self, items: Sequence[str | Mapping[str, str]]
    ) -> tuple[str | NewEntity | _AliasOf, ...]:
        """対象を読む。

        Args:
            items: 入力の about。

        Returns:
            既にある対象を指す文字列か、これから作る対象か、既にある対象に足す別名。
        """
        result: list[str | NewEntity | _AliasOf] = []
        for item in items:
            if isinstance(item, str):
                result.append(item)
                continue
            name = item.get("name", "").strip()
            if "alias_of" in item:
                target = item["alias_of"]
                found = [name_problem(name)]
                if not is_entity_id(target):
                    found.append(
                        Problem(
                            "bad_value",
                            tr(
                                "alias_of には、別名を足す対象の id を e3 の形で渡す",
                                t"（受け取った値: {shown(flat(target))}）",
                            ),
                        )
                    )
                result.append(_AliasOf(name, target))
            else:
                entity = NewEntity(name, item.get("definition", ""))
                found = [name_problem(entity.name), definition_problem(entity.definition)]
                result.append(entity)
            self.problems += [problem for problem in found if problem is not None]
        return tuple(result)


def _read(request: RememberRequest, today: date, *, check_originals: bool) -> _Draft:
    """入力を読み、入力だけで分かる不備があれば全部まとめて断る。

    Args:
        request: 入力。
        today: 今日。
        check_originals: 偽なら、出所の場所の形（前の版で覚えた主張のため）と、distinct_from の件数を確かめない。

    Returns:
        形をそろえた主張。

    Raises:
        Rejected: 不備があるとき。
    """
    reader = _Reader(today)
    recheck_days = request.recheck_days
    if recheck_days is None and request.kind == "procedure":
        recheck_days = PROCEDURE_RECHECK_DAYS
    draft = _Draft(
        kind=request.kind,
        text=request.text.strip(),
        scope=request.scope.strip() or "common",
        valid_from=reader.day(request.valid_from),
        recheck_days=recheck_days,
        cites=reader.citations(request.sources),
        about=reader.about(request.about),
        based_on=tuple(
            Basis(reader.claim_id(basis.get("claim", "")), basis.get("effect", ""))
            for basis in request.based_on
        ),
        replaces=reader.claim_id(request.replaces) if request.replaces else None,
        # retire の理由と同じく、前後の空白を落として数え、落とした形で保存する
        replace_reason=(request.replace_reason or "").strip() or None,
        was_wrong=request.was_wrong,
        distinct_from=tuple(reader.claim_id(value) for value in request.distinct_from),
    )
    reader.problems += claim_problems(
        kind=draft.kind,
        text=draft.text,
        recheck_days=draft.recheck_days,
        # 場所の無い出所は、引用が無いのと同じに扱う
        quotes=[cite.quote if cite.locator else "" for cite in draft.cites],
        effects=[basis.effect for basis in draft.based_on],
    )
    reader.problems += length_problems(
        quotes=[cite.quote for cite in draft.cites],
        locators=[cite.locator for cite in draft.cites],
        reasons=[draft.replace_reason or ""],
        effects=[basis.effect for basis in draft.based_on],
        scopes=[draft.scope],
    )
    if check_originals:
        reader.problems += locator_problems(cite.locator for cite in draft.cites)
    reader.problems += count_problems(
        sources=request.sources,
        about=request.about,
        based_on=request.based_on,
        distinct_from=request.distinct_from if check_originals else (),
    )
    if request.replaces and not (draft.replace_reason and request.valid_from):
        reader.problems.append(
            Problem(
                "no_reason",
                tr(
                    "replaces を使うときは、置き換えの理由（replace_reason）と、",
                    "いつ変わったか（valid_from）を渡す",
                ),
            )
        )
    if request.was_wrong and not request.replaces:
        reader.problems.append(
            Problem("bad_value", tr("was_wrong は、replaces で置き換える主張があるときだけ使う"))
        )
    reader.check()
    return draft


class RememberClaim:
    """「覚える」のユースケース。"""

    def __init__(
        self,
        store: Store,
        publisher: Publisher,
        docs: DocStore,
        clock: Clock = local_now,
        embedder: Embedder | None = None,
    ) -> None:
        """使う保存先と書き出し先を受け取る。

        Args:
            store: 保存先。
            publisher: テキストの書き出し先。
            docs: 文書の置き場。出所の `doc:d12` が今ある文書を指すかと、引用が本文にあるかを確かめる。
            clock: 今の日時を返す関数。
            embedder: 埋め込みモデル。あれば、本文の埋め込みを主張と一緒に入れる。
        """
        self._store = store
        self._publisher = publisher
        self._docs = docs
        self._clock = clock
        self._embedder = embedder

    def __call__(
        self,
        caller: Caller,
        request: RememberRequest,
        *,
        check_originals: bool = True,
        publish: bool = True,
    ) -> Reply:
        """主張を覚える。決まりに反していれば、保存先を変えずに断る。

        Args:
            caller: 呼んだ相手。
            request: 入力。
            check_originals: 偽なら、出所の場所の形と、文書があるか・引用が本文にあるかを確かめない（別の relkb が覚えた
                主張を足すとき。取り込みと同じで、原文の無い古い主張が入らなくならないようにする。ADR 0030）。
                足すときは似た主張を全部照らしてから渡すので、distinct_from の件数も限らず、残りの似た主張で必ず断る。
            publish: 偽なら、テキストに書き出さない（続けて何件も覚える側が、終わりに 1 回で書き出す）。

        Returns:
            覚えた主張の id。断るときは、理由の名前と直し方。
        """
        now = self._clock()

        def call(outcome: str) -> NewCall:
            # 断ったときだけ、覚えようとした本文を残す（断ったのが正しかったかを読み返すため）。
            # 覚えた主張は WROTE でたどれるので、成功したときは入れない
            query = None if outcome == "ok" else request.text
            return NewCall(caller.client, "remember", to_stamp(now), query, outcome)

        try:
            draft = _read(request, now.date(), check_originals=check_originals)
            # 保存先を見て分かる不備は、決まった順に検査して最初の 1 つで止める
            if check_originals:
                check_docs(self._docs, draft.cites)
                check_quotes(self._docs, draft.cites, now.tzinfo)
            old = self._check_claims(draft)
            entities = self._store.entities()
            about, aliases = _resolve(draft.about, entities)
            near = self._check_similar(draft, limited=check_originals)
        except Rejected as rejected:
            return record_rejection(self._store, call, rejected)

        # 既にある対象は、この呼び出しで足す別名を足した形にする（足した別名でも探して当たるように）
        known = {
            entity.id: replace(
                entity,
                aliases=(*entity.aliases, *(a.name for a in aliases if a.entity == entity.id)),
            )
            for entity in entities
        }
        embedding, warnings = self._embed(draft.text)
        replaced_valid_to = None
        if old is not None:
            # 最初から誤りだった主張は、正しかった期間を空にする
            replaced_valid_to = old.valid_from if draft.was_wrong else draft.valid_from
        claim = NewClaim(
            kind=draft.kind,
            text=draft.text,
            scope=draft.scope,
            valid_from=draft.valid_from,
            recorded_at=to_stamp(now),
            recheck_days=draft.recheck_days,
            text_index=claim_index(
                draft.text, [known[e] if isinstance(e, int) else e for e in about]
            ),
            cites=draft.cites,
            about=tuple(about),
            based_on=draft.based_on,
            replaces=draft.replaces,
            replace_reason=draft.replace_reason,
            replaced_valid_to=replaced_valid_to,
            embedding=embedding,
            aliases=aliases,
            reindexed=self._reindexed(known, aliases),
        )
        claim_id = self._store.remember(claim, call("ok"))
        if publish:
            # 保存先に入れたあとで書き出す。書き出しに失敗しても、覚えたことは変わらない
            warning = self._publisher.publish(
                self._store.snapshot(with_calls=False), f"remember c{claim_id}"
            )
            warnings += [warning] if warning else []
        if check_originals:
            stray, dated = stray_in_originals(
                Texts(self._docs), draft.text, [cite.locator for cite in draft.cites]
            )
            warnings += (
                [f"⚠ {tr(NUMBERS)}: {tr('、').join(stray)}{tr(NUMBERS_ADVICE)}"] if stray else []
            )
            warnings += (
                [f"⚠ {tr(OLD_NUMBERS)}: {tr('、').join(dated)}{tr(OLD_NUMBERS_ADVICE)}"]
                if dated
                else []
            )
        added = [
            tr(t"e{a.entity}（{known[a.entity].name}）に別名 {a.name} を足した") for a in aliases
        ]
        lines = self._success(claim_id, draft, near, warnings, added)
        return Reply(ok=True, text="\n".join(lines))

    def _embed(self, text: str) -> tuple[tuple[float, ...] | None, list[str]]:
        """本文の埋め込みを計算する。

        Args:
            text: 覚える本文。

        Returns:
            埋め込み（埋め込みモデルが無いか、計算に失敗したら None）と、返事に添える行。
        """
        if self._embedder is None:
            return None, []
        embedding = embed_one(self._embedder, text)
        if embedding is None:
            # 任意の機能の失敗で、覚えられなくならないようにする
            return None, [
                tr("埋め込みを計算できなかったので、埋め込み無しで覚えた（次の起動でそろう）")
            ]
        return tuple(embedding), []

    def _check_claims(self, draft: _Draft) -> Claim | None:
        """入力が指す主張（置き換える先・根拠・別物）を確かめる。

        Args:
            draft: 覚えようとしている主張。

        Returns:
            置き換える先の主張。置き換えでなければ None。

        Raises:
            Rejected: 無い主張を指している・置き換える先や根拠が閉じている・日付が前後しているとき。
        """
        refs = [basis.claim for basis in draft.based_on] + list(draft.distinct_from)
        if draft.replaces is not None:
            refs.append(draft.replaces)
        known = {claim.id: claim for claim in self._store.claims(refs)}
        missing = [f"c{claim_id}" for claim_id in dict.fromkeys(refs) if claim_id not in known]
        if missing:
            raise refuse("not_found", tr(t"{tr('・').join(missing)} という主張は無い"))
        old = known[draft.replaces] if draft.replaces is not None else None
        if old is not None and old.closed_at is not None:
            raise refuse(
                "already_closed",
                tr(t"c{old.id} は既に閉じている。{successor(self._store, old.id)}"),
            )
        if old is not None and not draft.was_wrong and draft.valid_from < old.valid_from:
            raise refuse(
                "bad_date",
                tr(
                    t"valid_from は、置き換える主張の valid_from（{old.valid_from}）以降にする。",
                    "最初から誤りだったのなら was_wrong を真にする",
                ),
            )
        for basis in draft.based_on:
            if basis.claim == draft.replaces:
                raise refuse(
                    "closed_basis",
                    tr(
                        t"c{basis.claim} は、この呼び出しで置き換えて閉じる主張なので、根拠にできない"
                    ),
                )
            if known[basis.claim].closed_at is not None:
                raise refuse(
                    "closed_basis",
                    tr(
                        t"根拠の c{basis.claim} は閉じている。{successor(self._store, basis.claim)}"
                    ),
                )
        return old

    def _reindexed(
        self, known: Mapping[int, Entity], aliases: Sequence[NewAlias]
    ) -> tuple[tuple[int, str], ...]:
        """別名を足す対象についての主張の、全文検索用のコピーを作り直す（足した別名でも当たるように）。

        Args:
            known: 既にある対象。別名を足す対象は、足したあとの形。
            aliases: 足す別名。

        Returns:
            主張の id と、作り直したコピー。閉じた主張も含む。別名を足さないなら空。
        """
        if not aliases:
            return ()
        ids = sorted({i for alias in aliases for i in self._store.claims_about(alias.entity)})
        return tuple(
            (claim.id, claim_index(claim.text, [known[i] for i in claim.about]))
            for claim in self._store.claims(ids)
        )

    def _check_similar(self, draft: _Draft, *, limited: bool) -> list[Claim]:
        """同じ範囲に、同じ主張や似た主張が無いかを確かめる。

        Args:
            draft: 覚えようとしている主張。
            limited: 真なら、distinct_from に渡せる件数に限りがある。

        Returns:
            止めるほどではないが近い主張（最大 3 件）。「X を使う」と「X を使わない」のような
            短い矛盾は似た主張の判定をすり抜けるので、止めずに見せて確かめさせる。
            limited なら、distinct_from に渡せる件数（MAX_ITEMS）だけ似た主張を確かめてあれば、残りの似た主張もここに入れる。
            同じ形の主張が多い範囲で、断りのとおりに直しても覚えられなくなるのを防ぐ。

        Raises:
            Rejected: 同じ本文の主張があるとき（same_exists）と、似た主張があるとき（similar_exists）。
        """
        texts = self._store.open_texts(draft.scope)
        if draft.replaces is not None:
            texts.pop(draft.replaces, None)
        mine, tokens = compared(draft.text)
        forms = {claim_id: compared(text) for claim_id, text in texts.items()}
        same = [claim_id for claim_id, (squashed, _) in forms.items() if squashed == mine]
        if same:
            raise refuse(
                "same_exists",
                tr(
                    t"同じ範囲に、同じ本文の有効な主張がある（c{min(same)}）。覚え直さなくてよい。",
                    "今も正しいと確かめ直したのなら recheck を使う",
                ),
            )
        # ponytail: 範囲の中の有効な主張を全部比べる。1 つの範囲が数万件になって遅くなったら、
        # 探すのと同じ方法で候補を絞ってから比べる
        words = set(tokens)
        ranked = sorted(
            (-word_dice(words, theirs), claim_id) for claim_id, (_, theirs) in forms.items()
        )
        scored = [
            (score, claim_id) for score, claim_id in ranked if claim_id not in draft.distinct_from
        ]
        similar = [claim_id for score, claim_id in scored if -score >= SIMILAR]
        checked = sum(-score >= SIMILAR for score, _ in ranked) - len(similar)
        # 一度に全部見せる。先に渡された分と合わせて、次の呼び出しで distinct_from に渡せる件数まで
        similar = similar[: max(0, MAX_ITEMS - checked) if limited else MAX_ITEMS]
        if similar:
            raise refuse(
                "similar_exists",
                tr(
                    "同じ範囲に似た有効な主張がある。置き換えるなら replaces に、",
                    "別のことを言っているなら distinct_from に、下に並ぶ id を全部入れる。",
                    "同じ内容を確かめ直したのなら recheck を使う",
                ),
                content=[headline(claim) for claim in self._store.claims(similar)],
            )
        return self._store.claims(
            [claim_id for score, claim_id in scored if -score >= NEAR][:MAX_LISTED]
        )

    def _success(
        self,
        claim_id: int,
        draft: _Draft,
        near: Sequence[Claim],
        warnings: Sequence[str],
        added: Sequence[str],
    ) -> list[str]:
        """覚えたあとの返事の行を作る。

        Args:
            claim_id: 覚えた主張の id。
            draft: 覚えた主張。
            near: 近い主張。
            warnings: 添える知らせ（書き出しや埋め込みの計算に失敗したとき・数値が原文に無いとき）。
            added: 別名を足したことを知らせる行（対象の名前を含むので、タグの中に入れる）。

        Returns:
            返事の行。
        """
        lines = [tr(t"c{claim_id} を覚えた")]
        if draft.replaces is not None:
            lines.append(tr(t"c{draft.replaces} を閉じて置き換えた"))
            lines += dependents_line(
                draft.replaces, all_dependents(draft.replaces, self._store.dependents)
            )
        if added:
            lines += wrap(added)
        lines += warnings
        if near:
            lines.append(
                tr(t"近い主張がある（近い順に {MAX_LISTED} 件まで）。食い違っていないかを確かめる:")
            )
            lines += wrap([headline(claim) for claim in near])
        return lines


def _candidates(names: Sequence[str], entities: Sequence[Entity]) -> list[str]:
    """一致しなかった名前に似た対象を、候補として選ぶ。

    Args:
        names: 一致しなかった名前。
        entities: 既にある対象。

    Returns:
        似ている度合い（名前と別名のうち最も似たもの）が ENTITY_NEAR 以上の対象の定義の行。
        似ている順（同じなら id の小さい順）に MAX_LISTED 件まで。
    """
    # 名前の上限より長いところは、似ているかを変えない。長い値を、対象の数だけそろえ直さない
    heads = [name[:MAX_NAME] for name in names]
    scored = []
    for entity in entities:
        score = max(
            name_likeness(name, known) for name in heads for known in (entity.name, *entity.aliases)
        )
        if score >= ENTITY_NEAR:
            scored.append((-score, entity.id, entity))
    return [definition(entity) for _, _, entity in sorted(scored)[:MAX_LISTED]]


def _resolve(
    about: Sequence[str | NewEntity | _AliasOf], entities: Sequence[Entity]
) -> tuple[list[int | NewEntity], tuple[NewAlias, ...]]:
    """対象の名前を、既にある対象に結び付ける。まとめるのは、名前が一致したときだけ。

    Args:
        about: 既にある対象を指す文字列か、これから作る対象か、既にある対象に足す別名。
        entities: 既にある対象。

    Returns:
        渡された順の対象（既にある対象は id。同じ対象は 1 つにまとめる）と、足す別名
        （その対象の名前か別名と既に一致するものは除く）。

    Raises:
        Rejected: 別名を足す先の対象が無いとき（not_found）、名前が既にある対象と一致しないとき
            （unknown_entity。似た対象の候補を付ける）と、新しく作る名前や足す別名が、別の対象の
            名前・別名と重なるとき（name_taken）。
    """
    by_name = {
        normalize_name(name): entity
        for entity in entities
        for name in (entity.name, *entity.aliases)
    }
    # 名前でも `e3` の形でも、全角半角と大文字小文字をそろえて引く（主張の id と同じ）
    by_id = {f"e{entity.id}": entity for entity in entities}
    missing = [
        shown(flat(item.target))
        for item in about
        if isinstance(item, _AliasOf) and normalize_name(item.target) not in by_id
    ]
    if missing:
        raise refuse("not_found", tr(t"{tr('・').join(dict.fromkeys(missing))} という対象は無い"))
    resolved: dict[str, int | NewEntity] = {}
    # この呼び出しで増える名前と、その持ち主（別名なら足す先の `e3`、新しい対象なら渡された位置）
    owners: dict[str, str] = {}
    aliases: dict[str, NewAlias] = {}
    unknown, taken = [], []
    for position, item in enumerate(about):
        if isinstance(item, str):
            entity = by_name.get(normalize_name(item)) or by_id.get(normalize_name(item))
            if entity is None:
                unknown.append(item)
            else:
                resolved[f"e{entity.id}"] = entity.id
            continue
        key = normalize_name(item.name)
        owner = normalize_name(item.target) if isinstance(item, _AliasOf) else f"#{position}"
        existing = by_name.get(key)
        if existing is not None and f"e{existing.id}" != owner:
            taken.append(tr(t"{shown(item.name)}（e{existing.id}）"))
        elif owners.setdefault(key, owner) != owner:
            taken.append(tr(t"{shown(item.name)}（同じ呼び出しの中で重なっている）"))
        elif isinstance(item, NewEntity):
            resolved[key] = item
        else:
            resolved[owner] = by_id[owner].id
            if existing is None:
                aliases[key] = NewAlias(by_id[owner].id, item.name)
    _refuse_unresolved(unknown, taken, entities)
    return list(resolved.values()), tuple(aliases.values())


def _refuse_unresolved(
    unknown: Sequence[str], taken: Sequence[str], entities: Sequence[Entity]
) -> None:
    """結び付けられなかった対象があれば断る。

    Args:
        unknown: 既にある対象と一致しなかった名前。
        taken: 別の対象の名前・別名と重なった名前（重なった相手つき）。
        entities: 既にある対象（候補を選ぶのに使う）。

    Raises:
        Rejected: 一致しない名前があるとき（unknown_entity。先に確かめる）と、重なった名前があるとき（name_taken）。
    """
    if unknown:
        raise refuse(
            "unknown_entity",
            tr(
                t"{tr('・').join(shown(flat(name)) for name in unknown)} という対象は無い。",
                "既にある対象の名前か別名を渡すか、同じものを指すなら、その対象の別名として ",
                '{name, alias_of: "e3"} で足すか、新しく作るなら {name, definition} を渡す',
            ),
            content=_candidates(unknown, entities),
        )
    if taken:
        raise refuse(
            "name_taken",
            tr(
                t"{tr('・').join(taken)} は既にある対象の名前か別名と重なる。",
                "同じ対象なら、その名前を文字列で渡す",
            ),
        )
