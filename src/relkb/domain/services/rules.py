"""主張が守る決まり。ツールの入力と、取り込むテキストの両方に同じ検査を当てる（ADR 0005）。"""

import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Sequence, Sized
from dataclasses import dataclass, replace
from datetime import date, timedelta

from relkb.domain.entities.documents import DOC_VIAS
from relkb.domain.entities.records import (
    KINDS,
    TOMBSTONE_KINDS,
    Call,
    Claim,
    NewCall,
    Snapshot,
    Tombstone,
)
from relkb.domain.value_objects.dates import is_stamp, to_date
from relkb.domain.value_objects.names import clean_line, is_url, normalize_locator, normalize_name
from relkb.i18n import tr

# 主張の本文と対象の定義の上限（text_length で数える。英語は同じ中身で字数が 2 倍ほどになるため）
MAX_TEXT = 500
MAX_DEFINITION = 120
MAX_NAME = 120
MAX_RECHECK_DAYS = 36500
# 長さと件数の上限（どれも仮の値）。上限が無いと、とても長い引用 1 つで書き出しと探した結果が重くなる
MAX_QUOTE = 2000
MAX_LOCATOR = 2000
MAX_REASON = 500
MAX_EFFECT = 500
# 出所の場所と同じ長さにする。覚えた URL を、そのまま探す言葉に渡せるように
MAX_QUERY = 2000
MAX_SCOPE = 120
# 1 回の呼び出しで渡すリストの件数。主張が持つ出所の総数には付けない（recheck のたびに増えるため）
MAX_ITEMS = 20
# 呼び出しの記録には、断らずに切って入れる（断った呼び出しの長い値を、保存先に残さない）
MAX_CLIENT = 120
# 通った探す言葉が、記録で切れないようにする
MAX_CALL_QUERY = MAX_QUERY
# 拒否の直し方に埋め込む、受け取った値の長さ。長い値をそのまま返すと、返事がその分だけ伸びる
MAX_SHOWN = 100
# relate の整数は 64 ビット。上限いっぱいの番号を入れると、次の連番が振れなくなる。
# JSON を読むほかの道具でも崩れない 2^53 までにする
MAX_ID = 2**53
# 文書の番号は 9 桁まで（ADR 0024。ファイルの名前 d12.md と出所の doc:d12 の形が受ける長さ）
MAX_DOC_ID = 999_999_999
_LOOKS_LIKE_ID = re.compile(r"e[0-9]+")


@dataclass(frozen=True)
class Problem:
    """決まりに反した点 1 つ。理由の名前と、直し方。"""

    reason: str
    advice: str


class Rejected(Exception):
    """決まりに反した呼び出しを断るときに送出する。"""

    def __init__(self, problems: Sequence[Problem], content: Sequence[str] = ()) -> None:
        """断る理由を持たせる。

        Args:
            problems: 反した点。1 件以上。
            content: 一緒に見せるナレッジベースの中身（似た主張など）。
        """
        super().__init__(",".join(problem.reason for problem in problems))
        self.problems = tuple(problems)
        self.content = tuple(content)

    @property
    def reasons(self) -> list[str]:
        """理由の名前を、重なりを除いて返す。

        Returns:
            理由の名前。出てきた順。
        """
        return list(dict.fromkeys(problem.reason for problem in self.problems))


def refuse(reason: str, advice: str, content: Sequence[str] = ()) -> Rejected:
    """理由が 1 つだけの拒否を作る。

    Args:
        reason: 理由の名前。
        advice: 直し方。
        content: 一緒に見せるナレッジベースの中身（似た主張など）。

    Returns:
        送出する拒否。
    """
    return Rejected([Problem(reason, advice)], content)


