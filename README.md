# linux-next-agent

`linux-next-agent` automates audited platform patch-stack maintenance against
`linux-next`. It updates the linux-next baseline, applies configured reference
and mailing-list patches, then creates a Git worktree and summary for review.

## Requirements

Required for the current script release:

- Linux with Python 3.10 or newer
- `git` and `b4` available in `PATH`
- network access to the Git and mailing-list URLs in the selected profile
- several GB of writable space for `cache/`, `state/`, and `workspace/`
- Git credentials when a configured reference repository is private

`make` and the compiler configured in the platform profile are required only
when `build=true` is used.

The tool automatically checks `PATH` for `codex`, then `claude`. The first
available CLI is used for unresolved Git integration conflicts and failed
build repair. Login and AI quota are managed by that CLI; the agent does not
store API keys. If neither is installed, failures are preserved for inspection.

## Usage

Run one command from the repository root:

```bash
./scripts/linux_next_agent.py update platform=all

./scripts/linux_next_agent.py update platform=hamoa
./scripts/linux_next_agent.py update platform=kaanapali
./scripts/linux_next_agent.py update platform=komali
./scripts/linux_next_agent.py update platform=maili
./scripts/linux_next_agent.py update platform=nord
./scripts/linux_next_agent.py update platform=purwa
./scripts/linux_next_agent.py update platform=talos
```

`platform=all` updates every configured platform and writes one combined summary.

Build a candidate and automatically repair source-level build failures:

```bash
./scripts/linux_next_agent.py update platform=all build=true
```

`update` checks the environment, fetches the configured sources, rebuilds the
candidate stack, and prints the `run_id`, summary path, dashboard path, and
verdict. Any failed check or update stage is reported directly.

Inspect the result with normal Git commands:

```bash
cd workspace/<run_id>/kernel
git log --oneline
```

`cache/` stores fetched Git objects, downloaded mail threads, prepared patches,
and reusable conflict resolutions. `state/` stores each platform's mail scan
watermark, pending series, and last successful candidate stack so the next
update can rebuild it after `workspace/` is deleted.

Tracked series with no update for 30 days are marked stale in the summary but
are not removed automatically.

To drop an accepted revision, put any patch Message-ID from that series in
`~/drop.list`, one per line. The complete old revision is removed on the next
successful update; the file can then be deleted. A later revision with new
Message-IDs can still be accepted.

## Configuration

Configuration is in `profiles/<platform>.json`.

- `nord`: linux-next + `early/hwe/nord-next` + mailing list
- `hamoa`, `kaanapali`, `komali`, `maili`, `purwa`, `talos`: linux-next + mailing list

`reference.branches` can combine a platform branch with topic branches, for
example:

```json
"branches": ["early/hwe/nord", "tech/net/eth"]
```

Mail search keywords default to `platform` plus `aliases`. A match in the
series subject, cover letter, changed paths, or added content selects the whole
series. Add platform names, SoC names, or compatible strings to `aliases` to
extend the search, for example:

```json
"aliases": ["maili", "qcom,maili", "sm8845"]
```

## Output

```text
workspace/<run_id>/kernel/                candidate Git tree
workspace/<run_id>/report/dashboard.html  release and patch dashboard
workspace/<run_id>/report/summary.md      result summary
workspace/<run_id>/artifacts/             detailed decisions
workspace/<run_id>/logs/                  Git and b4 logs
workspace/<run_id>/build/                 out-of-tree kernel build
cache/                                    reusable Git, mail, and conflict data
state/                                    mail progress and candidate stack state
```

The `platform=all` dashboard links directly to each platform dashboard.

The tool does not push remote branches. Kernel builds are opt-in with
`build=true`.
