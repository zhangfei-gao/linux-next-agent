---
description: "Run an audited linux-next platform stack update"
allowed-tools:
  - Bash
  - Read
  - Write
---

# /linux-next-agent:update

Create an audited update run for a platform.

Usage:

```text
/linux-next-agent:update platform=nord
```

Run:

```bash
"${CLAUDE_PLUGIN_ROOT}/scripts/linux_next_agent.py" update $ARGUMENTS
```

Report the `run_id`, `summary` path, and `verdict`. If the command exits
non-zero, read the generated summary when present and explain the failure.

`UPDATED` means the Git remotes were fetched, already-upstream patches were
skipped by stable patch-id, and the remaining reference commits were replayed
into the candidate worktree. `platform=all` updates every configured platform
and writes a combined summary. `CONFLICT` preserves the stopped operation for
inspection. `build=true` builds the candidate and uses the detected Codex or
Claude CLI to repair source-level failures; a fix is committed only after the
rebuild passes. Authentication and quota are managed by the selected CLI.
