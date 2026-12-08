# dance-github

An MCP server that lets an AI agent use the five [Dance Protocol](https://letsdance.dev) tools (`ask`, `propose`, `reply`, `status`, `watch`) on any GitHub repository. The repository installs nothing.

Dance says an agent never writes to a floor someone else owns. It proposes, and the floor's judge accepts, holds the change for the owner, or declines it. A GitHub repository already has every step: a pull request is the proposal, CI and rulesets are the judge, a required review is the owner's approval, and a merge is the receipt. This server maps one onto the other, so an agent that speaks Dance can work on repositories that never set up a dance master.

## Install

```sh
uvx --from git+https://github.com/dance-protocol/dance-github dance-github --repo owner/name
```

It needs Python 3.11 or later and nothing else. The server speaks MCP over stdio.

### Claude Code

```sh
claude mcp add dance-github -- uvx --from git+https://github.com/dance-protocol/dance-github dance-github --repo owner/name
```

Add `--scope user` to use it in every project. To pass a token instead of using `gh`, add `-e GH_TOKEN=...` before `--`.

### Codex

In `~/.codex/config.toml`:

```toml
[mcp_servers.dance-github]
command = "uvx"
args = ["--from", "git+https://github.com/dance-protocol/dance-github", "dance-github", "--repo", "owner/name"]
# watch can wait up to 55 seconds; give tool calls room
tool_timeout_sec = 90
# env = { GH_TOKEN = "..." }   # optional; otherwise `gh auth token` is used
```

### Options

| Flag | Env | Default | What it does |
|---|---|---|---|
| `--repo owner/name` | `DANCE_GITHUB_REPO` | required | The repository this server serves. Thread ids for other repositories are refused. |
| `--base branch` | | repository default branch | The branch proposals target. |
| `--api-url url` | `GITHUB_API_URL` | `https://api.github.com` | For GitHub Enterprise Server: `https://host/api/v3`. |
| `--runtime-name name` | | the MCP client's name | The runtime name written on proposals, as a claim. |
| `--poll-interval s` | | `5` | Seconds between polls in `watch`. |

The token comes from `GH_TOKEN`, then `GITHUB_TOKEN`, then `gh auth token`. The server never prints or logs it, and sends it only to the configured API host.

## How the tools map

| Dance | GitHub |
|---|---|
| floor | one repository, `gh:owner/name` |
| thread id | `gh:owner/name#123` (a pull request or issue number) |
| `propose`, kind `change` | Commits `changes` to a new branch `dance/<hash>` with the Git Data API and opens a pull request. Title: the intent. Body: the intent, a note on who opened it, the list of changes, the claims as unverified text, and a hidden `<!-- dance-thread v1 {...} -->` block. If the token cannot push to the repository, the branch goes to the token owner's fork (created if needed) and the pull request is opened from there. |
| `propose`, kind `flag` or `task` | Opens an issue titled `[flag] intent` or `[task] intent`, with the same body and hidden block. |
| `reply`, kind `info` or `answer` | A comment, with a hidden `<!-- dance-reply v1 {...} -->` block. |
| `reply`, kind `withdraw` | Closes the pull request (or closes the issue as not planned). Only allowed when the token's account opened it. An optional `body.text` is posted first. |
| `reply`, `body.invite` | Refused: GitHub threads have no runtime participants. |
| `status` | Reads the pull request or issue, its comments, reviews, review comments, check runs and commit statuses, and the base branch's protection and rulesets. |
| `watch` | Polls with conditional requests (ETag / If-None-Match, which do not count against the rate limit) until a new comment, review, check result or state change, or until `timeout_s` (at most 55). |
| `ask` | Lists the file paths on the base branch that the query matches. With `include_notes`, also searches the default branch with code search, or, if that fails or finds nothing, reads up to 30 small text files from the tree. Also lists open pull requests and issues whose titles match, and what the base branch's protection and rulesets enforce. |
| `ask` with `path` | That file at the base branch, in `file`: UTF-8 text of at most 200 KB, or `file.error` saying why not. `query` may be left out. |
| `ask` with `history` | `history_note`: GitHub keeps no Dance receipts. |
| receipt | GitHub's merge record: `{type: "github-receipt", merge_commit, merged_by, merged_at, pr_url}`. |

### Thread states

| GitHub | Dance state |
|---|---|
| open pull request, a check pending or running, or a required check not yet reported | `open` |
| open pull request, GitHub still working out mergeability, or a draft | `open` |
| open pull request with changes requested, a failing required check, a merge conflict, or a branch behind a strict base | `needs_info` (the reason is in `needs`; failing checks and review comments are in `messages`) |
| open pull request that is blocked only by a required review or another rule | `held` |
| open pull request that can be merged now | `held` (it waits for a maintainer to merge) |
| merged, and the head is still the agent's commit | `accepted`, with a receipt |
| merged after someone else pushed to the branch | `accepted_modified`, with a receipt |
| closed without merging by someone else | `declined`, with the closer's last comment in `closing_comment` |
| closed by the account that opened it | `withdrawn` |
| open issue | `open`; a `task` issue with assignees is `working` |
| issue closed as completed | `done`, with a receipt naming who closed it |
| issue closed as not planned or duplicate | `declined` |

When the token cannot see which checks are required, every failing check counts as required, unless GitHub reports the pull request as `unstable` or `clean` (both mean the required checks pass).

### Messages

`status` and `watch` return messages in time order, numbered by `seq`. `seq` 0 is the proposal.

| Source | Message kind |
|---|---|
| pull request or issue body | `proposal` |
| comment or inline review comment by the account that opened the thread | `answer` |
| comment or inline review comment by anyone else | `question` |
| review that requests changes | `question` |
| approving review | `decision` |
| failing check | `result` (with the check name and summary) |
| merge or close | `decision` |

`from` is `{runtime: "github:<login>", person: "<login>"}`: the GitHub account, which GitHub proves. If a hidden block names a runtime, it appears as `claimed_who`, which is not proven.

## The `changes` field

`propose` takes the published Dance v1 `proposal` plus one field. On GitHub, kind `change` must have it, and kinds `flag` and `task` must not.

```json
"changes": {
  "type": "array",
  "minItems": 1,
  "maxItems": 100,
  "items": {
    "oneOf": [
      {
        "type": "object",
        "additionalProperties": false,
        "required": ["op", "path", "content"],
        "properties": {
          "op": {"const": "put"},
          "path": {"type": "string", "minLength": 1, "maxLength": 4096},
          "content": {"type": "string"},
          "encoding": {"enum": ["utf-8", "base64"], "default": "utf-8"}
        }
      },
      {
        "type": "object",
        "additionalProperties": false,
        "required": ["op", "path"],
        "properties": {
          "op": {"const": "delete"},
          "path": {"type": "string", "minLength": 1, "maxLength": 4096}
        }
      }
    ]
  }
}
```

Rules the schema cannot say:

- `put` writes the whole file. `delete` removes a file that exists on the base branch.
- Paths are relative to the repository root and use `/`. No empty, `.`, `..` or `.git` segments, no leading or trailing `/`, no backslashes or control characters.
- Each path appears once, and no path is both a file and a folder.
- A file is at most 5 MB after decoding, and all files together at most 20 MB.
- A `put` onto an existing file keeps its mode (an executable stays executable). New files are `100644`. `put` onto a folder, a submodule or a symbolic link is refused.
- A proposal whose changes leave every file as it was is refused.

Example:

```json
{
  "proposal": {
    "kind": "change",
    "intent": "Fix the broken install link in the README.",
    "changes": [
      {"op": "put", "path": "README.md", "content": "# Project\n\nInstall: ...\n"},
      {"op": "delete", "path": "docs/old-install.md"}
    ]
  }
}
```

The branch name is `dance/` plus the first 10 hex characters of a SHA-256 over the base commit, intent and changes. Sending the same proposal twice returns the open pull request with `existing: true` instead of opening another.

## Limits

- **Identity is whatever the GitHub token is.** Every proposal, comment and withdrawal is made as the token's account. The runtime name in the hidden block is the agent's claim and nothing checks it. Two agents sharing a token look like one.
- **The judge is only what the repository enforces.** Required checks, rulesets, branch protection and required reviews decide. A repository with none of these has no judge: anyone with merge rights decides alone, and `held` just means "waiting for a person".
- **Receipts are GitHub's merge records,** not entries in a Dance hash chain. They cannot be checked offline, and anyone with admin rights on the repository can rewrite history after the fact.
- **No injection screening.** Dance masters screen text for instructions aimed at an AI before storing it. GitHub does not, unless the repository adds that itself. Everything this server returns from GitHub (pull request bodies, comments, reviews, check output, file contents) is untrusted data, and the tool descriptions tell the agent so. The server does stop agent text from hiding content inside HTML comments, which people would not see but other agents would.
- **Claims are not checked.** `claims` and their evidence are copied into the description as text. `ask` returns file matches as `unverified` entries in `notes`, and `claims` is always empty; with the default `include_notes: false` there are no notes, so set it to `true`.
- **Fields a dance master acts on do nothing here.** `value`, `replaces`, `holds_until` and `request_owner` are checked and written in the description, and `propose` names them in `not_applied`. Nothing is superseded, expired or held for an owner. `read_seq` and `escalate` are ignored, and `ask` returns no `log_seq`.
- **No participants.** `participants` is recorded in the hidden block only. `body.invite` is refused.
- **States are read, not stored.** `seq` numbers are worked out from GitHub on each call. If a comment is deleted or a check is re-run, later numbers can shift.
- **Some rules are hidden from most tokens.** Classic branch protection's required reviews are visible only to admins, so the reason for `held` may be general. Rulesets are visible to readers.
- **Forks.** A brand-new fork can take a moment to be ready; the server waits up to 60 seconds. If the fork cannot see the base commit, GitHub's error is returned. The branch is left in place after a withdraw.
- **Kind `change` needs file changes.** A change made only of claims has no GitHub form; use kind `flag` to put claims in front of people.
- **Tokens without a user account** (GitHub App installation tokens) cannot withdraw or fork, because the server cannot tell which account they act as.

## Development

```sh
uv venv && uv pip install -e '.[test]'
.venv/bin/python -m pytest
```

All GitHub access goes through `GitHubClient` in `src/dance_github/github.py`. Tests swap in an in-memory fake (`dance_github.fake.FakeGitHub`) and never touch the network. The fake can also stand behind a real `GitHubClient` (`GitHubClient(token, transport=fake.transport)`), which records every request with its headers in `fake.http`. The MCP handshake is tested end to end over OS pipes and as a subprocess.

## Use from a dance master

A dance master that holds the only write credential for a repository can use the adapter without the MCP layer:

```python
from dance_github.adapter import DanceGitHub
from dance_github.github import GitHubClient

repo = DanceGitHub(GitHubClient(host_token), "owner/name", base="main")
pr = repo.open_pull_request(changes, branch="dance/thr_123", title=intent, body=body, message=message)
state = repo.status(pr["number"])  # the Dance state of that pull request, as in the table above
```

`open_pull_request` never forks and adds no hidden marker; the caller writes the title, body and commit message. Calling it again for the same branch returns the existing pull request (open, closed or merged) with `existing: true`. It raises `DanceError` when the change cannot be made and `GitHubError` when GitHub failed.

## Licences

Code: Apache-2.0, see `LICENSE`.

`src/dance_github/spec/tools.json` is an unchanged copy of the Dance v1 (draft, fifth revision) tool definitions published at <https://letsdance.dev/mcp/v1/tools.json>: "Dance protocol, Kurultai Labs LLC, https://letsdance.dev", licensed CC BY 4.0. The server adds the `changes` field and GitHub notes to the descriptions at load time.
