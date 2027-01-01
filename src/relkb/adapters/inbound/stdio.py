"""MCP クライアントが標準入出力でつなぐ口（`relkb mcp`、ADR 0044）。

置き場は開かず、標準入力の JSON-RPC を、置き場を開いている relkb serve の今の口へ渡す。居なければ、使う人が居なくなると
止まる serve を裏で起動する。クライアントが待っているので、読み込みの重い fastmcp・mcp はここでは使わない（handover と同じ）。
"""

import fcntl
import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Iterable, Mapping
from contextlib import closing, suppress
from http.client import HTTPConnection, HTTPException, HTTPResponse
from typing import IO, Any

from relkb.adapters.home import AlreadyRunningError, Home
from relkb.adapters.inbound.handover import (
    CONNECT_SECONDS,
    MAX_BODY,
    name_header,
    no_token,
    reply_lost,
    serving_port,
    too_long,
)
from relkb.i18n import tr

# 裏で起動した serve の知らせを書く、データの置き場の中のファイル
LOG = "mcp.log"
# 裏の serve を起動する Python の文。-P を付けて動かす（付けないと、クライアントが開いているフォルダの json.py などを読む）
_SERVE = (
    "import sys; from relkb.adapters.inbound.cli import serve_clients; sys.exit(serve_clients())"
)
_POLL_SECONDS = 0.1
# 標準入力が閉じたあとで、返事を待っている要求を待つ秒数（fetch_doc は取得だけで 30 秒まで使う）
_DRAIN_SECONDS = 60
# JSON-RPC の、相手のせいでない失敗と、読めない本体の番号
_SERVER_ERROR = -32000
_PARSE_ERROR = -32700
_INVALID_REQUEST = -32600


# 返事を受け取れなくても送り直さない要求。ツールは書き込んだあとかもしれず、購読はもう知らせを渡したかもしれない
_ONCE = {"tools/call", "subscriptions/listen"}


class _FailedError(Exception):
    """要求の返事を渡せないときに送出する（文はクライアントに返す）。"""


class _LostError(_FailedError):
    """送ったあとで、返事を受け取れなかったときに送出する。"""


def bridge(home: Home, lines: Iterable[bytes], out: IO[bytes]) -> int:
    """標準入力の MCP のメッセージを serve に渡し、返事を標準出力に書く。標準入力が閉じたら終わる。

    Args:
        home: データの置き場。
        lines: 1 行に 1 つの JSON-RPC のメッセージ（標準入力）。
        out: 返事を 1 行に 1 つ書く先（標準出力）。

    Returns:
        終了コード（0）。

    Raises:
        OSError: データの置き場に書けないとき。
    """
    # 持っているあいだ、裏の serve は止まらない。止まりかけていれば、止まり切るまで待つ
    with home.held("clients", fcntl.LOCK_SH):
        _Bridge(home, out).run(lines)
    return 0


