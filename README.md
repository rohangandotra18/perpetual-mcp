# Perpetual MCP

An MCP server that watches the steps your agent repeats and turns them into one tool.

It sits between your agent (Claude Code, Claude Desktop, Cursor) and the MCP servers you already use. It passes every call through and keeps a log on your computer. When the same steps have run three times, you can ask your agent to combine them.

In a [test on Microsoft's live documentation server](#does-it-save-tokens), real Claude Code sessions used 33% fewer tokens in total with a combined tool.

It grew out of [Perpetual](https://github.com/rohangandotra18/perpetual), a hackathon agent built by [Rohan Gandotra](https://github.com/rohangandotra18) and [sharique2004](https://github.com/sharique2004). That version ran on nine demo tools and needed MongoDB Atlas and a Gemini key. This one is new code that works with real MCP servers and needs neither.

## Example

Three times, your agent finds a customer's ticket, reads its history and posts it to a channel. `perpetual_suggest` then shows:

```
Suggestion 1, repeated 3 times:
  1. office__find_ticket
       customer: input 'customer'
  2. office__ticket_history
       ticket_id: from step 1, ticket.id
       limit: always 3
  3. office__post_note
       channel: always "support"
       text: from step 2, summary
```

Once you agree, the agent creates `post_ticket_history`. It takes one input, `customer`, and runs all three steps in one call. Only the last step's result comes back unless you ask for others.

## Install

You need [uv](https://docs.astral.sh/uv/). Then run:

```bash
uvx --from git+https://github.com/rohangandotra18/perpetual-mcp perpetual-mcp setup
```

It finds the MCP servers you added to Claude Code (user scope), Claude Desktop and Cursor, and tests each one. It shows you the plan and asks before changing anything. Servers that don't work through Perpetual stay where they are. Restart your apps afterwards.

To put everything back:

```bash
uvx --from git+https://github.com/rohangandotra18/perpetual-mcp perpetual-mcp undo
```

Good to know:

- Moved servers become available in every app that setup changed.
- Moved tools get new names, so you will be asked to allow them again.
- Servers in a project's `.mcp.json`, and connectors you added on claude.ai, are not moved.

### Servers with a browser sign-in

Setup offers to sign you in. To sign in again later, use the same command with `login` and the server's name in place of `setup`. The sign-in is saved in `~/.perpetual/oauth.sqlite3`, unencrypted but readable only by your user account.

### By hand

List servers in `~/.perpetual/config.json`, in the same format as `.mcp.json`. `${NAME}` and `${NAME:-default}` are filled from your environment.

```json
{
  "mcpServers": {
    "github": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-github"],
      "env": {"GITHUB_PERSONAL_ACCESS_TOKEN": "${GITHUB_TOKEN}"}
    },
    "docs": {"url": "https://example.com/mcp"}
  }
}
```

Then add Perpetual to your agent and remove those servers from its own list:

```bash
claude mcp add --scope user perpetual -- uvx --from git+https://github.com/rohangandotra18/perpetual-mcp perpetual-mcp
```

## Use

Work as usual. To see what you keep repeating, run `/mcp__perpetual__review` in Claude Code, or ask your agent "Have I repeated any steps you could combine?"

## Tools

| Tool | What it does |
|---|---|
| `perpetual_suggest` | Lists repeated steps that could become a tool. Changes nothing. |
| `perpetual_create_tool` | Creates a tool from a suggestion. It appears in every open session. |
| `perpetual_delete_tool` | Deletes a tool it created. |
| `perpetual_status` | Shows connected servers and how often each created tool was used. |
| `perpetual_forget` | Deletes the call log. |

## Does it save tokens?

It can, when an early step returns a lot of text that is only needed to find the next step. The combined tool keeps that text out of the conversation.

The chore measured here is searching Microsoft Learn and opening the top result.

**Real sessions.** Three new questions, each asked once in Claude Code (Sonnet 5) with Perpetual and once without. Claude chose the combined tool by itself:

| Three sessions, added up | Without | With Perpetual |
|---|---|---|
| All tokens, including cached | 579,770 | 390,127 (33% fewer) |
| Cost reported by Claude Code | $0.43 | $0.27 (39% less) |

This is a small sample. On one question, Claude alone skipped the top result for a more useful page, while the combined tool opened the top one. That is the trade: a combined tool does not stop to think between steps.

**Tool traffic only.** Ten questions run by a script, with no language model:

| | Step by step | Combined tool |
|---|---|---|
| Tool calls | 20 | 10 |
| Tokens reaching the agent (estimated) | 103,354 | 44,728 |
| Same page returned | | 10 of 10 |

Savings per question ranged from 36% to 86%. Run it yourself with `uv run python benchmarks/docs_lookup.py`; the pages are live, so numbers will move.

What this does not show: tokens are estimated as characters divided by 4, only tool calls and results are counted, and the script always opens the top result. It also assumes the top result is the one you want. Perpetual's own tools add about 640 tokens of descriptions, so it costs more than it saves if you never repeat a chore. `perpetual_status` shows your own running total.

## How it finds a tool

It looks for sequences of 2 to 8 calls that succeeded at least three times. It then compares each argument across those runs:

- **It came from an earlier result:** read it from that result.
- **It was the same every time:** keep it fixed.
- **It was different every time:** make it an input.
- **The agent wrote it or picked it after reading earlier results:** end the sequence before that step, because it needs judgment.

There is no language model inside Perpetual. Your agent only names the tool.

## Safety and privacy

- **You approve once for all steps.** A created tool can include steps that send or delete things, and your agent will ask about the tool as a whole. The tool's description lists its steps, and it is marked read-only only if every step is.
- **A failed step stops the rest.** Steps that already ran are not undone.
- **The log holds real data.** Arguments and results are kept in `~/.perpetual/perpetual.db`, readable only by your user account, for 30 days. Fields with names like `password`, `token` or `api_key` are hidden. A secret inside ordinary text is not detected.

## Limits

- Your agent is told about repeated steps when a session starts, but it may not mention them. Use the review command to check.
- Results over 20,000 characters are logged with their long text shortened.
- Tools run in a straight line, with no branches or loops.
- A value that happened to be the same three times is treated as fixed. Dates are the usual case, so check them. Your agent can turn any fixed value into an input.
- It passes tools through, but not prompts, resources or questions from the servers behind it.
- A server that only accepts pre-registered apps cannot be signed in to.

## Test

```bash
uv sync && uv run pytest
```

## License

[MIT](LICENSE)
