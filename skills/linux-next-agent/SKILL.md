---
name: linux-next-agent
description: Use this skill when maintaining linux-next platform patch stacks with this repository's linux_next_agent.py update command.
---

# Linux Next Agent

Run commands from the plugin repository root.

## Command

Check the environment, fetch linux-next and any configured reference branches,
then create a candidate worktree:

```bash
./scripts/linux_next_agent.py update platform=all
```

`UPDATED` confirms fetch, upstream filtering, tracked mailing-list revision
replacement, new high-confidence platform series application, and reference
stack replay. Each platform keeps its own worktree and summary; `platform=all`
also writes a combined summary. New series work without a reference branch.
`CONFLICT` preserves the stopped `git am` or cherry-pick. Pass `build=true` to
build the candidate and automatically repair source-level failures.

For unresolved integration conflicts, the tool checks `PATH` for Codex and then
Claude. Authentication and quota are managed by the selected CLI.

## Safety

- Do not push remote branches.
- Failed executions must not overwrite successful state.
