"""消すことを提案する・残すものを選ぶ・実行する・却下する（ADR 0038）。

エージェントが持つのは提案（propose_disposal）だけで、知識は何も変えない。原文の掃除の候補・提案の一覧と中身・
残すものの選び直し・実行・却下は、MCP にも CLI にも出さず、人の承認画面だけが呼ぶ。
"""

import hashlib
import json
from collections.abc import Callable, Collection, Mapping, Sequence, Set
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timedelta

from relkb.application.services.checks import Reader, record_rejection
from relkb.application.services.quotes import Texts
from relkb.application.services.replies import Caller, Clock, Reply, local_now, rejection
from relkb.application.use_cases.documents import FETCHED
from relkb.application.use_cases.transfer import cited_by
from relkb.domain.entities.documents import DocMeta
from relkb.domain.entities.records import Claim, NewCall, NewProposal, Proposal, Snapshot
from relkb.domain.services.documents import (
    clean_origin,
    mentioned_docs,
    parse_doc_id,
    url_finder,
)
from relkb.domain.services.procedures import is_live
from relkb.domain.services.rules import (
    MAX_CLIENT,
    Problem,
    Rejected,
    length_problems,
    refuse,
    shown,
)
from relkb.domain.value_objects.dates import is_stamp, to_stamp
from relkb.domain.value_objects.names import is_url
from relkb.i18n import tr
from relkb.ports.outbound.doc_store import DocStore
from relkb.ports.outbound.ops_store import OpsStore
from relkb.ports.outbound.publisher import Publisher
from relkb.ports.outbound.store import NotPurgeableError, Store

# 提案の期限（日）。過ぎたら実行しない。仮の値で、使って決める。SWEEP_DAYS より長くすると、承認を待つあいだに
# 読まれて残すことになった原文が、期限の前に「消す」へ戻る
PROPOSAL_DAYS = 7
# 原文を取って（取り直して）から掃除の候補にするまでの日数。取ってすぐの原文は、まだ主張から引かれていないだけかもしれない
SWEEP_DAYS = 7
# 1 回の提案で渡せる主張と文書の件数（合わせて）。仮の値
MAX_DISPOSAL = 100
# この日数のうちに、これらのツールに渡された文書は掃除しない（取り直さずに使い回している最中かもしれない）
USING_TOOLS = ("fetch_doc", "read_doc")


def sweep_reason() -> str:
    """掃除の提案に付ける理由の文を返す。

    Returns:
        今の言語の文。
    """
    return tr(t"どの主張からも引かれていない原文の掃除（取ってから {SWEEP_DAYS} 日以上）")


class ProposeDisposal:
    """「消すことを提案する」のユースケース（propose_disposal）。知識は何も変えず、提案を 1 件作る。"""

    def __init__(
        self,
        store: Store,
        ops: OpsStore,
        docs: DocStore,
        clock: Clock = local_now,
        admin: str | None = None,
    ) -> None:
        """使う保存先・操作の記録の保存先（手順の根拠を見る）・文書の置き場を受け取る。

        Args:
            store: 主張の保存先。提案と呼び出しの記録を書く。
            ops: 操作の記録の保存先。手順の根拠の主張を読む。
            docs: 文書の置き場。
            clock: 今の日時を返す関数。
            admin: 承認画面の origin（`https://…`）。None なら、承認画面が設定されていないと返事に書く。
        """
        self._store = store
        self._ops = ops
        self._docs = docs
        self._clock = clock
        self._admin = admin

    def __call__(
        self, caller: Caller, claims: Sequence[str], docs: Sequence[str], reason: str
    ) -> Reply:
        """調べ物 1 回分の閉じた主張と、その束だけが引く文書を、消すことを提案する。

        Args:
            caller: 呼んだ相手。提案を出した相手として残す。
            claims: 消す主張の id（`c12` の形）。
            docs: 消す文書（`doc:d12` か `d12` の形）。
            reason: 消す理由。

        Returns:
            提案の番号・件数・文書の大きさの合計と、人に伝える承認画面の URL。断るときは、理由の名前と直し方
            （入力だけで分かる不備はまとめて、保存先を見て分かる不備は最初の 1 つ）。
        """
        now = self._clock()

        def call(outcome: str) -> NewCall:
            return NewCall(caller.client, "propose_disposal", to_stamp(now), reason, outcome)

        try:
            claim_ids, numbers = _read(claims, docs, reason, now.date())
            snapshot = self._store.snapshot(with_calls=False)
            check(snapshot, self._ops, self._docs, claim_ids, numbers, kind="bundle")
        except Rejected as rejected:
            return record_rejection(self._store, call, rejected)
        found = {claim.id: claim for claim in snapshot.claims}
        proposal = _new(
            caller.client, "bundle", reason.strip(), claim_ids, numbers, found, self._docs, now
        )
        number = self._store.add_proposal(proposal, call("ok"))
        size = sum(self._docs.size(n) or 0 for n in numbers)
        where = (
            tr(t"承認画面: {self._admin}/p/{number}")
            if self._admin
            else tr("承認画面が設定されていない")
        )
        head = tr(
            t"提案 x{number} を作った（主張 {len(claim_ids)} 件・文書 {len(numbers)} 本・",
            t"文書の大きさの合計 {size:,} バイト）。まだ何も消していない。人が承認画面で承認するまで",
            t"何も変わらない（期限は {proposal.expires_at}）",
        )
        replaced = replaced_outside([found[i] for i in claim_ids], frozenset(claim_ids))
        return Reply(ok=True, text="\n".join([head, *replaced, where]))