def claim_problems(
    *,
    kind: str,
    text: str,
    recheck_days: int | None,
    quotes: Sequence[str],
    effects: Sequence[str],
) -> list[Problem]:
    """主張 1 件の、中身だけで分かる不備を全部返す。

    Args:
        kind: 種類。
        text: 本文。
        recheck_days: 再確認の間隔（日）。
        quotes: 出所ごとの、原文のままの引用。
        effects: 根拠ごとの「何に効いたか」。

    Returns:
        不備。無ければ空。
    """
    problems = []
    if kind not in KINDS:
        problems.append(Problem("bad_value", tr(t"kind は {tr('・').join(KINDS)} のどれかにする")))
    if not text.strip():
        problems.append(Problem("bad_value", tr("text に主張の本文を書く")))
    if text_length(text) > MAX_TEXT or _has_blank_line(text):
        problems.append(
            Problem(
                "too_long",
                tr(
                    t"主張は 1 段落・{MAX_TEXT} 字（半角は {2 * MAX_TEXT:,} 字）まで。",
                    "2 つ以上の主張に分けて覚える",
                ),
            )
        )
    if recheck_days is not None and not (
        type(recheck_days) is int and 1 <= recheck_days <= MAX_RECHECK_DAYS
    ):
        problems.append(
            Problem("bad_value", tr(t"recheck_days は 1〜{MAX_RECHECK_DAYS} の整数にする"))
        )
    if kind == "fact" and recheck_days is None:
        problems.append(
            Problem(
                "no_recheck",
                tr(
                    "事実には recheck_days（再確認の間隔の日数）が要る。",
                    "今の版・価格・件数のように変わりやすい事実は 30、ふつうの事実は 180、",
                    "決まった版の仕様・済んだ測定・過去の出来事のように、あとから変わらない事実は 3650 が目安",
                ),
            )
        )
    if not quotes or not all(quote.strip() for quote in quotes):
        problems.append(
            Problem(
                "no_source",
                tr(
                    "sources に、出所（locator）とそこからの原文のままの引用（quote）を 1 件以上付ける"
                ),
            )
        )
    if kind == "inference" and not effects:
        problems.append(
            Problem(
                "no_basis",
                tr(
                    "推論には based_on（根拠にした主張）が 1 件以上要る。根拠の事実がまだ主張に無ければ、",
                    "先にその事実を remember で覚えてから、その id をつなぐ",
                ),
            )
        )
    if not all(effect.strip() for effect in effects):
        problems.append(
            Problem("no_effect", tr("based_on の各要素に、その主張が何に効いたか（effect）を書く"))
        )
    return problems


def length_problems(
    *,
    quotes: Iterable[str] = (),
    locators: Iterable[str] = (),
    reasons: Iterable[str] = (),
    effects: Iterable[str] = (),
    queries: Iterable[str] = (),
    scopes: Iterable[str] = (),
) -> list[Problem]:
    """長すぎる値を、欄ごとに 1 つの不備にして返す。ツールの入力にも取り込みにも当てる。

    Args:
        quotes: 原文のままの引用。
        locators: 出所の場所（そろえたあとの形）。
        reasons: 置き換えの理由・やめる理由・閉じた理由。
        effects: 根拠の「何に効いたか」。
        queries: 探す言葉。
        scopes: 範囲。

    Returns:
        上限を超えた欄ごとの too_long。無ければ空。
    """
    fields = [
        (tr("引用（quote）"), MAX_QUOTE, quotes),
        (tr("出所の場所（locator。そろえたあとの形で数える）"), MAX_LOCATOR, locators),
        (tr("理由（reason）"), MAX_REASON, reasons),
        (tr("何に効いたか（effect）"), MAX_EFFECT, effects),
        (tr("探す言葉（query）"), MAX_QUERY, queries),
        (tr("範囲（scope）"), MAX_SCOPE, scopes),
    ]
    return [
        Problem("too_long", tr(t"{label}は {limit:,} 字までにする"))
        for label, limit, values in fields
        if any(len(value) > limit for value in values)
    ]


def count_problems(
    *,
    sources: Sized = (),
    about: Sized = (),
    based_on: Sized = (),
    distinct_from: Sized = (),
) -> list[Problem]:
    """覚えるときに渡すリストのうち、件数が多すぎるものを返す。

    直し方は欄ごとに変える。あとから 1 件ずつ足すツールがあるのは出所（recheck）だけ。

    Args:
        sources: 出所。
        about: 対象。
        based_on: 根拠。
        distinct_from: 別物だと確かめた主張。

    Returns:
        上限を超えたリストごとの too_long。無ければ空。
    """
    lists = [
        ("sources", sources, tr(t"{MAX_ITEMS} 件で覚え、残りは recheck で 1 件ずつ足す")),
        ("about", about, tr("主張を分けるか、対象を絞る")),
        ("based_on", based_on, tr("主張を分けるか、根拠を絞る")),
        ("distinct_from", distinct_from, tr("似た主張に当たったものだけに絞る")),
    ]
    return [
        Problem("too_long", tr(t"{name} は 1 回の呼び出しで {MAX_ITEMS} 件まで。{advice}"))
        for name, items, advice in lists
        if len(items) > MAX_ITEMS
    ]


