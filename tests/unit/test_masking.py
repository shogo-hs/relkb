"""秘密の値を伏せる形の表。値は、秘密の検査に当たらないように、ここでつないで作る。"""

import time

import pytest

from relkb.domain.services.masking import masker

# 英字と数字の混ざった、でたらめの値
V = "Zq7" + "xK2" * 5
W = "hunter" + "two!"
WORD = "pass" + "word"
ME = "me" + ":"
PEM = "-----BEGIN " + "RSA PRIVATE KEY-----"
PEM_END = "-----END " + "RSA PRIVATE KEY-----"


def mask(text: str) -> str:
    return masker([text])(text)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # ヘッダー
        (f"curl -H 'Authorization: Bearer {V}' https://a.example/x", "'Authorization: Bearer ***'"),
        (f'curl -H "authorization: Basic {W}" u', '"authorization: Basic ***"'),
        (f"-H 'Authorization: {V}' u", "'Authorization: ***' u"),
        (f'{{"Authorization": "Bearer {V}", "a": 1}}', '"Authorization": "Bearer ***", "a": 1'),
        (f'h["Authorization"] = "Bearer {V}"', 'h["Authorization"] = "Bearer ***"'),
        (f"-H 'Authorization: AWS4-HMAC-SHA256 Credential=a/b, Signature={V}'", "SHA256 ***'"),
        (f"-H 'X-Api-Key: {W}' u", "'X-Api-Key: ***' u"),
        (f"-H 'PRIVATE-TOKEN: {W}' u", "'PRIVATE-TOKEN: ***' u"),
        (f"-H 'Cookie: sid={V}; b=2' u", "'Cookie: ***' u"),
        (f"401 for Bearer {V}.", "401 for Bearer ***"),
        # URL
        (f"psql postgresql://app:{W}@db.example/x", "postgresql://app:***@db.example/x"),
        (f"git clone https://x:p@{V}@h.example/a.git", "https://x:***@h.example/a.git"),
        (f"redis://:{W}@h.example:6379/0", "redis://:***@h.example:6379/0"),
        (f"https://a.example/f?se=2026&sig={V}%3D&x=1", "?se=2026&sig=***&x=1"),
        (f"https://a.example/f?key={W}", "?key=***"),
        (f"https://a.example/f?access_token={W}#x", "?access_token=***"),
        (f"https://a.example/f?X-Amz-Signature={V}&a=1", "X-Amz-Signature=***&a=1"),
        # 環境変数の代入と、設定ファイルの行
        (f"export SERVICE_KEY={W} && run", "SERVICE_KEY=*** && run"),
        (f"KEY={W} run", "KEY=*** run"),
        (f"GH_TOKEN='{W} x' run", "GH_TOKEN=*** run"),
        (f'DB_PASSWORD="{W}"; run', "DB_PASSWORD=***; run"),
        (f"PGPASSWORD={W} psql", "PGPASSWORD=*** psql"),
        (f"SSHPASS={W} sshpass -e ssh h", "SSHPASS=*** sshpass"),
        (f"MYSQL_PWD={W} mysql", "MYSQL_PWD=*** mysql"),
        (f"MY_PASSWD={W} run", "MY_PASSWD=*** run"),
        (f"APP_CREDENTIALS={W} run", "APP_CREDENTIALS=*** run"),
        (f"API_KEY_STAGING={W} run", "API_KEY_STAGING=*** run"),
        (f"DB_PASSWORD={'12' * 3} run", "DB_PASSWORD=*** run"),
        # 伏せた印と同じ長さの値も伏せる
        (f"DB_PASSWORD={W[:3]} run", "DB_PASSWORD=*** run"),
        # 数に英字が付いた値は、数ではない
        (f"API_TOKEN=X{'12' * 4} run", "API_TOKEN=*** run"),
        (f"aws_secret_access_key = {W}\nregion = x", "aws_secret_access_key = ***\nregion = x"),
        (f"password: {W}\nuser: a", "password: ***\nuser: a"),
        (f'{{"user": "a", "password": "{W}"}}', '"password": ***}'),
        (f'-d "{{\\"token\\": \\"{W}\\"}}"', '\\"token\\": ***'),
        (f"psql 'host=h password={W} user=a'", "password=*** user=a"),
        (f"-d 'user=a&client_secret={W}&b=1'", "client_secret=***&b=1"),
        (f'connect(api_key="{W}")', "api_key=***)"),
        (f"AccountKey={V}==;x=1", "AccountKey=***;x=1"),
        (f"sed -i 's/PASSWORD=.*/PASSWORD={W}/' .env", "PASSWORD=***"),
        (f"run key={V}", "key=***"),
        (f"run key='{V}' x", "key=*** x"),
        (f'{{"user": "a", "key": "{V}"}}', '"key": ***}'),
        # オプション
        (f"run --password {W} x", "--password *** x"),
        (f"run --password={W} x", "--password=*** x"),
        (f"run --api-key '{W}' x", "--api-key *** x"),
        (f"run --client-secret {W} x", "--client-secret *** x"),
        (f"run -token {W} x", "-token *** x"),
        (f"run --key {V} x", "--key *** x"),
        (f"aws configure set aws_secret_access_key {W}", "aws_secret_access_key ***"),
        (f"set -gx API_KEY {W}; run", "set -gx API_KEY ***; run"),
        (f"setx API_KEY {W}", "setx API_KEY ***"),
        (f"machine a.example login me password {W}\nmachine b", "password ***\nmachine b"),
        (f"gh secret set DEPLOY --repo a/b --body {W}", "--body ***"),
        (f"redis-cli -h h -a {W} ping", "-a *** ping"),
        (f"curl -s -u {ME}{W} https://a.example", "-u me:*** https"),
        (f"curl -s \\\n  --user 'me:{W}' https://a.example", "--user 'me:***' https"),
        (f"curl -u {ME}{W} --proxy-user {ME}{V} https://a", "-u me:*** --proxy-user me:*** https"),
        (f"curl -u {ME}$P --proxy-user {ME}{V} https://a", "-u me:$P --proxy-user me:*** https"),
        # 利用者の名前が空の形（個人用のトークンを渡すとき）
        (f"curl -u :{V} https://a", "-u :*** https"),
        (f'curl -u ":{V}" https://a', '-u ":***" https'),
        (f'curl -u "{ME}open {W} x" https://a', '-u "me:***" https'),
        (f"curl -u {ME}open\\ {W} https://a", "-u me:*** https"),
        (f"sshpass -p {W} ssh h", "sshpass -p *** ssh h"),
        (f"docker login -u me -p {W} r.example", "-p *** r.example"),
        (f"mysql -u root -p{W} shop", "-p*** shop"),
        (f"ALTER USER a WITH PASSWORD '{W}';", "PASSWORD ***;"),
        # 引用符の中の区切りの字では、コマンドは終わらない
        (f'curl -H "a; b" -u {ME}{W} https://a.example', "-u me:*** https"),
        (f'curl "https://a.example/?a=1&&b=2" -u {ME}{W}', "-u me:***"),
        (f"mysql -e 'a; b' -p{W} shop", "-p*** shop"),
        (f"docker login r.example \\\n  -u me -p {W}", "-p ***"),
        (f"curl -sS -d'a && b' -u {ME}{W} https://a", "-u me:*** https"),
        (f"curl $([ -n x ] && echo -k) -u {ME}{W} https://a", "-u me:*** https"),
        (f"curl https://a \\\n -d '{{\n \"a\": 1\n}}' \\\n -u {ME}{W}", "-u me:***"),
        (f"docker login -u $(id -un && true) -p {W} r.example", "-p *** r.example"),
        (f"docker exec my-mysql sh -c 'mariadb -u root -p{W} shop'", "-p*** shop"),
        (f"curl -sSfu {ME}{W} https://a", "-sSfu me:*** https"),
        # 名前に似た、ふつうの語だけの値
        (f"MYSQL_ROOT_PASSWORD=root_{WORD} up", "MYSQL_ROOT_PASSWORD=*** up"),
        (f"psql postgresql://app:app_{WORD}@db.example/x", "app:***@db.example/x"),
        (f"curl -u {ME}my_{WORD} https://a", "-u me:*** https"),
        (f"run --{WORD} my_{WORD} x", f"--{WORD} *** x"),
        (f'{{"{WORD}": "admin_{WORD}"}}', f'{{"{WORD}": ***}}'),
        (f"DB_PASSWORD=app.{W} run", "DB_PASSWORD=*** run"),
        # 前のコマンドの $( … ) の中の gcloud は、このコマンドの名前ではない
        (f"hook --project $(gcloud config get-value project) --secret {W}", "--secret ***"),
        # gcloud の --secret に渡す名前は残しても、そのあとのトークンは伏せる
        ("gcloud run --secret X " + "gh" + "p_" + "a1" * 18, "--secret X ***"),
        # 名前の後ろの番号
        (f"DB_PASSWORD2={W} run", "DB_PASSWORD2=*** run"),
        (f"TOKEN1={W} run", "TOKEN1=*** run"),
        (f"password1: {W}", "password1: ***"),
        (f"pass: {W}", "pass: ***"),
        (f"DB_PASS: {W}", "DB_PASS: ***"),
        # 代わりの値が秘密
        (f"TOKEN=${{TOKEN:-{V}}} run", "TOKEN=*** run"),
        # 点でつないだ、でたらめの値
        (f"token={V}.Cl2FMQ.{V}", "token=***"),
        # 利用者の欄だけのトークンと、webhook
        (f"git clone https://{V}@h.example/a.git", "https://***@h.example/a.git"),
        (f"git clone https://{V}:@h.example/a.git", "https://***:@h.example/a.git"),
        (f"git clone https://{V}:x-oauth-basic@h.example/a.git", "https://***:***@h.example/a"),
        (f"curl -s -u {V}: https://a.example", "-u ***: https"),
        (f"curl https://hooks.slack.com/services/T0/B0/{V}", "slack.com/services/***"),
        (f"curl https://discord.com/api/webhooks/123/{V}", "discord.com/api/webhooks/123/***"),
        (f"curl https://api.example/bot123456789:{V}{V}/send", "/bot***/send"),
        # よく知られた鍵の頭
        ("x " + "gh" + "p_" + "a1" * 18 + " y", "x *** y"),
        ("x " + "github" + "_pat_" + "a1" * 18 + " y", "x *** y"),
        ("x " + "sk" + "-proj-" + "a1" * 18 + " y", "x *** y"),
        ("x " + "AK" + "IA" + "A1" * 8 + " y", "x *** y"),
        ("x " + "xo" + "xb-" + "1a" * 10 + " y", "x *** y"),
        ("x " + "hf" + "_" + "a1" * 17 + " y", "x *** y"),
        ("x " + "AI" + "za" + "a1" * 17 + "b y", "x *** y"),
        ("x " + "glp" + "at-" + "a1" * 10 + " y", "x *** y"),
        ("x " + "ey" + "J" + "a1" * 6 + "." + "b2" * 6 + "." + "c3" * 6 + " y", "x *** y"),
        # 秘密鍵。閉じる行まで、閉じていなければ鍵の字が続くところまで
        (f"cat > k <<'E'\n{PEM}\n{V}\n{V}\n{PEM_END}\nE\nchmod 600 k", f"{PEM}***\nE\nchmod 600 k"),
        (f"{PEM}\n{V}{V}", f"{PEM}***"),
    ],
)
def test_secret_values_are_masked(text: str, expected: str) -> None:
    masked = mask(text)

    assert expected in masked
    assert V not in masked
    assert W not in masked
    # 書き出しのときにもう一度通しても、変わらない
    assert mask(masked) == masked
    # 伏せて長くなると、上限ちょうどの値が、受け取った側で断られる
    assert len(masked) <= len(text)


