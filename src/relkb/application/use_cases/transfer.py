"""取り込む（ADR 0007）。テキストの書き出しから、保存先を作り直す。書き出す中身を対象で絞る（ADR 0030）。"""

from collections.abc import Callable, Iterable, Sequence
from dataclasses import replace
from datetime import date

from relkb.domain.entities.records import Claim, Snapshot
from relkb.domain.services.documents import doc_number
from relkb.domain.services.rules import snapshot_problems
from relkb.domain.services.tokenize import claim_index
from relkb.domain.value_objects.names import is_url, normalize_name
from relkb.i18n import tr
from relkb.ports.outbound.doc_store import DocReader
from relkb.ports.outbound.store import Store


class ImportRefusedError(Exception):
    """取り込むテキストが決まりを守っていないときに送出する。"""

    def __init__(self, problems: list[str]) -> None:
        """外れている点を持たせる。

        Args:
            problems: 外れている点。どの行（番号）かを含む。
        """
        super().__init__("\n".join(problems))
        self.problems = problems


class UnknownEntityError(Exception):
    """絞る対象の名前が、どの対象の名前・別名・id とも一致しないときに送出する。文は候補を含む。"""


def _chosen(snapshot: Snapshot, names: Sequence[str]) -> tuple[set[int], set[int]]:
    """対象で選んだ主張の id を返す。

    Args:
        snapshot: 保存先の中身の全部。
        names: 対象の名前・別名・id（`e3`）。remember の about と同じく、そろえた形が一致したものだけを選ぶ。

    Returns:
        対象で選んだ主張の id と、そこから根拠の入らない推論を外した、書き出す主張の id の組。

    Raises:
        UnknownEntityError: 一致する対象の無い名前があるとき。
    """
    known = {
        normalize_name(name): entity.id
        for entity in snapshot.entities
        for name in (f"e{entity.id}", *entity.aliases, entity.name)
    }
    unknown = [name for name in names if normalize_name(name) not in known]
    if unknown:
        near = [
            entity.name
            for entity in snapshot.entities
            if any(normalize_name(name) in normalize_name(entity.name) for name in unknown)
        ]
        raise UnknownEntityError(
            tr(t"{tr('・').join(unknown)} という対象は無い")
            + (tr(t"。名前に含む対象: {tr('、').join(near)}") if near else "")
        )
    wanted = {known[normalize_name(name)] for name in names}
    successors = {c.supersedes: c.id for c in snapshot.claims if c.supersedes is not None}
    ids = {claim.id for claim in snapshot.claims if wanted & set(claim.about)}
    # 選ばなかった主張に置き換わった主張は外す（対象を付け替えただけかもしれず、閉じたとは言えない）
    while moved := {i for i in ids if i in successors and successors[i] not in ids}:
        ids -= moved
    picked = set(ids)
    # 根拠をみな外すと根拠の無い推論になり、足す先で断られる（ADR 0035）。その上に積んだ推論も続けて外れる
    inferences = [c for c in snapshot.claims if c.kind == "inference" and c.based_on]
    while orphans := {
        c.id for c in inferences if c.id in ids and not any(b.claim in ids for b in c.based_on)
    }:
        ids -= orphans
    return picked, ids


def select(snapshot: Snapshot, names: Sequence[str]) -> Snapshot:
    """指定した対象のどれかについての主張と、それが指す対象・出所だけを残す。

    閉じた主張も残す（足す側が、元で置き換えた・閉じたことを知らせるため）。選ばなかった主張を指す根拠は外す
    （ほかの話題の主張を巻き込まない）。選ばなかった主張に置き換わった主張は残さない。根拠がひとつも残らない
    推論は残さない（left_out で挙げる）。

    Args:
        snapshot: 保存先の中身の全部。
        names: 対象の名前・別名・id（`e3`）。remember の about と同じく、そろえた形が一致したものだけを選ぶ。

    Returns:
        絞った中身。呼び出しの記録は入れない。

    Raises:
        UnknownEntityError: 一致する対象の無い名前があるとき。
    """
    _, ids = _chosen(snapshot, names)
    chosen = [claim for claim in snapshot.claims if claim.id in ids]
    claims = tuple(
        replace(
            claim,
            based_on=tuple(basis for basis in claim.based_on if basis.claim in ids),
            supersedes=claim.supersedes if claim.supersedes in ids else None,
        )
        for claim in chosen
    )
    entities = {entity for claim in claims for entity in claim.about}
    sources = {cite.source for claim in claims for cite in claim.cites}
    return Snapshot(
        claims=claims,
        entities=tuple(e for e in snapshot.entities if e.id in entities),
        sources=tuple(s for s in snapshot.sources if s.id in sources),
    )