def shown(value: str) -> str:
    """拒否の直し方に埋め込む、受け取った値を短くする。

    Args:
        value: 受け取った値。

    Returns:
        100 字（MAX_SHOWN）までならそのまま。長ければ先頭の 100 字に「…」を付けたもの。
    """
    return value if len(value) <= MAX_SHOWN else value[:MAX_SHOWN] + "…"


def clipped[C: (NewCall, Call)](call: C) -> C:
    """呼び出しの記録に入れる値を、上限で切る。

    保存先が記録を書くところ（ツールの呼び出しと、取り込み）で呼ぶ。断った呼び出しの長い値
    （長い問い・長い id の文字列）や、手で書いた calls.jsonl の長い値が、保存先に残らないようにする。

    Args:
        call: 記録する呼び出し。

    Returns:
        エージェントの名前と query を上限で切ったもの。
    """
    query = call.query[:MAX_CALL_QUERY] if call.query is not None else None
    return replace(call, client=call.client[:MAX_CLIENT], query=query)


def text_length(text: str) -> float:
    """主張の本文と定義の長さを、全角を 1 字・半角を 0.5 字として数える。

    Args:
        text: 本文か定義。

    Returns:
        長さ。英語の 1,000 字と日本語の 500 字が同じになる。
    """
    return sum(1.0 if unicodedata.east_asian_width(char) in "WF" else 0.5 for char in text)


def definition_problem(definition: str) -> Problem | None:
    """対象の定義の不備を返す。

    Args:
        definition: 短い定義。

    Returns:
        空か長すぎれば不備。よければ None。
    """
    if definition.strip() and text_length(definition) <= MAX_DEFINITION:
        return None
    return Problem(
        "bad_value",
        tr(
            t"新しい対象には {MAX_DEFINITION} 字（半角は {2 * MAX_DEFINITION} 字）までの",
            "定義（definition）を付ける",
        ),
    )


def name_problem(name: str) -> Problem | None:
    """対象の名前の不備を返す。

    Args:
        name: 対象の名前。

    Returns:
        空・複数行・長すぎる・`e3` のような id の形なら不備。よければ None。
    """
    if not name.strip():
        return Problem("bad_value", tr("対象には名前（name）を付ける"))
    # splitlines() は、\n のほかに \r や U+2028 などの行の区切りでも割る。末尾の改行は割らないので、
    # 前後の空白も見る
    if len(name.splitlines()) > 1 or name != name.strip() or len(name) > MAX_NAME:
        return Problem("bad_value", tr(t"対象の名前は 1 行・{MAX_NAME} 字までにする"))
    # 書式文字（ゼロ幅スペース・ソフトハイフンなど。Unicode の Cf）は見えないので、見た目が同じで
    # 一致しない名前ができ、名前の一意が破れる。結合文字（Mn）は正しい名前に使う言語があるので断らない
    if any(unicodedata.category(char) == "Cf" for char in name):
        return Problem(
            "bad_value", tr("対象の名前に、見えない書式文字（ゼロ幅スペースなど）を入れない")
        )
    if is_entity_id(name):
        # about の文字列 `e3` が、id なのか名前なのか分からなくなる
        return Problem("bad_value", tr("対象の名前を、e3 のような id の形にしない"))
    return None


def is_entity_id(value: str) -> bool:
    """`e3` のような、対象の id の形かを返す。

    Args:
        value: 調べる文字列。全角と大文字も読む。

    Returns:
        id の形なら真。
    """
    return _LOOKS_LIKE_ID.fullmatch(normalize_name(value)) is not None


def snapshot_problems(snapshot: Snapshot, today: date) -> list[str]:
    """取り込むテキストが決まりを守っているかを確かめる。

    テキストは人が手で直したり git でマージしたりできるので、取り込む前に全部を見る。

    Args:
        snapshot: テキストから読んだ中身。
        today: 今日。未来の日付を断るのに使う。

    Returns:
        外れている点。どの行（番号）かを含む。無ければ空。
    """
    return [
        *_content_problems(snapshot, today),
        *_duplicate_problems(snapshot),
        *_reference_problems(snapshot),
        *_chain_problems(snapshot.claims),
        *_closing_problems(snapshot.claims),
        *_tombstone_problems(snapshot),
    ]


