# Security policy

## Reporting a vulnerability

Please do not open a public issue. Use GitHub's private reporting instead: **Security → Report a vulnerability** on this repository. English and Japanese are both fine.

Include the relkb version (`relkb --version`), how you run it (`serve`, `call`, behind a proxy), and the smallest steps that show the problem. relkb is maintained by one person in their spare time.

## Supported versions

Only the latest release gets fixes. relkb is pre-1.0.

## What relkb protects, and what it does not

| Protected | How |
|---|---|
| Other machines reaching the server | It listens on `127.0.0.1` only. Every request needs the access token, and unexpected `Host` and `Origin` headers are refused |
| An agent deleting knowledge | Tools can only close claims or *propose* deletion. Deleting needs a person's passkey on the approval page |
| Text from the web acting as instructions | Knowledge base contents in replies are wrapped in a tag with a random id and labelled as data, not instructions |
| `fetch_doc` reaching your private network | Only public addresses on ports 80 and 443 are fetched, and every redirect is checked again |

Not protected: another process running as the same OS user can read or change the files in the data folder directly. If you do not trust the agent with that, run relkb as a different OS user. Data is stored unencrypted.

Details are in [docs/operations.md](docs/operations.md).