@pytest.mark.parametrize(
    "text",
    [
        "run --key-file path --token-file /run/t --password-stdin r.example",
        "KEYBOARD=us MONKEY=1 run",
        "git log --author=someone --grep=token",
        "python -m tokenize a.py && tokenizer=fast run --tokenizer bert",
        "run --max-tokens 4096 && MAX_TOKENS=4096 run",
        'body = {"max_tokens": 4096, "key": "PROJ-12"}',
        'body = {"max_tokens": "4096"}',
        # 値ではなく、変数やコマンドで渡しているもの
        'curl -H "Authorization: Bearer $TOKEN" u && curl -u "$U:$P" u',
        'headers = {"Authorization": f"Bearer {token}", "Cookie": ""}',
        'headers = {"Authorization": "Bearer " + token}',
        'API_KEY=$OTHER_KEY TOKEN="${TOKEN}" X_TOKEN=$(gh auth token) run --token "$T"',
        "api_key=os.environ.get(NAME)",
        "psql postgresql://app:$PASS@db.example/x",
        "password: ${{ secrets.DB }}",
        "token = os.environ[\"GITHUB_TOKEN\"] or os.environ['GH_TOKEN']",
        "const token = process.env.GITHUB_TOKEN; password = var.db_password",
        "self.token = config.auth.token; client = Client(api_key=api_key, token=self._token)",
        "TOKEN=${TOKEN:-none} API_TOKEN=${API_TOKEN:-} X_TOKEN=${X_TOKEN:?missing} run",
        "gcloud secrets versions access latest --secret=the-name-of-a-secret-2",
        "gcloud secrets versions access latest --secret the-name-of-a-secret-2",
        "gcloud secrets versions access latest \\\n  --secret=the-name-of-a-secret-2",
        # 次のコマンドの値
        "docker login r.example -u me --password-stdin && docker run -d -p 8080:80 img",
        "ssh h 'docker login r.example' && docker run -e 'A=1' -p 8080:80 img",
        "curl -sf http://localhost:8080/ && docker run -u 1000:1000 img",
        "mysqldump a > a.sql && ssh -p2222 h",
        # テストの結果
        "PASS: tests/integration/test_search_engine.sh",
        "--- PASS: TestSearchClaims2 (0.00s)",
        "pass: tests/unit/test_search.py::test_it",
        # 鍵のファイルを指すもの
        "SSH_KEY=~/.ssh/id_ed25519 GOOGLE_APPLICATION_CREDENTIALS=/etc/app/a.json run",
        "curl --cert a.pem --key client.pem u && aws s3api get-object --key a/2026-12-22.tar.gz",
        "docker build --secret id=npm,src=.npmrc .",
        # コード
        "sorted(rows, key=lambda r: r.n)",
        "def login(user: str, password: str, token: str = None) -> None:",
        "def count(tokens: list[str], credentials: dict[str, str]) -> int:",
        'h = {"Authorization": f"Bearer {self.token}"}',
        "for key in keys: d[key] = 1",
        'if token == "" or password != "": pass',
        # URL と利用者の番号
        "git clone ssh://git@h.example/a && curl http://localhost:8000/a@b",
        "git clone https://contoso-team-2026@dev.azure.example/contoso-team-2026/_git/r",
        "psql postgresql://myapp_production1@localhost/db",
        "npm view https://r.example:443/@scope/pkg && curl 'https://a.example/?keyword=abc&page=2'",
        "docker run -u 1000:1000 img && mysql -u root -P 3306 -p shop",
        # 代入の形を探すだけのコマンド
        'grep -rn "API_KEY=" src && echo "done"',
        f"grep -l '{PEM}' ~/.ssh/config",
        "kubectl get secret app-token",
        "pass: 12, fail: 0",
        "disk-usage-of-the-2026-reports risk-management-plan",
    ],
)
def test_ordinary_commands_stay_readable(text: str) -> None:
    assert mask(text) == text


