"""ナレッジベースに入っているものの形（ADR 0004）。

欄の並びは、テキストの書き出しのキーの順になる。並べ替えると書き出しの差分が出る。
"""

from dataclasses import dataclass, field

# 推論は、根拠にした主張が閉じたら印が付くように、根拠の主張を必ず持つ（ADR 0035）
KINDS = {
    "fact": "事実",
    "inference": "推論",
    "decision": "決定",
    "procedure": "手順",
    "lesson": "教訓",
}


@dataclass(frozen=True)
class Citation:
    """主張が出所から引いた 1 か所。"""

    source: int
    quote: str
    at: str


@dataclass(frozen=True)
class Basis:
    """主張が根拠にした別の主張と、それが何に効いたか。"""

    claim: int
    effect: str


@dataclass(frozen=True)
class Claim:
    """主張。1 文〜1 段落の事実・決定・手順・教訓。閉じても消さない。"""

    id: int
    kind: str
    text: str
    scope: str
    valid_from: str
    valid_to: str | None
    recorded_at: str
    closed_at: str | None
    close_reason: str | None
    recheck_days: int | None
    about: tuple[int, ...]
    cites: tuple[Citation, ...]
    based_on: tuple[Basis, ...]
    supersedes: int | None


@dataclass(frozen=True)
class Entity:
    """対象。主張が何についてのものか。別名と短い定義を持ち、用語集を兼ねる。"""

    id: int
    name: str
    aliases: tuple[str, ...]
    definition: str


@dataclass(frozen=True)
class Source:
    """出所。主張の根拠がある場所。"""

    id: int
    locator: str


@dataclass(frozen=True)
class Call:
    """ツールの呼び出しか、スキル（MCP の resources）の読み出しの 1 回の記録。拒否されたもの・読めなかったものも残す。"""

    id: int
    client: str
    tool: str
    at: str
    query: str | None
    outcome: str
    returned: tuple[int, ...]
    wrote: tuple[int, ...]


# 痕跡の種類。主張と文書（まとめと原文）
TOMBSTONE_KINDS = ("claim", "doc")


@dataclass(frozen=True)
class Tombstone:
    """人が承認して消した主張か文書の痕跡（ADR 0038）。本文は持たず、番号を使い回さないために残す。"""

    # claim か doc
    kind: str
    # 主張なら c の番号、文書なら d の番号
    id: int
    # 消した日時（UTC）
    at: str
    # 承認した提案の番号。提案を通さずに消したときは None
    proposal: int | None
    reason: str
    # 主張なら、閉じた日時と、消したときの出所の引用の数（起動時の数の確かめに足す）。文書なら None
    closed_at: str | None
    cites: int | None
    # 文書なら、取得元と入り方（まとめはどちらも空）。主張なら None
    origin: str | None
    via: str | None


@dataclass(frozen=True)
class NewProposal:
    """これから作る、消す提案（ADR 0038）。人が承認するまで、知識は何も変えない。"""

    created_at: str
    # 期限の日時。過ぎたら実行しない
    expires_at: str
    # 出した相手の名前（呼び出しの相手か、承認画面）
    by: str
    # bundle（エージェントが出す、調べ物 1 回分の束）か sweep（サーバーが出す、引かれていない原文の掃除）
    kind: str
    reason: str
    # 消す主張と文書の番号。小さい順
    claims: tuple[int, ...]
    docs: tuple[int, ...]
    # 対象の中身の指紋（SHA-256 の 16 進）。実行の直前に作り直して照らす
    digest: str
    # 前の提案で人が「残す」にしていたので、初めから「残す」で入れる文書の番号。小さい順
    carried_docs: tuple[int, ...] = field(default=(), kw_only=True)


@dataclass(frozen=True)
class Proposal(NewProposal):
    """保存先にある、消す提案。書き出しにも取り込みにも入れない。"""

    id: int
    # pending・executed・rejected のどれか。期限切れは状態にせず、読むときに決める（ADR 0009）
    state: str
    # 実行か却下を決めた日時と、決めた人の識別。pending なら None
    decided_at: str | None
    decided_by: str | None
    # 人が「残す」にした主張と文書の番号（提案の中のものだけ。小さい順）。文書は carried_docs から始まる。
    # 自動で残したものは入れない（次の掃除が、人の判断として引き継ぐ）
    kept_claims: tuple[int, ...] = ()
    kept_docs: tuple[int, ...] = ()


@dataclass(frozen=True)
class Snapshot:
    """ナレッジベースの中身の全部。書き出しと取り込みの単位。"""

    claims: tuple[Claim, ...]
    entities: tuple[Entity, ...]
    sources: tuple[Source, ...]
    calls: tuple[Call, ...] = ()
    # 主張の痕跡と文書の痕跡。種類と番号の順
    tombstones: tuple[Tombstone, ...] = ()


@dataclass(frozen=True)
class NewCitation:
    """これから覚える主張の出所。場所は、そろえた形で持つ。"""

    locator: str
    quote: str
    at: str


@dataclass(frozen=True)
class NewEntity:
    """これから作る対象。"""

    name: str
    definition: str


@dataclass(frozen=True)
class NewAlias:
    """既にある対象に、これから足す別名。"""

    entity: int
    name: str


@dataclass(frozen=True)
class NewClaim:
    """検査を通った、これから覚える主張。保存先はこれを 1 つのトランザクションで書く。"""

    kind: str
    text: str
    scope: str
    valid_from: str
    recorded_at: str
    recheck_days: int | None
    text_index: str
    cites: tuple[NewCitation, ...]
    # 既にある対象は id、これから作る対象は NewEntity。渡された順を保つ
    about: tuple[int | NewEntity, ...]
    based_on: tuple[Basis, ...]
    replaces: int | None = None
    replace_reason: str | None = None
    replaced_valid_to: str | None = None
    # 本文の埋め込み。埋め込みの設定が無いときと、計算に失敗したときは None
    embedding: tuple[float, ...] | None = None
    # 既にある対象に足す別名と、それで作り直した、ほかの主張の全文検索用のコピー（主張の id とコピー）
    aliases: tuple[NewAlias, ...] = ()
    reindexed: tuple[tuple[int, str], ...] = ()


@dataclass(frozen=True)
class NewCall:
    """これから記録する呼び出し。"""

    client: str
    tool: str
    at: str
    query: str | None
    outcome: str
