# linkding-mcp

MCP server for Linkding bookmarks (FastMCP, Python). See README.md.

- **Merging to `main` deploys.** CI builds `ghcr.io/crosbyh/linkding-mcp:latest` and
  Watchtower on the dockerhost pulls it. `main` is protected: work on a branch, open
  a PR, and run `/mp-code-review` against its ticket before merging.
- **Bookmark review rules** live in `src/linkding_mcp/tagging_rules.md`, which the
  server serves to agents. Change the rules there, never in agent prompts.
- The scheduled review job's prompt is `docs/review-agent.md`.
- Tests: `uv run pytest -q`.

## Agent skills

### Issue tracker

Issues live in GitHub Issues on crosbyh/linkding-mcp, via the `gh` CLI. See `docs/agents/issue-tracker.md`.

### Triage labels

Default vocabulary: needs-triage, needs-info, ready-for-agent, ready-for-human, wontfix. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: `GLOSSARY.md` + `docs/adr/` at the repo root. See `docs/agents/domain.md`.