def test_a_value_found_once_is_masked_everywhere() -> None:
    texts = [f"export SERVICE_KEY={V}", f"auth failed for key {V}", "SITE_KEY=postgres", "postgres"]
    hide = masker(texts)

    # 理由の文には形が無いので、コマンドで見つけた値で探す。ふつうの語は、ほかの文では伏せない
    assert [hide(text) for text in texts] == [
        "export SERVICE_KEY=***",
        "auth failed for key ***",
        "SITE_KEY=***",
        "postgres",
    ]


@pytest.mark.parametrize("form", ['API_KEY="{}" run', "API_KEY='{}' run", 'API_KEY=\\"{}\\" run'])
def test_a_quoted_value_is_masked_elsewhere_without_its_quotes(form: str) -> None:
    # 外すのは囲む引用符だけ。値の端の字まで外すと、ほかの文にその字が残る
    value = f"X{V}X"
    hide = masker([form.format(value)])

    assert hide(f"auth failed for key {value}") == "auth failed for key ***"


@pytest.mark.parametrize(
    "form",
    [
        "API_KEY={}, user=a",
        "{{api_key: {}, user: a}}",
        "[api_key: {}]",
        "api_key: {}.",
        "API_KEY={},user=a",
        "API_KEYS=first,{}",
        "Cookie: sid={}; theme=dark",
        "Cookie: theme=dark; sid={}",
        "Authorization: Bearer {} (expired)",
        "Authorization: AWS4-HMAC-SHA256 SignedHeaders=host, Signature={}",
        "Authorization: SSWS {}",
        "Authorization: Basic {}==",
        "(Authorization: Bearer {})",
        "Cookie: a=1 sid={}.",
        "invalid api_key: {}: not found",
        "api_key: {}。次に進む",
        "printf 'API_KEY={}\\nB=2'",
    ],
)
def test_a_value_followed_by_other_text_is_masked_elsewhere(form: str) -> None:
    # 伏せるところに続きの記号や欄が入っていても、ほかの文に値だけで書かれたものを伏せる
    hide = masker([form.format(V)])

    assert hide(f"auth failed for key {V} now") == "auth failed for key *** now"