def left_out(snapshot: Snapshot, names: Sequence[str]) -> list[tuple[Claim, list[Claim]]]:
    """対象で選んだが、根拠が書き出しに入らないので select が外した推論を返す。

    Args:
        snapshot: 保存先の中身の全部。
        names: 対象の名前・別名・id。

    Returns:
        外した推論と、その根拠のうち書き出しに入らない主張の組。推論の id の順。

    Raises:
        UnknownEntityError: 一致する対象の無い名前があるとき。
    """
    picked, ids = _chosen(snapshot, names)
    by_id = {claim.id: claim for claim in snapshot.claims}
    return [
        (by_id[i], [by_id[b.claim] for b in by_id[i].based_on if b.claim not in ids])
        for i in sorted(picked - ids)
    ]


def cited_docs(snapshot: Snapshot, docs: DocReader) -> list[int]:
    """主張の出所が指す文書（`doc:d12` と、URL の原文）の番号を返す。

    Args:
        snapshot: 主張の入った中身。
        docs: 文書の置き場。

    Returns:
        ある文書の番号。小さい順。
    """
    return sorted(cited_by((source.locator for source in snapshot.sources), docs))


def cited_by(locators: Iterable[str], docs: DocReader) -> set[int]:
    """出所の場所が指す、ある文書の番号を返す。書き出す文書と、消してよい文書（ADR 0038）を同じに決める。

    Args:
        locators: 出所の場所。`doc:d12` はその文書、URL はその取得元の原文の全部の版を指す。
        docs: 文書の置き場。

    Returns:
        ある文書の番号。
    """
    found: set[int] = set()
    for locator in locators:
        number = doc_number(locator)
        if number is not None and docs.meta(number) is not None:
            found.add(number)
        if is_url(locator):
            found.update(docs.by_origin(locator))
    return found


def without_purged(snapshot: Snapshot) -> tuple[Snapshot, list[int]]:
    """消した主張の痕跡と番号の重なる主張を落とす。痕跡のほうを正とする（ADR 0038）。

    書き出しは痕跡を主張より先に差し替えるので、その間で落ちると、消した主張が claims.jsonl にも残る。
    消すのは束の外から指されていない主張だけなので、落としても残る主張の参照は外れない。

    Args:
        snapshot: テキストから読んだ中身。

    Returns:
        落としたあとの中身と、落とした主張の番号（小さい順）。
    """
    gone = {t.id for t in snapshot.tombstones if t.kind == "claim"}
    dropped = sorted(claim.id for claim in snapshot.claims if claim.id in gone)
    claims = tuple(claim for claim in snapshot.claims if claim.id not in gone)
    return replace(snapshot, claims=claims), dropped


def import_snapshot[S: Store](snapshot: Snapshot, open_store: Callable[[], S], today: date) -> S:
    """テキストから読んだ中身を、新しい保存先に入れる。

    決まりを確かめてから保存先を開くので、外れていたときに保存先が残らない。

    Args:
        snapshot: テキストから読んだ中身。
        open_store: 空の保存先を作って開く関数。
        today: 今日。未来の日付を断るのに使う。

    Returns:
        中身を入れた保存先。

    Raises:
        ImportRefusedError: 決まりを守っていないとき。保存先は作らない。
    """
    problems = snapshot_problems(snapshot, today)
    if problems:
        raise ImportRefusedError(problems)
    by_id = {entity.id: entity for entity in snapshot.entities}
    store = open_store()
    try:
        # 全文検索用のコピーは書き出しに入れていないので、ここで作り直す
        store.load(
            snapshot,
            {
                claim.id: claim_index(claim.text, [by_id[i] for i in claim.about])
                for claim in snapshot.claims
            },
        )
    except BaseException:
        # 開いたままだと、呼び出し側が中途半端な保存先を消せない（relate が書き戻す）
        store.close()
        raise
    return store