class ProposeSweep:
    """サーバーが、引かれていない原文の掃除を提案する。MCP にも CLI にも出さず、承認画面だけが呼ぶ。"""

    def __init__(self, store: Store, docs: DocStore, clock: Clock = local_now) -> None:
        """使う保存先と文書の置き場を受け取る。

        Args:
            store: 主張の保存先。提案を書く。
            docs: 文書の置き場。
            clock: 今の日時を返す関数。
        """
        self._store = store
        self._docs = docs
        self._clock = clock

    def candidates(self) -> list[int]:
        """今の掃除の候補を返す（承認画面が、提案にする前に見せる）。

        Returns:
            原文の番号。小さい順。

        Raises:
            Rejected: 本文の読めないまとめがあるとき（unreadable_note。安全のため候補を出さない）。
        """
        problem = _unreadable(self._docs)
        if problem is not None:
            raise Rejected([problem])
        now = self._clock()
        snapshot = self._store.snapshot(with_calls=False)
        return sweep_candidates(snapshot, self._docs, now, _used(self._store, now))

    def waiting(self) -> int | None:
        """承認待ち（未決で期限内）の掃除の提案があれば、その番号を返す。

        Returns:
            提案の番号（いちばん小さいもの）。無ければ None。
        """
        now = to_stamp(self._clock())
        for proposal in self._store.proposals():
            if (
                proposal.kind == "sweep"
                and proposal.state == "pending"
                and now <= proposal.expires_at
            ):
                return proposal.id
        return None

    def __call__(self, caller: Caller) -> Reply:
        """今の掃除の候補を固定して、提案を 1 件作る。作ったか断ったら、呼び出しの記録にも残す。

        前の提案で人が「残す」にした原文は、初めから「残す」で入れる（_kept）。

        Args:
            caller: 提案を出した相手（承認画面）。

        Returns:
            提案の番号と件数と、初めから「残す」にした本数。承認待ちの掃除の提案があるか、候補が無ければ、
            提案を作らずにそう返す（同じ原文を指す提案を重ねて作らせない）。本文の読めないまとめがあれば、
            提案を作らずに断る（unreadable_note）。
        """
        now = self._clock()
        waiting = self.waiting()
        if waiting is not None:
            return Reply(
                ok=True,
                text=tr(
                    t"掃除の提案 x{waiting} が承認待ちなので、新しく作らなかった",
                    "（先に承認するか却下する）",
                ),
            )

        def call(outcome: str) -> NewCall:
            return NewCall(caller.client, "propose_sweep", to_stamp(now), None, outcome)

        try:
            numbers = tuple(self.candidates())
        except Rejected as rejected:
            return record_rejection(self._store, call, rejected)
        if not numbers:
            return Reply(ok=True, text=tr("引かれていない原文は無い（提案は作らなかった）"))
        proposal = _new(caller.client, "sweep", sweep_reason(), (), numbers, {}, self._docs, now)
        kept = _kept(self._store.proposals())
        carried = tuple(n for n in numbers if n in kept)
        number = self._store.add_proposal(replace(proposal, carried_docs=carried), call("ok"))
        text = tr(t"提案 x{number} を作った（原文 {len(numbers)} 本）")
        if carried:
            text += tr(
                t"\nうち {len(carried)} 本は、前の提案で「残す」にしたので、初めから「残す」にした"
            )
        return Reply(ok=True, text=text)


class ExecuteProposal:
    """承認された提案を実行する。MCP にも CLI にも出さず、承認画面だけが呼ぶ（承認した人の確かめはそちら）。"""

    def __init__(
        self,
        store: Store,
        ops: OpsStore,
        docs: DocStore,
        publisher: Publisher,
        clock: Clock = local_now,
    ) -> None:
        """使う保存先・操作の記録の保存先・文書の置き場・書き出し先を受け取る。

        Args:
            store: 主張の保存先。
            ops: 操作の記録の保存先。手順の根拠の主張を読む。
            docs: 文書の置き場。
            publisher: テキストの書き出し先。
            clock: 今の日時を返す関数。
        """
        self._store = store
        self._ops = ops
        self._docs = docs
        self._publisher = publisher
        self._clock = clock

    def __call__(self, caller: Caller, number: int, seen: str, by: str) -> Reply:
        """提案を確かめ直してから、人が残さなかった主張と文書を消して痕跡を残す。

        消すのは、提案から、人が残すにしたものと、自動で残すもの（select）を除いた残り。確かめるのは、未決で
        期限内か・提案の全部の中身の指紋を作り直して保存した指紋に一致するか・消すものの指紋が人が見た指紋に
        一致するか・消すものが 1 つはあるか・断る条件に今も当たらないか。外れたら何も変えない。通れば、保存先の
        1 トランザクション（主張を消し、痕跡を作り、提案を実行済みにし、呼び出しを記録する）→ 文書のファイルを
        消す → 書き出しとまとめの写しの削除、の順。保存先が確定したあとのファイルと書き出しの失敗は、返事に
        添えて先へ進む（残ったファイルと写しは次の起動で消す）。断ったときも、呼び出しの記録に残す。

        Args:
            caller: 呼んだ相手（承認画面）。
            number: 提案の番号。
            seen: 人が承認画面で見た、消すものの指紋。
            by: 承認した人の識別。

        Returns:
            消した件数・残した件数と、ファイルか書き出しの失敗。断るときは、理由の名前と直し方。
        """
        now = self._clock()
        left = ""

        def call(outcome: str) -> NewCall:
            query = f"x{number}{left}"
            return NewCall(caller.client, "execute_proposal", to_stamp(now), query, outcome)

        try:
            proposal, chosen = self._verify(number, seen, now)
        except Rejected as rejected:
            return record_rejection(self._store, call, rejected)
        kept = chosen.kept(proposal)
        left = _left(*kept)
        # 消す文書の欄は、呼ぶ側から受け取らず、今の置き場から取る。取れていない原文（変換サービスが返したエラーページ
        # など）は、消すと本文から見分けられなくなるので、痕跡の入り方に残す
        metas = [
            replace(meta, via="failed") if Texts(self._docs).missed(n) else meta
            for n in chosen.docs
            if (meta := self._docs.meta(n)) is not None
        ]
        try:
            self._store.purge(
                chosen.claims,
                metas,
                at=to_stamp(now),
                proposal=number,
                reason=proposal.reason,
                by=by,
                call=call("ok"),
            )
        except NotPurgeableError as error:
            problem = refuse("not_purgeable", tr(t"{error}。何も消していない。提案を出し直す"))
            return record_rejection(self._store, call, problem)
        warnings: list[str | None] = []
        try:
            self._docs.delete(chosen.docs)
        except OSError as error:
            warnings.append(tr(t"文書のファイルを消せなかった（次の起動で消す）: {error}"))
        message = f"dispose x{number}"
        warnings += [
            self._publisher.publish(self._store.snapshot(with_calls=False), message),
            self._publisher.drop_docs([m.id for m in metas if m.kind == "note"], message),
        ]
        head = tr(
            t"提案 x{number} を実行した（主張 {len(chosen.claims)} 件・文書 {len(chosen.docs)} 本を",
            "消し、痕跡を残した）",
        )
        if left:
            head += tr(t"\n残した: 主張 {len(kept[0])} 件・文書 {len(kept[1])} 本")
        return Reply(ok=True, text="\n".join([head, *(w for w in warnings if w)]))

    def _verify(self, number: int, seen: str, now: datetime) -> tuple[Proposal, Selection]:
        """提案を実行してよいかを、保存先と文書の置き場の今の中身で確かめ直す。

        Args:
            number: 提案の番号。
            seen: 人が承認画面で見た、消すものの指紋。
            now: 今の日時。

        Returns:
            実行してよい提案と、そのうち消すもの。

        Raises:
            Rejected: 無い・決めた・期限切れの提案、中身か消すものが変わった（changed）、消すものが無い
                （nothing_selected）、断る条件に当たるとき。
        """
        proposal = _open_proposal(self._store, number, now)
        snapshot = self._store.snapshot(with_calls=False)
        found = {claim.id: claim for claim in snapshot.claims}
        chosen = select(self._store, snapshot, self._docs, proposal, now)
        rows = _rows(proposal.claims, found, proposal.docs, self._docs)
        if _digest(rows) != proposal.digest or _digest(rows, chosen) != seen:
            raise refuse(
                "changed",
                tr(
                    t"x{number} の中身か消すものが、提案したときか承認画面で見たときと違うので消さない。",
                    "承認画面を開き直して確かめる（中身が変わっていれば、提案を出し直す）",
                ),
            )
        if not chosen.claims and not chosen.docs:
            raise refuse(
                "nothing_selected", tr(t"x{number} で消すものが 1 つも選ばれていないので消さない")
            )
        check(snapshot, self._ops, self._docs, chosen.claims, chosen.docs, kind=proposal.kind)
        return proposal, chosen