def _has_blank_line(text: str) -> bool:
    """本文の途中に空行があるかを返す。

    Args:
        text: 本文。

    Returns:
        空行（空白だけの行を含む）があれば真。
    """
    return any(not line.strip() for line in text.strip().splitlines())


def _content_problems(snapshot: Snapshot, today: date) -> list[str]:
    """主張と対象の 1 件ずつの中身を確かめる。

    Args:
        snapshot: 確かめる中身。
        today: 今日。

    Returns:
        外れている点。
    """
    found = []
    for claim in snapshot.claims:
        reasons = [
            f"{problem.reason}: {problem.advice}"
            for problem in claim_problems(
                kind=claim.kind,
                text=claim.text,
                recheck_days=claim.recheck_days,
                quotes=[cite.quote for cite in claim.cites],
                effects=[basis.effect for basis in claim.based_on],
            )
        ]
        reasons += [
            f"{problem.reason}: {problem.advice}"
            for problem in length_problems(
                quotes=[cite.quote for cite in claim.cites],
                reasons=[claim.close_reason or ""],
                effects=[basis.effect for basis in claim.based_on],
                scopes=[claim.scope],
            )
        ]
        if not _dates_ok(claim, today):
            reasons.append(
                tr(
                    "bad_date: 日付は 2026-11-25、日時は 2026-11-25T07:00:00Z の形で、未来でない値にする"
                )
            )
        if len(set(claim.cites)) < len(claim.cites):
            reasons.append(tr("同じ出所・引用・日付の組が重なっている"))
        found += [f"c{claim.id}: {reason}" for reason in dict.fromkeys(reasons)]
    for entity in snapshot.entities:
        if definition_problem(entity.definition):
            found.append(
                tr(
                    t"e{entity.id}: bad_value（定義が無いか {MAX_DEFINITION} 字",
                    t"（半角は {2 * MAX_DEFINITION} 字）を超える）",
                )
            )
        if any(name_problem(name) for name in (entity.name, *entity.aliases)):
            found.append(tr(t"e{entity.id}: bad_value（名前か別名が、空・複数行・長い・id の形）"))
    # そろっていない場所を入れると、同じページ・同じ人が別の出所になり、場所で探しても当たらない
    found += [
        tr(
            t"出所 {source.id}: 場所がそろっていない（そろえた形: {normalize_locator(source.locator)}）"
        )
        for source in snapshot.sources
        if source.locator != normalize_locator(source.locator)
    ]
    found += [
        tr(t"出所 {source.id}: {problem.reason}: {problem.advice}")
        for source in snapshot.sources
        for problem in length_problems(locators=[source.locator])
    ]
    ids = [
        *(("c", claim.id) for claim in snapshot.claims),
        *(("e", entity.id) for entity in snapshot.entities),
        *((tr("出所 "), source.id) for source in snapshot.sources),
        *((tr("呼び出し "), call.id) for call in snapshot.calls),
    ]
    found += [
        tr(t"{label}{i}: id は 1〜{MAX_ID} の整数にする")
        for label, i in ids
        if not 1 <= i <= MAX_ID
    ]
    return found


def _dates_ok(claim: Claim, today: date) -> bool:
    """主張の日付と日時が、決まった形で、未来でないかを返す。

    Args:
        claim: 確かめる主張。
        today: 今日。日付が先に変わる場所で書かれた主張もあるので、1 日先までは未来としない。

    Returns:
        全部そろっていれば真。
    """
    latest = today + timedelta(days=1)
    days = [claim.valid_from, *(cite.at for cite in claim.cites)]
    if claim.valid_to is not None:
        days.append(claim.valid_to)
    stamps = [claim.recorded_at] + ([claim.closed_at] if claim.closed_at is not None else [])
    try:
        formed = all(to_date(day, latest) == day for day in days) and all(map(is_stamp, stamps))
    except ValueError:
        return False
    # 正しかった期間の終わりが、始まりより前になることは無い
    return formed and (claim.valid_to is None or claim.valid_to >= claim.valid_from)


def _repeated(values: Iterable[object]) -> list[object]:
    """2 回以上出てくる値を返す。

    Args:
        values: 調べる値。

    Returns:
        重なっている値。
    """
    return [value for value, count in Counter(values).items() if count > 1]


