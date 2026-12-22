"""コマンドや失敗の理由に書かれた秘密の値を、形で見分けて伏せる（ADR 0021）。

取り込みのとき（保存先に入る前）と、手順を書き出すとき（伏せずに取り込んだ前の記録があるので）に、同じ関数を通す。
形で見分けるので、漏れはありうる。人に渡すファイルは、渡す前に人が目で確かめる（ADR 0017）。
"""

import re
from collections.abc import Callable, Iterable

MASK = "***"

# 秘密の値を持つ名前。certain は値を必ず伏せ、likely は数とファイルの場所なら残し、weak（小文字の key）は
# でたらめに見える値だけを伏せる。後ろに続く語が、値ではないもの（ファイル・id・長さなど）の名前は除く。
# 大文字の `PASS: ` はテストの結果なので、名前とみなさない
_NAME = r"""
(?: (?P<certain> passw(?:or)?ds? | passphrase | secrets? | (?<=[_-])pwd )
  | (?P<likely> (?<!by)(?<!com)(?! (?-i:(?<![\w-])PASS:[ ]) )pass(?![_-]) | credentials? | tokens? | (?-i:KEYS?)
      | (?:access|account|api|auth|client|encryption|private|secret|service|signing)[_-]?keys? )
  | (?P<weak> keys? ) ) \d{0,3}
(?: [_-] (?! (?:count|dir|file|ids?|len|length|limit|name|path|size|stdin|ttl|type|url)(?![a-z0-9]) )
  [a-z0-9]+ ){0,4}
"""
# 値ではなく、コマンドの結果・テンプレート・関数の呼び出し・`environ["名前"]` で渡しているもの
_COMPUTED = r"""(?! ["']?(?: \$\( | ` | \$?\{\{ ) | \w[\w.]*(?: \( | \[["'] ) )"""
# 引用符で囲んだ値か、空白・引用符・シェルの区切りまでの値。閉じる引用符（`grep "KEY=" a`）からは始めない
_VALUE = (
    _COMPUTED
    + r"""(?P<value> "(?=[^\s"])(?:[^"\\\n]|\\.)*" | '(?=[^\s'])[^'\n]*'
  | ["']?(?![,\]}:=])(?: \\. | [^\s"'`;&|<>()\\] )+ )"""
)
# 1 つのコマンドの中の字。`\` で折り返した行・引用符の中（複数行の JSON など）・`$( … )` の中は続きで、
# `;`・`|`・`&&` で終わる。引用符は、空白か `=` か 1 字のオプション（`-d'…'`）の後ろでだけ開く
_IN_COMMAND = r"""(?> \\\n | \$\([^()\n]*\)
  | (?: (?<=[\s=]) | (?<=\s-[a-z]) )(?: "(?:[^"\\]|\\(?s:.))*" | '[^']*' ) | (?!&&)[^;|\n] )"""
_SAME_COMMAND = _IN_COMMAND + "{0,500}?"
# 利用者の欄に、それだけで書かれたトークン。区切りの無い 16 字の英数字を含むもの（組織や利用者の名前と見分ける）
_LONE = r"""(?P<value> (?=[\w.~%+=-]*\d)(?=[\w.~%+=-]*[a-z])(?=[\w.~%+=-]*[a-z0-9]{16})
  [\w.~%+=-]{16,} )"""