class KeepInProposal:
    """提案のうち残すものを、人が選び直す。MCP にも CLI にも出さず、承認画面だけが呼ぶ。

    残すものに足す（消す範囲を狭める）のは、承認画面が署名なしで受ける。同じ機械のエージェントからも届きうるが、
    消す範囲は広がらず、提案に無いものも足せない。残すものから外す（消す範囲を広げる）のは、承認画面が人の
    パスキーの署名を確かめてから呼ぶ（このユースケースは署名を見ない。確かめるのは呼ぶ側）。知識は何も変えず、
    呼び出しの記録にも残さない（残したものは、承認か却下のときに記録する）。
    """

    def __init__(self, store: Store, clock: Clock = local_now) -> None:
        """使う保存先を受け取る。

        Args:
            store: 主張の保存先。
            clock: 今の日時を返す関数。
        """
        self._store = store
        self._clock = clock

    def __call__(
        self, number: int, claims: Collection[int] | None, docs: Collection[int], *, keep: bool
    ) -> Reply:
        """未決で期限内の提案の、残すものを書き換える。

        Args:
            number: 提案の番号。
            claims: 選び直す主張の id。None なら、提案の主張と文書の全部（docs は見ない）。
            docs: 選び直す文書の番号。
            keep: 真なら残すものに足し、偽なら残すものから外す（消すに戻す）。

        Returns:
            選び直したこと。無い・決めた・期限切れの提案と、提案に無い番号は、理由の名前を付けて断る
            （何も変えない）。
        """
        try:
            proposal = _open_proposal(self._store, number, self._clock())
            if claims is None:
                claims, docs = proposal.claims, proposal.docs
            strange = [f"c{i}" for i in sorted(set(claims) - set(proposal.claims))]
            strange += [f"d{n}" for n in sorted(set(docs) - set(proposal.docs))]
            if strange:
                raise refuse(
                    "not_in_proposal",
                    tr(
                        t"{tr('、').join(strange)} は x{number} に無い。選べるのは、提案にあるものだけ"
                    ),
                )
        except Rejected as rejected:
            return rejection(rejected)
        kept_claims, kept_docs = set(proposal.kept_claims), set(proposal.kept_docs)
        self._store.keep_in_proposal(
            number,
            claims=sorted(kept_claims | set(claims) if keep else kept_claims - set(claims)),
            docs=sorted(kept_docs | set(docs) if keep else kept_docs - set(docs)),
        )
        return Reply(ok=True, text=tr(t"提案 x{number} の残すものを選び直した"))


class RejectProposal:
    """提案を却下する（何も消さない）。MCP にも CLI にも出さず、承認画面だけが呼ぶ。"""

    def __init__(self, store: Store, clock: Clock = local_now) -> None:
        """使う保存先を受け取る。

        Args:
            store: 主張の保存先。
            clock: 今の日時を返す関数。
        """
        self._store = store
        self._clock = clock

    def __call__(self, caller: Caller, number: int, by: str) -> Reply:
        """未決の提案を却下済みにする。期限を過ぎた提案も却下できる。断ったときも、呼び出しの記録に残す。

        Args:
            caller: 呼んだ相手（承認画面）。
            number: 提案の番号。
            by: 却下した人の識別。

        Returns:
            却下したこと。断るときは、理由の名前と直し方。
        """
        stamp = to_stamp(self._clock())
        left = ""

        def call(outcome: str) -> NewCall:
            return NewCall(caller.client, "reject_proposal", stamp, f"x{number}{left}", outcome)

        try:
            proposal = _undecided(self._store, number)
        except Rejected as rejected:
            return record_rejection(self._store, call, rejected)
        # 却下のときに選んであった残すものも、記録に残す（何も消さないので、自動で残すものは数えない）
        left = _left(proposal.kept_claims, proposal.kept_docs)
        self._store.reject_proposal(number, at=stamp, by=by, call=call("ok"))
        return Reply(ok=True, text=tr(t"提案 x{number} を却下した（何も消していない）"))


@dataclass(frozen=True)
class Selection:
    """提案のうち、実際に消すものと、自動で残すもの。"""

    # 消す主張の id と文書の番号（提案 − 人が残すにしたもの − 自動で残すもの）。小さい順
    claims: tuple[int, ...] = ()
    docs: tuple[int, ...] = ()
    # 人は消すにしたが、残すものが引いている・指しているか、掃除で提案のあとに使われたので残すもの
    # （`c2`・`d5` → 理由の文）
    held: Mapping[str, str] = field(default_factory=dict)

    def kept(self, proposal: Proposal) -> tuple[tuple[int, ...], tuple[int, ...]]:
        """提案のうち、消さないものを返す（人が残すにしたものと、自動で残すもの）。

        Args:
            proposal: 提案。

        Returns:
            主張の id と文書の番号。どちらも小さい順。
        """
        claims, docs = set(self.claims), set(self.docs)
        return (
            tuple(i for i in proposal.claims if i not in claims),
            tuple(n for n in proposal.docs if n not in docs),
        )