@pytest.mark.parametrize(
    "value", ["aB3xY9z.", "{a1b2c3}", "[k9k9k9]", "aB3xY9;,", "Abcdefghijklmno."]
)
def test_a_short_value_with_marks_at_its_ends_is_masked_elsewhere(value: str) -> None:
    # 端の記号を外した形だけで探すと、短くなってふつうの語とみなされ、丸ごと残る
    hide = masker([f"export API_KEY='{value}'"])

    assert hide(f"login failed: {value} rejected") == "login failed: *** rejected"


def test_a_value_before_a_mark_is_masked_elsewhere_even_if_it_looks_like_words() -> None:
    # 続きの欄の無いところでは、値だと分かっているので、でたらめに見えなくても探す
    hide = masker([f"{WORD}: blue-42-sky."])

    assert hide("login failed: blue-42-sky rejected") == "login failed: *** rejected"


@pytest.mark.parametrize(
    ("found", "text"),
    [
        (f"Cookie: remember_user_token={V}", "remember_user_token is set"),
        (f"Authorization: Bearer {W} for project-a-2024", "open project-a-2024"),
        (f"Cookie: sid={V}; theme=solarized", "use solarized"),
        # 変数
        ("Cookie: sid=$SESSIONNAME2; theme=dark", 'test -n "$SESSIONNAME2"'),
        ("Cookie: sid=${SESSIONNAME2}; theme=dark", "echo ${SESSIONNAME2}"),
        ("API_KEY=$OPENAI_API_KEY_1.", 'echo "$OPENAI_API_KEY_1"'),
        ("f({ token: process.env.GITHUB_TOKEN, a: 1 })", "test -n process.env.GITHUB_TOKEN"),
        # ファイルの場所・ホスト・日付・数・ヘッダーの名前
        ("token: config/keys-2026.json, a: 1", "cat config/keys-2026.json"),
        (
            f"Cookie: sid={V}; Path=/api/v1/users; Domain=app2.example.com; Expires=23-Dec-2026",
            "curl https://app2.example.com/api/v1/users # 23-Dec-2026",
        ),
        (
            f"Cookie: sid={V}; at=1766448000; a=internationalization",
            "1766448000 internationalization",
        ),
        (
            f"Authorization: AWS4-HMAC-SHA256 SignedHeaders=x-amz-content-sha256, Signature={V}",
            "curl -H 'x-amz-content-sha256: UNSIGNED-PAYLOAD' https://a.example",
        ),
    ],
)
def test_the_words_around_a_value_stay_readable_elsewhere(found: str, text: str) -> None:
    # 続きの欄には、値でないものも並ぶ。ほかの文でまで伏せると、手順が読めない
    assert masker([found])(text) == text


def test_a_value_that_starts_with_another_value_is_masked_to_its_end() -> None:
    # 短いほうから探すと、長いほうの残りが伏せられずに残る
    hide = masker([f"API_KEY={V}", f"SITE_KEY={V}{W}"])

    assert hide(f"auth failed for {V}{W} and {V}") == "auth failed for *** and ***"


@pytest.mark.parametrize(
    "part",
    [
        "key-",
        "a",
        "-",
        "://a:b",
        "curl ",
        "?k-",
        "token",
        "/-",
        '"',
        "\\",
        PEM,
        "docker login ",
        " 'a' ",
        ' "a',
        "docker login '",
        "gcloud --secret=abcd ",
        "token=a.",
        "://a1",
        "a.token",
        "=",
        "${",
        "a1;",
    ],
)
@pytest.mark.parametrize("head", ["", "curl -u", "Cookie: ", "API_KEY="])
def test_long_commands_do_not_hang(head: str, part: str) -> None:
    # 取り込みは 1 本のスレッドで進む（ADR 0010）。上限の長さのコマンドで固まらない
    text = head + part * (50000 // len(part))
    started = time.perf_counter()

    mask(text)

    assert time.perf_counter() - started < 5
