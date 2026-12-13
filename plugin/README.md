# Hegl

Build, measure and improve [Hegl](https://hegl.ai) agents from Claude. The plugin connects the Hegl MCP server (`https://app.hegl.ai/mcp`) and adds the skills Hegl's hosted coding agent works from.

## What you get

- The `hegl` MCP server: every operation the hosted coding agent can perform, as tools, acting as you.
- Sixteen skills that cover building an agent, testing it against an eval set, reading its runs, errors and feedback, and improving it.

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

## Where your data goes

Everything the plugin sends goes to Hegl. The tools call the Hegl MCP server. Some skills also have your coding agent talk to Hegl directly, with addresses and short-lived keys the tools hand out:

- file uploads and downloads for an agent's workspace, sandbox build files and knowledge-base documents;
- model calls for evals, through Hegl's LLM proxy, billed to your organization.

Nothing is sent to any other service. Privacy policy: https://hegl.ai/privacy/.

## License

MIT