_FLAGS = re.VERBOSE | re.IGNORECASE | re.ASCII
_FORMS = tuple(
    re.compile(form, _FLAGS)
    for form in (
        # PEM の秘密鍵。閉じる行まで。閉じていなければ、鍵の字が続くところまで
        r"""-----BEGIN[ ][A-Z0-9 ]*PRIVATE[ ]KEY(?:[ ]BLOCK)?-----
        (?P<value> (?:(?!-----BEGIN)(?s:.))*?-----END[ ][A-Z0-9 ]*PRIVATE[ ]KEY(?:[ ]BLOCK)?-----
          | [\w+/=\s\\:,-]{16,} )""",
        # ヘッダー。値に空白を含むので、引用符か行の終わりまで
        r"""(?:authorization|cookie)\\?["']?\]?[ \t]*[:=](?!=)[ \t]*(?:f?\\?["'])?
        (?: (?:apikey|aws4-hmac-sha256|basic|bearer|digest|negotiate|token)[ \t]+ )?+"""
        + _COMPUTED
        + r"""(?P<value> [^\s"'`][^"'`\r\n]* )""",
        r"\bbearer[ \t]+(?P<value> (?=[\w.~+/=-]*\d)[\w.~+/=-]{8,} )",
        # URL の `://利用者:値@`（ポートのあとの `/@…` は値ではない）と、問い合わせの署名と鍵
        r"""://[^\s/:@"']{0,200}:(?!\d+/)(?P<value> [^\s"'/]{1,400} | [^\s"'@]{1,400} )@""",
        # 利用者の欄だけのトークン（`https://トークン@`・`https://トークン:@`）と、URL の道に鍵が入る webhook
        rf"://{_LONE}(?: :(?:\*{{3}})? )?@",
        r"\bhooks\.slack\.com/(?:services|triggers|workflows)/(?P<value> [\w/-]{16,} )",
        r"\bdiscord(?:app)?\.com/api/(?:v\d+/)?webhooks/\d+/(?P<value> [\w-]{16,} )",
        r"/bot(?P<value> \d{6,}:[\w-]{20,} )",
        r"""[?&](?:[\w.-]{0,60}[_.-])?(?:auth|key|sig|signature)="""
        + _COMPUTED
        + r"""(?P<value> [^\s&\#"'`<>]+ )""",
        # 代入（`名前=値`・`名前: 値`・`"名前": "値"`）と、オプション（`--名前 値`・`set 名前 値`）
        _NAME + r"""\\?["']?\]?[ \t]*(?: => | := | [:=](?![:=]) )[ \t]*""" + _VALUE,
        r"(?<![\w-])(?: --? | set(?:env|x)?[ \t]+(?:-\w+[ \t]+)? )[\w.:/@-]{0,80}?"
        + _NAME
        + r"[ \t]+(?!-|id=)"
        + _VALUE,
        # SQL と .netrc
        r"\b(?:password|identified[ ]by)[ \t]+(?P<value> '[^'\n]+' )",
        r"\blogin[ \t]+\S{1,200}\s+password[ \t]+" + _VALUE,
        # 値を取ると決まっているコマンドのオプション
        rf"""(?: \bsshpass[ \t]+(?-i:-p) | \b(?:docker|podman)[ \t]+login\b{_SAME_COMMAND}\s(?-i:-p)
          | \b(?:mysql|mariadb)\w*{_SAME_COMMAND}\s(?-i:-p)(?=\S) | \bredis-cli\b{_SAME_COMMAND}\s-a
          | \bgh[ ]secret[ ]set\b{_SAME_COMMAND}\s(?:-b|--body) )[ \t=]*"""
        + _VALUE,
        # よく知られた鍵の頭と、JWT
        r"""(?<![a-z0-9])(?P<value> gh[opsur]_[a-z0-9]{16,} | github_pat_\w{16,} | glpat-[\w-]{16,}
          | sk-(?=[\w-]*\d)[\w-]{16,} | [rs]k_(?:live|test)_\w{10,} | (?-i:A(?:KI|SI)A[0-9A-Z]{16})
          | (?-i:AIza)[\w-]{30,} | xox[a-z]-[\w-]{10,} | xapp-[\w-]{10,} | hf_[a-z0-9]{16,}
          | npm_[a-z0-9]{30,} | pypi-[\w-]{40,} | ya29\.[\w-]{10,}
          | (?-i:eyJ)[\w-]{8,}\.[\w-]{8,}\.[\w-]* )""",
    )
)
# curl は、1 つのコマンドに「利用者:値」を 2 つ書ける（-u と --proxy-user）ので、コマンドを切り出してから中を全部見る
_CURL = re.compile(rf"\bcurl\b {_IN_COMMAND}*", _FLAGS)
_CURL_LOGIN = re.compile(
    r"""\s(?:-[a-z]{0,8}u|--user|--proxy-user)[ \t=]*+(?P<quote>["'])?[^\s:"']*:
    (?P<value> (?(quote) (?: (?!(?P=quote))[^\n] )+ | (?: \\. | [^\s"'\\] )+ ) )""",
    _FLAGS,
)
_CURL_TOKEN = re.compile(
    rf"""\s(?:-[a-z]{{0,8}}u|--user|--proxy-user)[ \t=]*+["']?{_LONE}:(?=["'\s]|$)""", _FLAGS
)
# 秘密の値ではないもの。伏せると手順が読めなくなる: 変数（`${X:-none}` のように代わりの値がふつうの語のものも）・
# 書式の置き場所・型や真偽の名前・伏せたあとの値
_LITERAL = re.compile(
    r"""["]?(?: \$\w+ | \$env:\w+ | %s | %\w+% | \{[\w.]*\} | \*+
      | \$\{\w+(?: \} | :?[-=+](?: [a-z_-]{0,16} | \$\w+ | \$\{\w+\} )\} | :?\?\S* )
      | bool | bytes | false | int | none | null | number | str | string | true | undefined
      | (?:dict|list|mapping|sequence|set|tuple)\[\S*
    )["]?[,;}\]]*""",
    _FLAGS,
)
# コードの中で渡している変数（`f(token=args.token)`・`api_key = os.environ.key`）。`DB_PASSWORD=app.x` や
# `--password my_secret` は値そのものなので、小文字の名前への `=` の後ろで、引用符の無いときだけ変数とみなす
_VARIABLE = re.compile(
    r"""(?: (?: app|args|cfg|config|ctx|data|env|github|import\.meta|inputs|local|module|options|opts|os|params
          | process|props|req|request|secrets|self|settings|this|vars? )(?: \.[a-z_]\w{0,40} ){1,5}
      | (?: [a-z_]\w{0,40}\. ){0,5}_?(?: [a-z]+_ ){0,3}(?: key|passw(?:or)?d|secret|token )s?
    )[,;}\]]*""",
    _FLAGS,
)
_IN_CODE = re.compile(
    r"(?:\A|[\n;(,{])[ \t]*(?:(?:const|let|var)[ \t]+)?[\w.]*[a-z][\w.]*[ \t]*=[ \t]*\Z", re.ASCII
)
_NUMBER_OR_PATH = re.compile(
    r"""\d+(?:\.\d+)?[,;}\]]* | (?: ~ | \.{1,2} | \$\w+ | \$\{\w+\} )?/(?:[\w.@-]+/)*[\w.@-]*
      | [\w./~$@{}-]+\.(?:crt|env|json|key|pem|pub|txt|ya?ml)
      | (?:[\w.@-]+/)+[\w.@-]+\.[a-z]{1,5}(?: ::[\w:.-]+ )?""",
    _FLAGS,
)
_RANDOM = re.compile(r"(?=\S*\d)(?=\S*[a-z])[a-z0-9+=]{16,}", _FLAGS)
# ほかの文でも探して伏せる値。`postgres` のようなふつうの語まで探すと、手順が読めなくなる
_DISTINCT = re.compile(r"(?=\S*\d)(?=\S*[a-z])\S{8,} | \S{16,}", _FLAGS)
# 伏せるところに一緒に入った、値の端の記号（`{key: 値}`・`値, 次の欄`・文の終わりの `値.`）
_AROUND = "\"'\\,;:.!?{}[]()<>"
# 伏せるところの中の 1 語（変数は `$` ごと拾う）と、その中の英数字の並び
_WORD = re.compile(r"(?:\$\{?)?[\w.~+/%=-]+", re.ASCII)
_RUN = re.compile(r"[a-z0-9]{8,}", _FLAGS)