def _duplicate_problems(snapshot: Snapshot) -> list[str]:
    """番号・出所の場所・対象の名前が重なっていないかを確かめる。

    Args:
        snapshot: 確かめる中身。

    Returns:
        外れている点。
    """
    names: list[object] = [
        normalize_name(name)
        for entity in snapshot.entities
        for name in (entity.name, *entity.aliases)
    ]
    groups: dict[str, list[object]] = {
        tr("主張の番号"): [claim.id for claim in snapshot.claims],
        tr("対象の番号"): [entity.id for entity in snapshot.entities],
        tr("出所の番号"): [source.id for source in snapshot.sources],
        tr("呼び出しの番号"): [call.id for call in snapshot.calls],
        tr("痕跡の種類と番号"): [f"{t.kind} {t.id}" for t in snapshot.tombstones],
        tr("出所の場所"): [source.locator for source in snapshot.sources],
        tr("対象の名前か別名"): names,
    }
    return [
        tr(t"{label}が重なっている: {value}")
        for label, values in groups.items()
        for value in _repeated(values)
    ]


def _reference_problems(snapshot: Snapshot) -> list[str]:
    """関係の先（対象・出所・主張）があるかを確かめる。

    Args:
        snapshot: 確かめる中身。

    Returns:
        外れている点。
    """
    claims = {claim.id for claim in snapshot.claims}
    entities = {entity.id for entity in snapshot.entities}
    sources = {source.id for source in snapshot.sources}
    gone = {t.id for t in snapshot.tombstones if t.kind == "claim"}

    def named(i: int) -> str:
        # 消した主張を指す根拠・置き換えは、消した主張だと分かるように挙げる（ADR 0038）
        return tr(t"c{i}。消した主張") if i in gone else f"c{i}"

    found = []
    for claim in snapshot.claims:
        missing = [f"e{i}" for i in claim.about if i not in entities]
        missing += [tr(t"出所 {cite.source}") for cite in claim.cites if cite.source not in sources]
        missing += [named(basis.claim) for basis in claim.based_on if basis.claim not in claims]
        if claim.supersedes is not None and claim.supersedes not in claims:
            missing.append(named(claim.supersedes))
        found += [tr(t"c{claim.id}: 参照の先が無い（{target}）") for target in missing]
    for call in snapshot.calls:
        found += [
            tr(t"呼び出し {call.id}: 参照の先が無い（{named(i)}）")
            for i in (*call.returned, *call.wrote)
            if i not in claims
        ]
    return found


def _chain_problems(claims: Sequence[Claim]) -> list[str]:
    """置き換えが 1 本道で、輪になっていないかを確かめる。

    Args:
        claims: 確かめる主張。

    Returns:
        外れている点。
    """
    older = {claim.id: claim.supersedes for claim in claims if claim.supersedes is not None}
    found = [
        tr(t"c{target} を置き換える主張が 2 つ以上ある") for target in _repeated(older.values())
    ]
    still_open = {claim.id for claim in claims if claim.closed_at is None}
    found += [
        tr(t"c{target}: 置き換えられた主張が閉じていない")
        for target in dict.fromkeys(older.values())
        if target in still_open
    ]
    for start in older:
        seen = {start}
        current = older.get(start)
        while current is not None and current not in seen:
            seen.add(current)
            current = older.get(current)
        if current == start:
            found.append(tr(t"c{start}: 置き換えが輪になっている"))
    return found


def _closing_problems(claims: Sequence[Claim]) -> list[str]:
    """閉じた主張に、日時・理由・正しかった期間の終わりがそろっているかを確かめる。

    Args:
        claims: 確かめる主張。

    Returns:
        外れている点。
    """
    return [
        tr(t"c{claim.id}: 閉じた主張には closed_at・close_reason・valid_to の 3 つが要る")
        for claim in claims
        if len(
            {
                claim.closed_at is None,
                not (claim.close_reason or "").strip(),
                claim.valid_to is None,
            }
        )
        > 1
    ]


