"""操作の記録と手順の形。主張（records.py）とは別の保存先に入る。

3 つの層を持つ。記録（Run と Op）は機械が記録のファイルから取り込み、ステップ（Step）は呼ぶ側の
エージェントが記録を読んで業務の段階の粒度に書き、手順（Procedure）はステップの列で、人が採否を決める。
"""

from dataclasses import dataclass

# 操作がどこから来たか
ORIGINS = {"record": "記録から", "shared": "配られた", "fix": "人が足した"}
# ステップの結果。ダメだった・要らなかったステップも残し、次に同じ道を通らないための材料にする
RESULTS = {"ok": "通った", "failed": "ダメだった", "unneeded": "要らなかった"}
# 手順の状態
STATES = {"pending": "未", "adopted": "採用", "dropped": "捨てた"}
# 語彙の種類。操作の名前に使うのは action・check・read、run の環境と業務に使うのは env と task
VOCAB_KINDS = {
    "action": "状態を変える操作",
    "check": "確かめる操作",
    "read": "調べる読み取り",
    "env": "環境の名前",
    "task": "業務の名前",
}
OP_KINDS = ("action", "check", "read")


@dataclass(frozen=True)
class Vocab:
    """語彙 1 つ。名前の登録簿で、当てる生の文字列のパターンも持つので、2 回目からは自動で当たる。"""

    name: str
    kind: str
    # 生の文字列（ツール名とコマンド）に当てる正規表現。空なら自動では当てない（names で名前を渡す）
    raw: str
    note: str


@dataclass(frozen=True)
class RawCall:
    """記録のファイルから読んだ、1 回のツール呼び出し。名前（語彙）はまだ当てていない。"""

    # 記録の中の順番（1 から）。from と to はこの番号で範囲を切る
    position: int
    tool: str
    # シェル（Bash・PowerShell）ならコマンドの全文。ほかのツールは空
    command: str
    target: str
    ok: bool
    reason: str
    at: str
    trace: str
    # 結果をまだ待っている（記録のいちばん最後の応答の呼び出しで、結果が無い）。取り込まない
    waiting: bool = False


@dataclass(frozen=True)
class NewRun:
    """これから取り込む 1 回の実行。"""

    task: str
    env: str
    env_kind: str
    who: str
    # 取り込んだ日時
    at: str
    # 元の記録の場所
    source: str
    # 最初の操作の日時
    started_at: str
    # ゴールに着いたか。記録から機械で判定する
    reached: bool


@dataclass(frozen=True)
class Run(NewRun):
    """取り込んだ 1 回の実行。環境は run が持ち、操作ごとには持たない。"""

    id: int


@dataclass(frozen=True)
class NewOp:
    """これから取り込む操作。1 回のツール呼び出しが 1 つ。"""

    # 実行の中での順番（1 から）
    seq: int
    name: str
    # 何に対してか。機械がコマンドから抜き、抜けなければ空
    target: str
    # コマンドの全文。シェル以外の呼び出しは持たない（空）。heredoc の中身も落とさない（落とすと
    # 実行できない）が、秘密に見える値は `***` に替えてある
    command: str
    # コマンドを上限で切ったときの、元の字数（秘密の値を伏せたあと）。切っていなければ None
    cut_from: int | None
    ok: bool
    # ダメだった理由（エラーの本体）。通った操作は空
    reason: str
    at: str
    # 状態を変える操作か
    changes: bool
    # 重複を弾く鍵。記録の中の呼び出しの id。保存先の中で一意
    trace: str
    origin: str


@dataclass(frozen=True)
class Op(NewOp):
    """記録した操作。過去として変わらないので、状態は書き込まず、結果と時刻から導く。"""

    id: int


@dataclass(frozen=True)
class NewStep:
    """これから入れるステップ。業務の 1 段階。"""

    # 何をする段階か
    name: str
    # 既存のスキルの名前。あれば指すだけで、本文（body）は持たない
    skill: str
    # やること。スキルが無いときに SKILL.md のような形で書く
    body: str
    result: str
    # 元になった操作の id。記録に残らない判断のステップは空でよい
    ops: tuple[int, ...]


@dataclass(frozen=True)
class Step(NewStep):
    """手順のステップ。"""

    id: int
    # 人が書き足した注
    note: str


@dataclass(frozen=True)
class NewProcedure:
    """これから作る手順（下書き）。"""

    task: str
    made_at: str
    # 根拠にした主張の id（保存先が違うので、つながりにはしない）
    claims: tuple[int, ...]
    recheck_days: int | None
    # 全文検索用のコピー（procedures.procedure_index）
    search_index: str


@dataclass(frozen=True)
class Procedure:
    """手順。ステップの列で、人が採否を決める。直して採るときは新しい手順を作って置き換える。"""

    id: int
    task: str
    state: str
    made_at: str
    decided_at: str | None
    # 引いた日時と、引いて通った日時
    used_at: str | None
    used_ok_at: str | None
    claims: tuple[int, ...]
    recheck_days: int | None
    replaced_by: int | None


@dataclass(frozen=True)
class Failure:
    """ある環境で、ある名前の操作がダメだった回数。"""

    env: str
    name: str
    times: int
    # いちばん新しいダメだった理由
    reason: str


@dataclass(frozen=True)
class StepTally:
    """同じ名前のステップをたどった回数（スキルやフックにする候補）。"""

    name: str
    times: int
    # そのステップが指している既存のスキル。無ければ空
    skill: str
    # そのステップを持つ手順の id（番号の順）
    procedures: tuple[int, ...]


@dataclass(frozen=True)
class Seen:
    """ある環境で、ある名前の操作が通った・ダメだった回数と、最後の日時（鮮度）。"""

    env: str
    name: str
    ok_times: int
    failed_times: int
    # 最後に通った日時と、最後にダメだった日時。無ければ None
    last_ok: str | None
    last_failed: str | None