def masker(texts: Iterable[str]) -> Callable[[str], str]:
    """秘密の値を伏せる関数を、一緒に置く文から作る。

    失敗の理由の文（`auth failed for key …`）のように、形では見分けられない場所にある値も伏せられるように、
    どれかの文で見つけた値を、ほかの文でも伏せる。

    Args:
        texts: 一緒に置く文の全部（取り込む範囲か、書き出す手順の、コマンド・対象・失敗の理由など）。

    Returns:
        文を受け取り、秘密の値を `***` に替えて返す関数。文は長くならない。2 回通しても同じになる
        （残したファイルの場所の一部が、ほかの文で見つけた値と重なるときだけ、2 回目に場所ごと伏せることがある）。
    """
    found: set[str] = set()
    for text in texts:
        _cover(text, found)
    # 長いほうから替える。短いほうが先だと、それで始まる長い値の残りが伏せられずに残る
    known = sorted(filter(_DISTINCT.fullmatch, found), key=lambda value: (-len(value), value))

    def mask(text: str) -> str:
        text = _cover(text, set())
        for value in known:
            text = text.replace(value, MASK)
        return text

    return mask


def _cover(text: str, found: set[str]) -> str:
    """形で見分けた秘密の値を伏せる。

    Args:
        text: 文。
        found: 伏せた値を足す先（値だけの形にする）。

    Returns:
        値を `***` に替えた文。名前・ヘッダーの種類・URL のほかの部分は残す。
    """

    def cover(match: re.Match[str]) -> str:
        if _harmless(match):
            return match[0]
        found.update(_alone(match["value"]))
        start, end = (at - match.start() for at in match.span("value"))
        return match[0][:start] + MASK + match[0][end:]

    for form in _FORMS:
        text = form.sub(cover, text)
    return _CURL.sub(
        lambda command: _CURL_TOKEN.sub(cover, _CURL_LOGIN.sub(cover, command[0])), text
    )


