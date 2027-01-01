"""公開の workflow（publish.yml）が、PyPI に載せる前に止めるべき版を止めるための確かめ（ADR 0047）。

載せた版の番号は出し直せないので、人に承認を頼む前に、ここで落とす。問題があれば理由を 1 行で出し、終了コード 1 で終わる。
リポジトリの直下で動かす。

使い方:
    gh api repos/<持ち主>/<名前>/environments/pypi | python tools/check_release.py approval
    python tools/check_release.py versions v1.2.3
    python tools/check_release.py start uvx --isolated --from dist/<配布物>.whl relkb mcp
"""

import argparse
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import tomllib
from contextlib import suppress
from pathlib import Path

HELLO = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "check-release", "version": "1"},
    },
}


def package_version() -> str:
    """版の正である `pyproject.toml` から、版の番号を読む（ADR 0034）。

    Returns:
        `1.2.3` の形の版。
    """
    return str(
        tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    )


def approval(environment: str) -> str | None:
    """公開のジョブが使う環境に、承認する人が設定されているかを確かめる。

    GitHub は、無い環境の名前をジョブに書くと、承認の要らない環境をその場で作って先へ進む。

    Args:
        environment: GitHub の API が返した環境の JSON。環境が無いときのエラーの JSON と、空の文字列でもよい。

    Returns:
        問題の説明。承認する人が 1 人でもいれば None。
    """
    rules = json.loads(environment or "{}").get("protection_rules", [])
    if any(rule["type"] == "required_reviewers" and rule.get("reviewers") for rule in rules):
        return None
    return "GitHub の環境 pypi に、承認する人が設定されていない（Settings → Environments → pypi → Required reviewers）"


def versions(tag: str) -> str | None:
    """タグ・パッケージ・公式の一覧に出す `server.json` の版と名前が、そろっているかを確かめる。

    Args:
        tag: リリースのタグ。

    Returns:
        問題の説明。そろっていれば None。
    """
    version = package_version()
    if tag != f"v{version}":
        return f"タグ {tag} と、pyproject.toml の版 {version} が違う"
    listing = Path("server.json")
    if not listing.is_file():
        return "server.json が無い"
    server = json.loads(listing.read_text(encoding="utf-8"))
    listed = [server["version"], *(package["version"] for package in server["packages"])]
    if set(listed) != {version}:
        return f"server.json の版 {'・'.join(listed)} と、pyproject.toml の版 {version} が違う"
    if f"<!-- mcp-name: {server['name']} -->" not in Path("README.md").read_text(encoding="utf-8"):
        return f"README.md に、公式の一覧が持ち主を確かめる mcp-name: {server['name']} の行が無い"
    return None


def start(command: list[str], wait: float) -> str | None:
    """空の置き場で MCP サーバーを起動し、最初の返事に正しい版が入っているかを確かめる。

    Args:
        command: 起動するコマンドと引数。
        wait: 返事を待つ秒数。過ぎたら、起動したプロセスを子まで止める。

    Returns:
        問題の説明。正しい版が返れば None。
    """
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as home:
        process = subprocess.Popen(  # noqa: S603  起動するのは、workflow が渡したコマンドだけ
            command,
            env={**os.environ, "RELKB_HOME": home},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            start_new_session=True,
        )

        def stop() -> None:
            """起動したプロセスを、uvx が起動した子まで止める。もう無ければ何もしない。"""
            # macOS は、終わったばかりのプロセスに PermissionError を返す
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGKILL)

        timer = threading.Timer(wait, stop)
        timer.start()
        try:
            # 入力を閉じるとサーバーが終わるので、返事を読むまで開けておく
            reply = _first_reply(process)
        finally:
            timer.cancel()
            stop()
            process.wait()
    version = package_version()
    try:
        started = json.loads(reply)["result"]["serverInfo"]["version"]
    except (ValueError, KeyError, TypeError):
        return f"配布物の MCP サーバーが起動しない（返事: {reply.strip() or '無し'}）"
    return (
        None
        if started == version
        else f"起動した版 {started} と、pyproject.toml の版 {version} が違う"
    )


def _first_reply(process: subprocess.Popen[bytes]) -> str:
    """接続の最初の要求を送り、返事を 1 行読む。

    Args:
        process: 起動した MCP サーバー。

    Returns:
        返事の 1 行。返事をせずに終わったら空の文字列。
    """
    if process.stdin is None or process.stdout is None:
        return ""
    # 起動できずに終わっていたら、返事が無いことで分かる
    with suppress(BrokenPipeError):
        process.stdin.write(json.dumps(HELLO).encode() + b"\n")
        process.stdin.flush()
    return process.stdout.readline().decode(errors="replace")


def main() -> int:
    """引数で選んだ確かめを 1 つ流し、結果を出す。

    Returns:
        終了コード。問題が無ければ 0、あれば 1。
    """
    parser = argparse.ArgumentParser(description="公開してよい版かを、載せる前に確かめる")
    checks = parser.add_subparsers(dest="check", required=True)
    checks.add_parser("approval", help="環境の JSON を標準入力で受け取り、承認する人がいるかを見る")
    checks.add_parser("versions", help="版の番号がそろっているかを見る").add_argument("tag")
    starts = checks.add_parser("start", help="配布物の MCP サーバーが起動するかを見る")
    starts.add_argument("--wait", type=float, default=300, help="返事を待つ秒数")
    starts.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if args.check == "approval":
        problem = approval(sys.stdin.read())
    elif args.check == "versions":
        problem = versions(args.tag)
    else:
        problem = start(args.command, args.wait)
    print(f"::error::{problem}" if problem else f"{args.check}: 問題なし")
    return 1 if problem else 0


if __name__ == "__main__":
    sys.exit(main())