@dataclass(frozen=True)
class ProposalView:
    """承認画面に出す、提案 1 件の中身。"""

    proposal: Proposal
    # 今ある対象の主張と、文書の欄と大きさ（番号の順。消えたものは載らない）
    claims: tuple[Claim, ...]
    docs: tuple[tuple[DocMeta, int], ...]
    # 消すものの文書の大きさの合計（バイト）
    size: int
    # 消すものの今の中身の指紋。人が見た指紋として、実行に渡す（何も残さなければ、提案の全部の指紋と同じ）
    digest: str
    # 提案の全部の、今の中身の指紋
    whole: str
    # 提案のうち消すものと、自動で残すもの
    chosen: Selection
    # 期限を過ぎていれば真
    expired: bool
    # 束の主張が束の外の主張を置き換えていることの知らせ（1 件 1 行）
    replaced: tuple[str, ...] = ()

    @property
    def changed(self) -> bool:
        """提案したあとで中身が変わっていれば真（全部の今の指紋が保存した指紋と違う。実行は断られる）。"""
        return self.whole != self.proposal.digest

    @property
    def pending(self) -> bool:
        """まだ決めていなくて、期限内なら真（承認・却下できる）。"""
        return self.proposal.state == "pending" and not self.expired


class ShowProposals:
    """承認画面に出す提案を読む。MCP にも CLI にも出さない（候補と中身の一覧は人の画面だけ。ADR 0038）。"""

    def __init__(self, store: Store, docs: DocStore, clock: Clock = local_now) -> None:
        """使う保存先と文書の置き場を受け取る。

        Args:
            store: 主張の保存先。
            docs: 文書の置き場。
            clock: 今の日時を返す関数。
        """
        self._store = store
        self._docs = docs
        self._clock = clock

    def pending(self) -> list[tuple[Proposal, int]]:
        """承認待ち（未決で期限内）の提案を、番号の順に返す。

        一覧に出すためのもので、中身の指紋は作らない（文書のファイルを全部読むので、中身を開いたときと
        実行のときだけ作る）。

        Returns:
            提案と、今ある対象の文書の大きさの合計（バイト）の組。
        """
        now = to_stamp(self._clock())
        return [
            (p, sum(self._docs.size(n) or 0 for n in p.docs))
            for p in self._store.proposals()
            if p.state == "pending" and now <= p.expires_at
        ]

    def one(self, number: int) -> ProposalView | None:
        """提案を 1 件読む。

        Args:
            number: 提案の番号。

        Returns:
            提案の中身。無い番号なら None。
        """
        found = self._store.proposals([number])
        return self._view(found[0]) if found else None

    def _view(self, proposal: Proposal) -> ProposalView:
        """提案の対象を今の保存先と文書の置き場から読み、指紋を作り直す。

        Args:
            proposal: 提案。

        Returns:
            提案の中身。
        """
        claims = tuple(self._store.claims(proposal.claims))
        docs = tuple(
            (meta, self._docs.size(n) or 0)
            for n in proposal.docs
            if (meta := self._docs.meta(n)) is not None
        )
        found = {claim.id: claim for claim in claims}
        now = self._clock()
        # 何も残さない束なら、依存を見るための保存先の全部の読み出しは要らない（掃除は、今も候補かをいつも見る）
        chosen = (
            select(self._store, self._store.snapshot(with_calls=False), self._docs, proposal, now)
            if proposal.kind == "sweep" or proposal.kept_claims or proposal.kept_docs
            else Selection(proposal.claims, proposal.docs)
        )
        # ponytail: 開くたび・選び直すたびに全部の文書のファイルを読む（掃除は、今も候補かを見るためにもう 1 回）。
        # 遅くなったら、文書ごとの指紋を持つ
        rows = _rows(proposal.claims, found, proposal.docs, self._docs)
        dropped = set(chosen.docs)
        return ProposalView(
            proposal=proposal,
            claims=claims,
            docs=docs,
            size=sum(size for meta, size in docs if meta.id in dropped),
            digest=_digest(rows, chosen),
            expired=to_stamp(now) > proposal.expires_at,
            # 知らせは、実際に消す主張で数える（置き換え元を残すなら、それは消す束の外になる）
            replaced=tuple(
                replaced_outside(
                    [c for c in claims if c.id in set(chosen.claims)], frozenset(chosen.claims)
                )
            ),
            chosen=chosen,
            whole=_digest(rows),
        )


def _kept(proposals: Sequence[Proposal]) -> set[int]:
    """前の提案で、人が「残す」にしたままの文書を返す。いちばん新しい人の判断に従う。

    初めから「残す」で入れたのに残っていないものは、人が署名して外した。それ以外の「残す」になっていないものは、
    判断と数えない（束と、前の版の掃除は、前の「残す」を引き継いでいない）。

    Args:
        proposals: 提案の全部（状態は問わない）。番号の小さい順。

    Returns:
        文書の番号。
    """
    kept: set[int] = set()
    for proposal in proposals:
        kept = kept.difference(proposal.carried_docs).union(proposal.kept_docs)
    return kept