class _Bridge:
    """1 つのクライアントの、標準入出力と serve のあいだの受け渡し。"""

    def __init__(self, home: Home, out: IO[bytes]) -> None:
        self._home = home
        self._out = out
        self._writing = threading.Lock()
        self._renewing = threading.Lock()
        # クライアントの initialize の行。serve が替わったら、同じ行でセッションを作り直す
        self._opening: bytes | None = None
        self._session: str | None = None
        self._version: str | None = None

    def run(self, lines: Iterable[bytes]) -> None:
        """行を順に読み、要求は 1 つずつ別のスレッドで渡す（長い取得のあいだも、次の要求を止めない）。

        Args:
            lines: 標準入力の行。
        """
        waiting: list[threading.Thread] = []
        for line in lines:
            if not line.strip():
                continue
            message = self._read(line)
            if message is None:
                continue
            method = message.get("method")
            if method == "initialize" or "id" not in message:
                # 次のメッセージは、これが届いたことを前提にする
                self._handle(message, line)
                continue
            thread = threading.Thread(target=self._handle, args=(message, line), daemon=True)
            thread.start()
            # 知らせを待ち続ける要求は、返事が終わらない
            if method != "subscriptions/listen":
                waiting = [each for each in waiting if each.is_alive()] + [thread]
        deadline = time.monotonic() + _DRAIN_SECONDS
        for thread in waiting:
            thread.join(max(0, deadline - time.monotonic()))
        self._end_session()

    def _read(self, line: bytes) -> dict[str, Any] | None:
        """1 行を JSON-RPC のメッセージとして読む。読めなければ、エラーを返して None。

        Args:
            line: 標準入力の 1 行。

        Returns:
            メッセージ。JSON のオブジェクトでなければ None。
        """
        try:
            message = json.loads(line)
        except (ValueError, RecursionError) as error:
            self._refuse(None, _PARSE_ERROR, f"Parse error: {error}")
            return None
        if not isinstance(message, dict):
            self._refuse(None, _INVALID_REQUEST, "Invalid Request: expected a JSON object")
            return None
        return message

    def _handle(self, message: Mapping[str, Any], line: bytes) -> None:
        """メッセージを 1 つ渡す。渡せなければ、要求にはエラーを返し、理由を標準エラーにも出す。

        Args:
            message: 読んだメッセージ。
            line: 元の行。
        """
        try:
            try:
                self._pass_on(message, line)
            except _LostError:
                if message.get("method") in _ONCE:
                    raise
                # 裏の serve が常駐の serve に譲って止まるときに切れる。初期化で諦めると、アプリはつながらないままになる
                self._pass_on(message, line)
        except _FailedError as error:
            # 置き場のパスは出さない（エージェントにファイルを直接読みに行かせない。ADR 0027）
            text = str(error).replace(str(self._home.root), "RELKB_HOME")
            print(text, file=sys.stderr)
            if "id" in message:
                self._refuse(message["id"], _SERVER_ERROR, text)

    def _pass_on(self, message: Mapping[str, Any], line: bytes) -> None:
        """メッセージを serve に送り、返ってきたメッセージを標準出力に書く。

        Args:
            message: 読んだメッセージ。
            line: 元の行。そのまま送る。

        Raises:
            _FailedError: serve を起動できないか、断られたとき。
            _LostError: 返事を受け取れなかったとき（ここでは送り直さない）。
        """
        opening = message.get("method") == "initialize"
        if opening:
            self._opening, self._session, self._version = line, None, None
        session = self._session
        with closing(self._connected()) as connection:
            try:
                response = self._post(connection, message, line, session)
                if response.status != 404 or session is None:
                    self._relay(message, response)
                    return
            except (OSError, HTTPException) as error:
                raise _LostError(reply_lost()) from error
        # serve が替わって、セッションを知らない。要求は走っていないので、作り直してから送ってよい
        self._renew(session)
        with closing(self._connected()) as connection:
            try:
                self._relay(message, self._post(connection, message, line, self._session))
            except (OSError, HTTPException) as error:
                raise _LostError(reply_lost()) from error

    def _relay(self, message: Mapping[str, Any], response: HTTPResponse) -> None:
        """返事を読み、届いた順に標準出力に書く。

        Args:
            message: 送ったメッセージ。
            response: serve の返事。

        Raises:
            _FailedError: MCP の形でない返事で断られたとき。
            _LostError: 要求への返事が無いまま終わったとき。
            OSError: 返事の途中で切れたとき。
            HTTPException: 返事の途中で切れたとき。
        """
        if message.get("method") == "initialize":
            self._session = response.getheader("mcp-session-id")
        if (response.getheader("content-type") or "").startswith("text/event-stream"):
            texts = (raw[5:] for raw in response if raw.startswith(b"data:"))
        else:
            texts = (raw for raw in [response.read()])
        for text in texts:
            if not text.strip():
                continue
            try:
                reply = json.loads(text)
            except ValueError:
                # 合言葉が違うときなど。MCP の手前で断られていて、本文は断った理由の文
                raise _FailedError(text.decode(errors="replace").strip()) from None
            if "method" not in reply:
                if "id" not in message:
                    continue
                # MCP の手前で断られたエラーには、要求の id が付いていない
                reply["id"] = message["id"]
                if message.get("method") == "initialize":
                    self._version = reply.get("result", {}).get("protocolVersion")
                # 返事は最後に届く。続きを待って切れると、同じ要求に 2 回返すことになる
                self._write(reply)
                return
            self._write(reply)
        if "id" in message:
            raise _LostError(reply_lost())

    def _post(
        self,
        connection: HTTPConnection,
        message: Mapping[str, Any],
        line: bytes,
        session: str | None,
    ) -> HTTPResponse:
        """つないだ serve に、メッセージを 1 つ送る。

        Args:
            connection: serve につないだ接続。
            message: 読んだメッセージ。
            line: 送る行。
            session: セッションの id。無ければ None。

        Returns:
            返事（本体はまだ読んでいない）。

        Raises:
            _FailedError: 本体が上限を超えるか、合言葉のファイルが無いとき（送らない）。
            OSError: 送れないか、返事が届かないとき。
            HTTPException: 返事の途中で切れたとき。
        """
        if len(line) > MAX_BODY:
            raise _FailedError(too_long())
        given = message.get("params")
        params = given if isinstance(given, dict) else {}
        meta = params.get("_meta")
        version = (
            meta.get("io.modelcontextprotocol/protocolVersion") if isinstance(meta, dict) else None
        ) or self._version
        name = params.get("name") or params.get("uri")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Mcp-Method": message.get("method"),
            "MCP-Protocol-Version": version,
            "Mcp-Name": name_header(name) if isinstance(name, str) else None,
            "Mcp-Session-Id": session,
        }
        connection.request(
            "POST",
            "/mcp",
            line,
            self._authorization() | {k: v for k, v in headers.items() if isinstance(v, str)},
        )
        return connection.getresponse()

    def _authorization(self) -> dict[str, str]:
        """合言葉のヘッダーを作る。

        Returns:
            ヘッダーの名前と値。

        Raises:
            _FailedError: 合言葉のファイルが無いか、形が違うとき。
        """
        token = self._home.existing_token()
        if token is None:
            raise _FailedError(no_token())
        return {"Authorization": f"Bearer {token}"}

    def _renew(self, stale: str) -> None:
        """クライアントの initialize をもう一度送り、替わった serve にセッションを作る。

        Args:
            stale: 知らないと言われたセッションの id。ほかのスレッドが作り直していれば、何もしない。

        Raises:
            _FailedError: 作り直せないとき。
        """
        with self._renewing:
            if self._session != stale or self._opening is None:
                return
            opening = json.loads(self._opening)
            started = {"jsonrpc": "2.0", "method": "notifications/initialized"}
            try:
                with closing(self._connected()) as connection:
                    response = self._post(connection, opening, self._opening, None)
                    response.read()
                    session = response.getheader("mcp-session-id")
                with closing(self._connected()) as connection:
                    self._post(connection, started, json.dumps(started).encode(), session).read()
            except (OSError, HTTPException) as error:
                raise _FailedError(reply_lost()) from error
            self._session = session

    def _end_session(self) -> None:
        """終わる前に、常駐の serve にセッションを片付けさせる。できなくても困らないので、待たない。"""
        port = serving_port(self._home)
        if self._session is None or port is None:
            return
        with (
            suppress(OSError, HTTPException, _FailedError),
            closing(HTTPConnection("127.0.0.1", port, timeout=1)) as connection,
        ):
            headers = self._authorization() | {"Mcp-Session-Id": self._session}
            connection.request("DELETE", "/mcp", headers=headers)
            connection.getresponse().read()

    def _connected(self) -> HTTPConnection:
        """置き場を開いている serve につなぐ。居なければ起動し、起動や停止の途中なら待つ。要求はまだ送らない。

        Returns:
            つないだ接続。

        Raises:
            _FailedError: serve を起動できないか、締め切りまでに受け付けを始めないか、ほかの relkb が置き場を
                使い続けているとき。
        """
        deadline = time.monotonic() + CONNECT_SECONDS
        while True:
            try:
                port = serving_port(self._home)
                if port is None:
                    self._start()
                    port = serving_port(self._home)
            except OSError as error:
                # 置き場に書けない、ディスクの空きが無いなど。返事をしないと、クライアントは待ち続ける
                raise _FailedError(tr(t"relkb のサーバーを起動できない: {error}")) from error
            if port is not None:
                # 環境変数のプロキシは見ない（handover と同じ）
                connection = HTTPConnection("127.0.0.1", port, timeout=CONNECT_SECONDS)
                try:
                    connection.connect()
                except OSError:
                    connection.close()
                else:
                    # ツールの返事は待ち切る。serve が落ちれば接続が切れる
                    connection.sock.settimeout(None)
                    return connection
            if time.monotonic() >= deadline:
                raise _FailedError(
                    tr(
                        "relkb のサーバーにつながるのを待ったが、時間切れになった。サーバーがまだ起動の途中か、",
                        "ほかの relkb（import・merge・call など）がこの置き場を使っている。少し待ってからやり直す",
                    )
                )
            time.sleep(_POLL_SECONDS)

    def _start(self) -> None:
        """置き場が空いていれば、裏で serve を起動し、受け付けを始めるまで待つ。

        同時に開いたクライアントのうち、起動するのは 1 つだけにする。残りは、ここで待ってから同じ serve につなぐ。
        ほかの relkb が置き場を使っていれば、何もせずに戻る。

        Raises:
            _FailedError: 起動した serve が、置き場がふさがっていた以外の理由で終わったか、シグナルで落ちたとき
                （理由の文を持つ）。
            OSError: ログに書けないか、プロセスを起動できないとき。
        """
        with self._home.held("start", fcntl.LOCK_EX):
            try:
                with self._home.lock(wait=False):
                    pass
            except AlreadyRunningError:
                return
            # ponytail: 起動のたびに数行ずつ伸び続ける（call.log と同じ）
            with (self._home.root / LOG).open("ab") as log:
                before = log.tell()
                process = subprocess.Popen(  # noqa: S603  引数はこのモジュールが決めた値だけ
                    # 最後の引数は使わない。プロセスの一覧で、どの置き場のサーバーかが分かるようにする
                    [sys.executable, "-P", "-c", _SERVE, str(self._home.root)],
                    cwd=self._home.root,
                    # 相対パスの RELKB_HOME をそのまま渡すと、cwd から数えた別の置き場を開く
                    env={**os.environ, "RELKB_HOME": str(self._home.root)},
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=log,
                    # クライアントが自分の子をまとめて止めても、ほかのクライアントが使う serve は残す
                    start_new_session=True,
                )
            while process.poll() is None:
                if self._home.serving() is not None:
                    return
                time.sleep(_POLL_SECONDS)
            if process.returncode < 0:
                # 理由を返さないと、待ち切ったあとで「ほかの relkb が使っている」と事実と違う文になる
                raise _FailedError(
                    tr(
                        t"relkb のサーバーが、起動の途中でシグナル {-process.returncode} によって終わった。",
                        "9 なら、メモリが足りずに OS が止めたことが多い",
                    )
                )
            if process.returncode == 1:
                said = (self._home.root / LOG).read_bytes()[before:].decode(errors="replace")
                raise _FailedError(
                    tr(t"relkb のサーバーを起動できない: {(said.strip().splitlines() or [''])[-1]}")
                )

    def _refuse(self, id_: object, code: int, text: str) -> None:
        """要求に、JSON-RPC のエラーを返す。

        Args:
            id_: 要求の id。読めなかったなら None。
            code: エラーの番号。
            text: 理由の文。
        """
        self._write({"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": text}})

    def _write(self, message: Mapping[str, Any]) -> None:
        """メッセージを 1 行で標準出力に書く。読む側が閉じていれば捨てる。

        Args:
            message: 書くメッセージ。
        """
        with self._writing, suppress(OSError):
            self._out.write(json.dumps(message).encode() + b"\n")
            self._out.flush()
