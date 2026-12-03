# Hegl

Build, measure and improve [Hegl](https://hegl.ai) agents from Claude. The plugin connects the Hegl MCP server (`https://app.hegl.ai/mcp`) and adds the skills Hegl's hosted coding agent works from.

## What you get

- The `hegl` MCP server: every operation the hosted coding agent can perform, as tools, acting as you.
- Fifteen skills that cover building an agent, testing it against an eval set, reading its runs, errors and feedback, and improving it.

## Requirements

A Hegl account. Sign-in happens in your browser on first use, and the tools reach only the organizations your account belongs to.

## Install

In Claude Code:

```
/plugin install hegl --marketplace Katch-AI/hegl-plugin
```

## Use

Ask in words, for example "build a Hegl agent that files incoming invoices" or "why are runs failing on my agent?". In Claude Code, `/hegl:build`, `/hegl:feedback` and `/hegl:fix-errors` start the three main workflows.

Documentation: https://hegl.ai/docs/. Source and other harnesses: https://github.com/Katch-AI/hegl-plugin.

## License

MIT