def select(
    store: Store, snapshot: Snapshot, docs: DocStore, proposal: Proposal, now: datetime
) -> Selection:
    """提案のうち実際に消すものを決める。人が残すにしたものと、自動で残すものを除く。

    掃除で自動で残すのは、提案のあとで使われて、今は掃除の候補でない原文（sweep_candidates）。

    束で自動で残すのは、人が残すにしたものが頼っているもの。
    頼っているものは、残す主張が出所にしている文書（同じ取得元の別の版を含む）・残すまとめが本文に書いている
    文書・残す主張が根拠か置き換え元として指している主張。断る条件（still_cited・depended_on）と同じ関数で、
    残すものからの参照だけを見る。新しく残すものが出なくなるまで繰り返す（残すことになったものが、さらに別の
    ものに頼っていることがある）。提案の外からの参照はここでは見ない（実行のときに check が断る）。

    Args:
        store: 主張の保存先。呼び出しの記録から、使われた文書を読む。
        snapshot: 保存先の中身。
        docs: 文書の置き場。
        proposal: 提案（人が残すにしたものを持つ）。
        now: 今の日時。

    Returns:
        消すものと、自動で残すものの理由。
    """
    out_claims = set(proposal.kept_claims) & set(proposal.claims)
    out_docs = set(proposal.kept_docs) & set(proposal.docs)
    if proposal.kind == "sweep":
        unused = set(sweep_candidates(snapshot, docs, now, _used(store, now)))
        left = [n for n in proposal.docs if n not in out_docs]
        return Selection(
            docs=tuple(n for n in left if n in unused),
            held={
                f"d{n}": tr(
                    t"d{n} は提案のあとで使われた（読まれた・取り直された・引かれたのどれか）"
                )
                for n in left
                if n not in unused
            },
        )
    by_id = {claim.id: claim for claim in snapshot.claims}
    notes = set(docs.notes())
    held: dict[str, str] = {}
    while True:
        claims = tuple(i for i in proposal.claims if i not in out_claims)
        numbers = tuple(n for n in proposal.docs if n not in out_docs)
        if not out_claims and not out_docs:
            return Selection(claims, numbers)
        staying = replace(
            snapshot, claims=tuple(by_id[i] for i in sorted(out_claims) if i in by_id)
        )
        pointed = dict(_pointing(staying.claims, frozenset(claims)))
        refs = _references(staying, docs, frozenset(), notes - out_docs)
        cited = {n: line for n in numbers if (line := _citing(refs, docs, n)) is not None}
        if not pointed and not cited:
            return Selection(claims, numbers, held)
        held |= {f"c{i}": line for i, line in pointed.items()}
        held |= {f"d{n}": line for n, line in cited.items()}
        out_claims |= pointed.keys()
        out_docs |= cited.keys()


def _left(claims: Sequence[int], docs: Sequence[int]) -> str:
    """残したものを、呼び出しの記録に足す形にする。

    Args:
        claims: 残した主張の id。
        docs: 残した文書の番号。

    Returns:
        ` 残した: 主張 1 件・文書 2 本（c3、d1、d2）`。何も残していなければ空（記録は前の版と同じ形）。
    """
    if not claims and not docs:
        return ""
    names = tr("、").join([*(f"c{i}" for i in claims), *(f"d{n}" for n in docs)])
    return tr(t" 残した: 主張 {len(claims)} 件・文書 {len(docs)} 本（{names}）")


def replaced_outside(claims: Sequence[Claim], bundle: Set[int]) -> list[str]:
    """束の主張が束の外の主張を置き換えていることを、1 件 1 行で知らせる（断りはしない）。

    Args:
        claims: 束の主張。
        bundle: 消す主張の id。

    Returns:
        `c2 は c1 を置き換えた。消すと c1 は閉じたまま残り、置き換え先は無くなる` の行。番号の順。
    """
    return [
        tr(
            t"c{c.id} は c{c.supersedes} を置き換えた。消すと c{c.supersedes} は閉じたまま残り、",
            "置き換え先は無くなる",
        )
        for c in sorted(claims, key=lambda c: c.id)
        if c.supersedes is not None and c.supersedes not in bundle
    ]


def sweep_candidates(
    snapshot: Snapshot, docs: DocStore, now: datetime, used: Collection[str]
) -> list[int]:
    """引かれていない原文の掃除の候補を返す。MCP にも CLI にも出さない（承認画面が使う）。

    候補は、サーバーが取った原文（入り方が direct か reader）のうち、同じ取得元のどの版も、どの主張（閉じた
    ものも含む）の出所にも、どのまとめの題と本文にも書かれておらず（読み方は _references）、この SWEEP_DAYS 日に
    fetch_doc・read_doc に渡されておらず、全部の版が原文で最後に確かめた日時の形が正しく、その最大が
    SWEEP_DAYS 日以上前のもの。渡された本文（given）の版は候補にしない。
    本文の読めないまとめがどの原文を書いているかは分からないので、消す前に別に断る（_unreadable）。

    Args:
        snapshot: 保存先の中身（主張と出所）。
        docs: 文書の置き場。
        now: 今の日時。
        used: この SWEEP_DAYS 日に fetch_doc・read_doc に渡された値（文書の番号か URL）。

    Returns:
        原文の番号。小さい順。
    """
    held = set(_references(snapshot, docs, frozenset(), frozenset())) | _touched(docs, used)
    before = to_stamp(now - timedelta(days=SWEEP_DAYS))
    origins = {meta.origin for n in docs.originals() if (meta := docs.meta(n)) and meta.origin}
    found: list[int] = []
    for origin in origins:
        group = [meta for n in docs.by_origin(origin) if (meta := docs.meta(n)) is not None]
        odd = any(m.kind != "source" or not is_stamp(m.updated_at) for m in group)
        if odd or any(m.id in held for m in group) or max(m.updated_at for m in group) > before:
            continue
        found += [meta.id for meta in group if meta.via in FETCHED]
    return sorted(found)


def _used(store: Store, now: datetime) -> list[str]:
    """この SWEEP_DAYS 日に、fetch_doc・read_doc に渡された値を返す。

    Args:
        store: 主張の保存先（呼び出しの記録）。
        now: 今の日時。

    Returns:
        渡された値（URL か文書の番号。read_doc の主張の番号も混ざる）。
    """
    return store.recent_queries(USING_TOOLS, to_stamp(now - timedelta(days=SWEEP_DAYS)))


def _touched(docs: DocStore, used: Collection[str]) -> set[int]:
    """渡された値が指す文書の番号を返す。URL はその取得元の全部の版を指す。

    Args:
        docs: 文書の置き場。
        used: fetch_doc・read_doc に渡された値。

    Returns:
        文書の番号。主張の番号など、文書を指さない値は飛ばす。
    """
    found: set[int] = set()
    for value in used:
        number = parse_doc_id(value)
        if number is not None:
            found.add(number)
        elif (origin := _origin(value)) is not None:
            found.update(docs.by_origin(origin))
    return found