def _tombstone_problems(snapshot: Snapshot) -> list[str]:
    """痕跡の形と、痕跡の番号が今ある主張・主張の引く文書と重ならないかを確かめる（ADR 0038）。

    文書は書き出しに入らないので、主張の出所（`doc:d<番号>`）が消した文書を指していないかで見る。

    Args:
        snapshot: 確かめる中身。

    Returns:
        外れている点。
    """
    claims = {claim.id for claim in snapshot.claims}
    gone_docs = {f"doc:d{t.id}" for t in snapshot.tombstones if t.kind == "doc"}
    locators = {source.id: source.locator for source in snapshot.sources}
    found = tombstone_problems(snapshot.tombstones)
    found += [
        tr(t"c{t.id}: 消した主張の痕跡と番号が重なっている")
        for t in snapshot.tombstones
        if t.kind == "claim" and t.id in claims
    ]
    found += [
        tr(t"c{claim.id}: 消した文書 {locator.removeprefix('doc:')} を出所にしている")
        for claim in snapshot.claims
        for locator in dict.fromkeys(locators.get(cite.source, "") for cite in claim.cites)
        if locator in gone_docs
    ]
    return found


def tombstone_problems(tombstones: Iterable[Tombstone]) -> list[str]:
    """痕跡ごとに、形の外れを痕跡の名前を付けて挙げる。取り込みと、消すとき（作る痕跡）の両方で使う（ADR 0038）。

    Args:
        tombstones: 確かめる痕跡。

    Returns:
        `痕跡 claim 2: …` の形の、外れている点。
    """
    return [tr(t"痕跡 {t.kind} {t.id}: {p}") for t in tombstones for p in _tombstone_shape(t)]


def _tombstone_shape(tombstone: Tombstone) -> list[str]:
    """痕跡 1 件の種類・番号・提案・理由・日時と、種類ごとに持つ欄がそろっているかを確かめる。

    Args:
        tombstone: 確かめる痕跡。

    Returns:
        外れている点（痕跡の名前は付けない）。
    """
    if tombstone.kind not in TOMBSTONE_KINDS:
        return [tr("種類は claim か doc にする")]
    top = MAX_ID if tombstone.kind == "claim" else MAX_DOC_ID
    found = [] if 1 <= tombstone.id <= top else [tr(t"id は 1〜{top} の整数にする")]
    if tombstone.proposal is not None and not 1 <= tombstone.proposal <= MAX_ID:
        found.append(tr(t"proposal は 1〜{MAX_ID} の整数か null にする"))
    if not tombstone.reason.strip() or len(tombstone.reason) > MAX_REASON:
        found.append(tr(t"reason に {MAX_REASON} 字までの理由を書く"))
    stamps = [tombstone.at, *([] if tombstone.closed_at is None else [tombstone.closed_at])]
    if not all(map(is_stamp, stamps)):
        found.append(tr("bad_date: 日時は 2026-11-25T07:00:00Z の形にする"))
    claim_fields = (tombstone.closed_at, tombstone.cites)
    doc_fields = (tombstone.origin, tombstone.via)
    mine, other = (
        (claim_fields, doc_fields) if tombstone.kind == "claim" else (doc_fields, claim_fields)
    )
    if None in mine or other != (None, None) or not 0 <= (tombstone.cites or 0) <= MAX_ID:
        found.append(
            tr(
                t"主張の痕跡は closed_at と 0〜{MAX_ID} の cites を持ち、origin と via は持たない。",
                "文書の痕跡はその逆にする",
            )
        )
    elif tombstone.origin is not None and tombstone.via is not None:
        found += _gone_doc_problems(tombstone.origin, tombstone.via)
    return found


def _gone_doc_problems(origin: str, via: str) -> list[str]:
    """文書の痕跡の取得元と入り方を確かめる（取得元が原文の欄とずれると、given の守りが効かない。ADR 0038）。

    Args:
        origin: 取得元。まとめは空。
        via: 入り方。まとめは空。

    Returns:
        外れている点。
    """
    found = []
    # 読めない URL（`https://[` など）は、そろえても元のまま返るので、別に見る
    broken = origin.lower().startswith(("http://", "https://")) and not is_url(origin)
    if broken or origin != normalize_locator(clean_line(origin)) or len(origin) > MAX_LOCATOR:
        found.append(
            tr(
                "origin は、そろえた形（URL は scheme とホストを小文字にし、# 以降と末尾の / を落とす）で ",
                t"{MAX_LOCATOR:,} 字までにする",
            )
        )
    fits = via == "" if origin == "" else via in DOC_VIAS
    if not fits:
        found.append(
            tr(
                t"まとめ（origin が空）の via は空、原文の via は {tr('・').join(DOC_VIAS)} のどれかにする"
            )
        )
    return found