def _alone(value: str) -> set[str]:
    """伏せるところから、ほかの文に値だけで書かれたときの形を取り出す。

    伏せるところには、値のあとの記号や、続きの欄（`sid=値; b=2`・`値 (expired)`）も入る。そのままの形だけで探すと、
    失敗の理由などに値だけが書かれたときに伏せられない。続きの欄には、変数・ファイルの場所・ヘッダーの名前なども
    並ぶので、中の語は、英字と数字の混ざった 8 字以上の並びを持つものだけにする（ほかの語まで伏せると、手順が読めない）。

    Args:
        value: 伏せるところ。

    Returns:
        囲む引用符を外した全体、端の記号も外した全体、中の語のうちでたらめに見えるもの（`名前=値` は値だけ）。
    """
    whole = value.strip("\"'\\")
    bare = whole.strip(_AROUND)
    words = {whole}
    # 端の記号を外すと変数やファイルの場所になるもの（`{a: process.env.X, b: 1}` の続き）は、値ではない
    if not any(form.fullmatch(bare) for form in (_LITERAL, _VARIABLE, _NUMBER_OR_PATH)):
        words.add(bare)
    for word in _WORD.findall(value):
        last = word.rstrip("=").rpartition("=")[2].strip(".")
        if not last.startswith("$") and any(
            not run.isalpha() and not run.isdigit() for run in _RUN.findall(last)
        ):
            words.add(last)
    return words


def _harmless(match: re.Match[str]) -> bool:
    """形は合うが、秘密の値ではないものかを返す。

    Args:
        match: 形に合ったところ。

    Returns:
        変数や型の名前、伏せた印より短い値、名前から見て数・ファイルの場所・ふつうの語でよいものなら真。
    """
    value = match["value"]
    if len(value) < len(MASK) or _LITERAL.fullmatch(value):
        return True
    bare = value.strip("\"'")
    names = match.groupdict()
    start = match.start("value")
    before = match.string[max(0, start - 500) : start]
    if _VARIABLE.fullmatch(value) and _IN_CODE.search(before):
        return True
    # gcloud の --secret に渡すのは、値ではなく、Secret Manager に置いた秘密の名前
    command = re.split(r"[;|()`]|&&|(?<!\\)\n", before)[-1]
    if "gcloud " in command and command.rstrip(" \t=").endswith(" --secret"):
        return True
    if names.get("weak"):
        return _RANDOM.fullmatch(bare) is None
    return bool(names.get("likely")) and _NUMBER_OR_PATH.fullmatch(bare) is not None