def _origin(value: str) -> str | None:
    """値が URL なら、原文の取得元の形にそろえて返す。

    Args:
        value: 呼び出しの記録に残った値（エージェントが渡したまま）。

    Returns:
        そろえた URL。URL でないか、URL として読めない（`https://[` など）ときは None。
    """
    # 見えない字の混ざった URL も read_doc は読めるので、そろえてから見る
    origin = clean_origin(value)
    return origin if is_url(origin) else None


def check(
    snapshot: Snapshot,
    ops: OpsStore,
    docs: DocStore,
    claims: Sequence[int],
    numbers: Sequence[int],
    *,
    kind: str,
) -> None:
    """消してよいかを、保存先を見て確かめる。閉じた主張も含めて全部を見る（ADR 0038）。

    Args:
        snapshot: 保存先の中身。
        ops: 操作の記録の保存先。
        docs: 文書の置き場。
        claims: 消す主張の id。
        numbers: 消す文書の番号。
        kind: bundle なら、文書が束の主張から引かれていることも確かめる。

    Raises:
        Rejected: 当たる条件があるとき。最初の 1 つだけ（not_found・not_closed・not_in_bundle・depended_on・
            in_procedure・unreadable_note・still_cited の順に見る）。
    """
    by_id = {claim.id: claim for claim in snapshot.claims}
    bundle = frozenset(claims)
    checks: list[Callable[[], Problem | None]] = [
        lambda: _missing(by_id, docs, claims, numbers),
        lambda: _open(by_id, claims),
        lambda: _outside(snapshot, docs, bundle, numbers) if kind == "bundle" else None,
        lambda: _depended_on(snapshot.claims, bundle),
        lambda: _in_procedure(ops, bundle),
        lambda: _unreadable(docs) if numbers else None,
        lambda: _still_cited(snapshot, docs, bundle, numbers),
    ]
    for found in checks:
        problem = found()
        if problem is not None:
            raise Rejected([problem])


def _read(
    claims: Sequence[str], docs: Sequence[str], reason: str, today: date
) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """提案の入力を読む。入力だけで分かる不備は、全部まとめて断る。

    Args:
        claims: 消す主張の id。
        docs: 消す文書。
        reason: 消す理由。
        today: 今日。

    Returns:
        主張の id と文書の番号。どちらも重ねずに小さい順。

    Raises:
        Rejected: 形の誤り・どちらも空・件数の上限超え・理由が無いか長すぎるとき。
    """
    reader = Reader(today)
    claim_ids = [reader.claim_id(value) for value in claims]
    numbers = [parse_doc_id(value) for value in docs]
    reader.problems += [
        Problem("bad_value", tr(t"文書は doc:d12 の形で渡す（受け取った値: {shown(value)}）"))
        for value, number in zip(docs, numbers, strict=True)
        if number is None
    ]
    if not claims:
        reader.problems.append(
            Problem(
                "empty_proposal",
                tr(
                    "claims に、消す主張を 1 件以上渡す（文書だけは提案できない。docs は束の主張が引く文書だけ）"
                ),
            )
        )
    if len(claims) + len(docs) > MAX_DISPOSAL:
        reader.problems.append(
            Problem(
                "too_long",
                tr(
                    t"claims と docs は合わせて {MAX_DISPOSAL} 件まで。調べ物 1 回分ずつ分けて提案する"
                ),
            )
        )
    if not reason.strip():
        reader.problems.append(
            Problem("no_reason", tr("reason に、消す理由を書く（例: 間違って登録した）"))
        )
    reader.problems += length_problems(reasons=[reason.strip()])
    reader.check()
    return tuple(sorted(set(claim_ids))), tuple(sorted({n for n in numbers if n is not None}))


def _new(
    by: str,
    kind: str,
    reason: str,
    claims: Sequence[int],
    numbers: Sequence[int],
    found: Mapping[int, Claim],
    docs: DocStore,
    now: datetime,
) -> NewProposal:
    """提案を組み立てる。期限は PROPOSAL_DAYS 日後。

    Args:
        by: 出した相手の名前。
        kind: bundle か sweep。
        reason: 消す理由。
        claims: 消す主張の id。
        numbers: 消す文書の番号。
        found: 主張の id から主張への対応（指紋を作る）。
        docs: 文書の置き場。
        now: 今の日時。

    Returns:
        保存先に渡す提案。
    """
    return NewProposal(
        created_at=to_stamp(now),
        expires_at=to_stamp(now + timedelta(days=PROPOSAL_DAYS)),
        by=by[:MAX_CLIENT],
        kind=kind,
        reason=reason,
        claims=tuple(claims),
        docs=tuple(numbers),
        digest=_fingerprint(claims, found, numbers, docs),
    )


def _fingerprint(
    claims: Sequence[int], found: Mapping[int, Claim], numbers: Sequence[int], docs: DocStore
) -> str:
    """対象の中身の指紋を作る。提案のあとで対象が変われば、指紋も変わる。

    Args:
        claims: 主張の id。
        found: 主張の id から主張への対応。無い主張は「無い」として指紋に入る。
        numbers: 文書の番号。
        docs: 文書の置き場。無い文書は「無い」として指紋に入る。

    Returns:
        _rows の行を並べた JSON の SHA-256（16 進）。
    """
    return _digest(_rows(claims, found, numbers, docs))


def _rows(
    claims: Sequence[int], found: Mapping[int, Claim], numbers: Sequence[int], docs: DocStore
) -> dict[str, list[list[object]]]:
    """指紋にする行を作る（文書のファイルを全部読む）。

    Args:
        claims: 主張の id。
        found: 主張の id から主張への対応。無い主張は「無い」として入る。
        numbers: 文書の番号。
        docs: 文書の置き場。無い文書は「無い」として入る。

    Returns:
        主張は番号・本文・閉じた日時・引用の数、文書は番号と中身（_content）の行。どちらも番号の順。
    """
    return {
        "claims": [
            [i, c.text, c.closed_at, len(c.cites)] if (c := found.get(i)) is not None else [i, None]
            for i in sorted(claims)
        ],
        "docs": [[n, *_content(docs, n)] for n in sorted(numbers)],
    }


