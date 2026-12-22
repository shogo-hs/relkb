# Contributing

Issues and pull requests are welcome, in English or Japanese.

- **Bug?** Open an issue with the version (`relkb --version`), your OS, and the smallest steps that reproduce it. Remove private claims from anything you paste.
- **Idea?** Open an issue before writing code. relkb deliberately leaves things out (see "Is it for you?" in the [README](README.en.md#is-it-for-you)), and most decisions have a written reason in [docs/adr/](docs/adr/README.md) (in Japanese).
- **Security problem?** See [SECURITY.md](SECURITY.md).

## Setup

You need [uv](https://docs.astral.sh/uv/) 0.10.7 or later and git. uv installs Python 3.14 for you.

```bash
git clone https://github.com/shogo-hs/relkb.git
cd relkb
uv sync --locked --dev
uv run pre-commit install
```

To try a change without touching your own knowledge base, use another data folder and port:

```bash
RELKB_HOME=$PWD/.scratch RELKB_PORT=8799 uv run relkb serve
```

## Checks

CI runs the same commands.

```bash
uv run ruff format --check . && uv run ruff check .
uv run mypy .
uv run lint-imports      # adapters -> application -> ports -> domain
uv run deptry src
uv run pytest -q
```

## The code is written in Japanese

Comments, docstrings, and ADRs are in Japanese, and so are the messages in the source. Do not let that stop you: write yours in English and we will sort it out in review.

User-facing messages exist in both languages. The Japanese text in the code is the key, and `src/relkb/messages_en.py` holds the English:

```python
tr(t"c{number} は既に閉じている")                    # in the code
"c{0} は既に閉じている": "c{0} is already closed",  # in messages_en.py
```

A test fails if a message has no English text. The skills served to agents live in `skills/en/` and `skills/ja/`; change both.

Rules for coding agents are in [AGENTS.md](AGENTS.md).
