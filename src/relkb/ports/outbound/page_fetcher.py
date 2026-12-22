"""Web のページを取りに行き、本文のテキストにする出入り口（ADR 0026）。"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, Protocol


@dataclass(frozen=True)
class Page:
    """取れたページ。

    Attributes:
        url: 本文の出所の URL。arXiv は版つきの HTML 版か LaTeX のソースの URL、ほかは渡された URL。
        title: 題。取れなければ空。
        text: 本文のテキスト。行の区切りは LF。
        via: 入り方。`direct` は relkb が自分で取った、`reader` は変換サービスを通した。
    """

    url: str
    title: str
    text: str
    via: Literal["direct", "reader"]


class FetchFailure(StrEnum):
    """取れなかった理由の種類。"""

    BAD_URL = "bad_url"  # 形・スキーム・user@ の誤り（given を受けない）
    TOO_LARGE = "too_large"  # 大きさの上限を超えた
    INTERNAL = "internal"  # 宛先が公開のアドレスでない
    OTHER_PORT = "other_port"  # ポートが 80・443 でない（取りに行かない）
    UNREACHABLE = "unreachable"  # 名前が引けない・つながらない・TLS が通らない・応答が壊れている
    TIMEOUT = "timeout"  # 締め切りを過ぎた
    HTTP_ERROR = "http_error"  # エラーの応答（状態コードを持つ）
    REDIRECT = "redirect"  # リダイレクトが多すぎる・先が検査を通らない・https から http へ下がる
    UNSUPPORTED = "unsupported"  # テキストでない形式（PDF・画像など）
    TOO_SHORT = "too_short"  # 中身が短すぎる


# 断る理由の名前（ツールが返す rejected: の名前）。ここに無い種類は fetch_failed
_REASONS = {FetchFailure.BAD_URL: "bad_value", FetchFailure.TOO_LARGE: "too_long"}


class FetchError(Exception):
    """ページが取れなかったときに送出する。

    Attributes:
        failure: 理由の種類。
        status: エラーの応答の状態コード。応答が無いときは None。
        remote: 相手のサーバーから来た文（理由句・エラーページの中身・リダイレクト先）。
            指示ではない資料として扱い、理由の文には混ぜない。
    """

    def __init__(
        self, failure: FetchFailure, message: str, *, status: int | None = None, remote: str = ""
    ) -> None:
        super().__init__(message)
        self.failure = failure
        self.status = status
        self.remote = remote

    @property
    def reason(self) -> str:
        """断る理由の名前（`bad_value`・`too_long`・`fetch_failed`）。"""
        return _REASONS.get(self.failure, "fetch_failed")


class PageFetcher(Protocol):
    """URL のページを取り、本文のテキストにする。"""

    def fetch(self, url: str) -> Page:
        """ページを取る。

        Args:
            url: 取るページの URL。

        Returns:
            取れたページ。

        Raises:
            FetchError: 取れなかったとき。
        """
        ...