def _digest(rows: Mapping[str, list[list[object]]], only: Selection | None = None) -> str:
    """行から指紋を作る。消すものだけの指紋は、全部の行から、その番号の行だけを残して作る。

    Args:
        rows: _rows の行。
        only: 消すもの。None なら全部の行。

    Returns:
        行を並べた JSON の SHA-256（16 進）。消すものが提案の全部なら、全部の指紋と同じになる。
    """
    if only is not None:
        chosen = {"claims": set(only.claims), "docs": set(only.docs)}
        rows = {kind: [row for row in rows[kind] if row[0] in chosen[kind]] for kind in rows}
    # ASCII に逃がす。手で直した 1 行目に、文字として書けない符号（片割れのサロゲート）があっても落ちない
    return _sha256(json.dumps(rows, separators=(",", ":")))


def _content(docs: DocStore, number: int) -> list[object]:
    """文書の中身を、指紋の行に入れる形にする。ファイルを読み直すので、手で直されても気づく。

    最後に確かめた（書き換えた）日時は入れない。原文では、中身が同じ取り直しでも進み、承認画面にも出さない
    （使われたことは、掃除の候補かどうかで見る）。まとめでは、書き換えれば版も進む。ファイルの大きさと 1 行目の
    書き方も、取り直すと版の欄が足されて変わることがあるので、読めるときは入れない（ADR 0038）。

    Args:
        docs: 文書の置き場。
        number: 文書の番号。

    Returns:
        日時のほかの欄と、本文の SHA-256（16 進）。1 行目か本文が読めなければ、ファイルの大きさと、ファイル
        全体の SHA-256（文字として読めなければ None）。ファイルが無ければ、どちらも None。
    """
    found = docs.read(number)
    if found is None:
        text = docs.file_text(number)
        return [docs.size(number), None if text is None else _sha256(text)]
    meta, body = found
    return [asdict(replace(meta, updated_at="")), _sha256(body)]


def _sha256(text: str) -> str:
    """文の SHA-256 を返す。

    Args:
        text: 文。

    Returns:
        16 進の 64 字。
    """
    return hashlib.sha256(text.encode()).hexdigest()


def _undecided(store: Store, number: int) -> Proposal:
    """未決の提案を読む。

    Args:
        store: 主張の保存先。
        number: 提案の番号。

    Returns:
        提案。

    Raises:
        Rejected: 無い提案（not_found）か、既に実行・却下した提案（already_decided）のとき。
    """
    found = store.proposals([number])
    if not found:
        raise refuse("not_found", tr(t"x{number} という提案は無い"))
    if found[0].state != "pending":
        at = found[0].decided_at
        executed = tr(t"x{number} は {at} に実行した")
        rejected = tr(t"x{number} は {at} に却下した")
        raise refuse("already_decided", executed if found[0].state == "executed" else rejected)
    return found[0]


def _open_proposal(store: Store, number: int, now: datetime) -> Proposal:
    """未決で期限内の提案を読む。

    Args:
        store: 主張の保存先。
        number: 提案の番号。
        now: 今の日時。

    Returns:
        提案。

    Raises:
        Rejected: 無い提案（not_found）・決めた提案（already_decided）・期限を過ぎた提案（expired）のとき。
    """
    proposal = _undecided(store, number)
    if to_stamp(now) > proposal.expires_at:
        raise refuse(
            "expired",
            tr(t"x{number} は期限（{proposal.expires_at}）を過ぎたので消さない。提案を出し直す"),
        )
    return proposal


def _missing(
    by_id: Mapping[int, Claim], docs: DocStore, claims: Sequence[int], numbers: Sequence[int]
) -> Problem | None:
    """無い主張と文書を挙げる。

    Args:
        by_id: 主張の id から主張への対応。
        docs: 文書の置き場。
        claims: 消す主張の id。
        numbers: 消す文書の番号。

    Returns:
        not_found の不備。全部あれば None。
    """
    missing = [f"c{i}" for i in claims if i not in by_id]
    missing += [f"d{n}" for n in numbers if docs.meta(n) is None]
    if not missing:
        return None
    return Problem(
        "not_found", tr(t"{tr('、').join(missing)} は無い（消したもの・本文の無い文書を含む）")
    )


def _open(by_id: Mapping[int, Claim], claims: Sequence[int]) -> Problem | None:
    """閉じていない主張を挙げる。

    Args:
        by_id: 主張の id から主張への対応。
        claims: 消す主張の id（どれもある）。

    Returns:
        not_closed の不備。全部閉じていれば None。
    """
    opened = [f"c{i}" for i in claims if by_id[i].closed_at is None]
    if not opened:
        return None
    return Problem(
        "not_closed",
        tr(
            t"{tr('、').join(opened)} は閉じていない。消すのは閉じた主張だけ。retire で、理由に誤登録と書いて閉じてから",
            "提案する",
        ),
    )


def _outside(
    snapshot: Snapshot, docs: DocStore, bundle: Set[int], numbers: Sequence[int]
) -> Problem | None:
    """束のどの主張からも引かれていない文書を挙げる（束に入れられるのは、束の主張が引く文書だけ）。

    Args:
        snapshot: 保存先の中身。
        docs: 文書の置き場。
        bundle: 消す主張の id。
        numbers: 消す文書の番号。

    Returns:
        not_in_bundle の不備。全部が束の主張から引かれていれば None。
    """
    locators = {source.id: source.locator for source in snapshot.sources}
    cited = cited_by(
        (
            locators.get(cite.source, "")
            for c in snapshot.claims
            if c.id in bundle
            for cite in c.cites
        ),
        docs,
    )
    loose = [f"d{n}" for n in numbers if n not in cited]
    if not loose:
        return None
    return Problem(
        "not_in_bundle",
        tr(
            t"{tr('、').join(loose)} は束のどの主張からも引かれていない。docs には、束の主張が出所にしている文書",
            "（doc:d<番号> か、原文なら取得元の URL）だけを渡す",
        ),
    )


def _unreadable(docs: DocStore) -> Problem | None:
    """本文の読めないまとめ（1 行目が読めず、まとめかどうか分からない文書を含む）を挙げる。

    どの文書を本文に書いているか確かめられないので、あれば文書は消さない（安全な側に倒す）。

    Args:
        docs: 文書の置き場。

    Returns:
        unreadable_note の不備。無ければ None。
    """
    found = sorted({*docs.unreadable(), *(n for n in docs.notes() if docs.body(n) is None)})
    if not found:
        return None
    return Problem(
        "unreadable_note",
        tr(
            t"本文の読めないまとめがある（{tr('、').join(f'd{n}' for n in found)}）。どの文書を書いているか確かめられ",
            "ないので、文書は消さない。ファイルを直してから出し直す",
        ),
    )


def _depended_on(claims: Sequence[Claim], bundle: Set[int]) -> Problem | None:
    """束の外の主張（閉じたものも含む）から、根拠か置き換え元として指されている束の主張を挙げる。

    Args:
        claims: 保存先の主張の全部。
        bundle: 消す主張の id。

    Returns:
        depended_on の不備。無ければ None。
    """
    found = [line for _, line in _pointing(claims, bundle)]
    if not found:
        return None
    return Problem(
        "depended_on",
        tr(
            t"束の外の主張が、束の主張を指している（{tr('、').join(found)}）。指している主張も束に入れる",
            "（閉じていなければ先に retire する）か、指されている主張を束から外す",
        ),
    )


def _pointing(claims: Sequence[Claim], bundle: Set[int]) -> list[tuple[int, str]]:
    """束の外の主張から、根拠か置き換え元として指されている束の主張を、1 つの指し方ごとに挙げる。

    Args:
        claims: 指している側として見る主張。
        bundle: 消す主張の id。

    Returns:
        指されている主張の id と、`c2 を c5 が根拠にしている` か `c2 を c5 が置き換えた` の組。
    """
    found: list[tuple[int, str]] = []
    for claim in claims:
        if claim.id in bundle:
            continue
        found += [
            (b.claim, tr(t"c{b.claim} を c{claim.id} が根拠にしている"))
            for b in claim.based_on
            if b.claim in bundle
        ]
        if claim.supersedes is not None and claim.supersedes in bundle:
            found.append((claim.supersedes, tr(t"c{claim.supersedes} を c{claim.id} が置き換えた")))
    return found


def _in_procedure(ops: OpsStore, bundle: Set[int]) -> Problem | None:
    """手順（捨てたものと、置き換えられたもの以外）の根拠になっている束の主張を挙げる。

    Args:
        ops: 操作の記録の保存先。
        bundle: 消す主張の id。

    Returns:
        in_procedure の不備。無ければ None。
    """
    used = [
        tr(t"c{i} は p{p.id}")
        for p in sorted(ops.procedures(), key=lambda p: p.id)
        if is_live(p) and p.state != "dropped"
        for i in p.claims
        if i in bundle
    ]
    if not used:
        return None
    return Problem(
        "in_procedure",
        tr(
            t"手順の根拠になっている（{tr('、').join(used)}）。decide_procedure の claims に残す根拠だけを渡して",
            "外すか、その主張を束から外す",
        ),
    )


def _still_cited(
    snapshot: Snapshot, docs: DocStore, bundle: Set[int], numbers: Sequence[int]
) -> Problem | None:
    """束の外から引かれている文書を挙げる（同じ取得元の別の版が引かれている原文を含む）。

    Args:
        snapshot: 保存先の中身。
        docs: 文書の置き場。
        bundle: 消す主張の id。
        numbers: 消す文書の番号。

    Returns:
        still_cited の不備。無ければ None。
    """
    refs = _references(snapshot, docs, bundle, frozenset(numbers))
    found = [line for n in numbers if (line := _citing(refs, docs, n)) is not None]
    if not found:
        return None
    return Problem(
        "still_cited",
        tr(
            t"束の外から引かれている文書がある（{tr('、').join(found)}）。引いている主張・まとめも束に入れるか、",
            "その文書を束から外す",
        ),
    )


def _references(
    snapshot: Snapshot, docs: DocStore, claims: Set[int], numbers: Set[int]
) -> dict[int, str]:
    """文書ごとに、それを出所にしている主張か、題か本文に書いているまとめを 1 つ返す。

    主張の出所は `transfer.cited_by` と同じに読む（`doc:d<番号>` とその文書、URL とその取得元の原文の全部の版）。
    まとめの題と本文は、`doc:d<番号>`（全角・大文字もそろえる）と、取得元の URL か、URL に入っている論文の番号
    （url_finder）を見る。URL でない出所（`arXiv:2401.00001`・`command:curl https://…`）も、url_finder で見る。
    読めないまとめは何も書いていないと読むので、消す前に別に断る（_unreadable）。

    Args:
        snapshot: 保存先の中身（閉じた主張も含む）。
        docs: 文書の置き場。
        claims: 数えない主張の id（消す束）。
        numbers: 数えないまとめの番号（消す束）。

    Returns:
        文書の番号から、引いているもの（`c12` か `まとめ d30`）への対応。番号の小さい主張、まとめの順に先のもの。
    """
    locators = {source.id: source.locator for source in snapshot.sources}
    metas = (docs.meta(n) for n in docs.originals())
    find_origins = url_finder({meta.origin for meta in metas if meta is not None})

    def written(text: str) -> set[int]:
        return {n for origin in find_origins(text) for n in docs.by_origin(origin)}

    refs: dict[int, str] = {}
    for claim in snapshot.claims:
        if claim.id not in claims:
            cited = [locators.get(cite.source, "") for cite in claim.cites]
            others = "\n".join(locator for locator in cited if not is_url(locator))
            for n in cited_by(cited, docs) | written(others):
                refs.setdefault(n, f"c{claim.id}")
    for note in docs.notes():
        if note not in numbers and (found := docs.read(note)) is not None:
            text = f"{found[0].title}\n{found[1]}"
            for n in sorted(mentioned_docs(text) | written(text)):
                refs.setdefault(n, tr(t"まとめ d{note}"))
    return refs


def _citing(refs: Mapping[int, str], docs: DocStore, number: int) -> str | None:
    """文書か、同じ取得元の別の版を引いているものを 1 つ挙げる。

    Args:
        refs: 文書の番号から、引いているものへの対応。
        docs: 文書の置き場。
        number: 文書の番号。

    Returns:
        `d5 は c12 から引かれている` か `d5 と同じ取得元の d7 が c12 から引かれている`。どれも引かれていなければ None。
    """
    meta = docs.meta(number)
    others = docs.by_origin(meta.origin) if meta is not None else []
    for version in [number, *sorted(set(others) - {number})]:
        if version in refs:
            if version == number:
                return tr(t"d{number} は {refs[version]} から引かれている")
            return tr(t"d{number} と同じ取得元の d{version} が {refs[version]} から引かれている")
    return None
