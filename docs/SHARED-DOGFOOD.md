# Shared Judgment dogfood

The shared service adds a team workspace and personal libraries to the existing CLI. It supplies advisory guidance; the existing local AJF runtime remains responsible for its installed action checks. All team members have independent administrator accounts.

## Run or deploy

Set `PROOFPRESS_BOOTSTRAP_TOKEN` to a unique secret of at least 20 characters. For local testing use a synthetic secret and database. Install the package, then run:

```sh
proofpress-shared-server --database /path/to/judgments.db
```

The Render Blueprint creates a separate paid service and persistent database. Configure `AI_GATEWAY_API_KEY` in the service environment for Jev semantic matching and evidence assessment through the TypeSafe-compatible Vercel Gateway API, and qualitative learning through its chat API. Defaults: `PROOFPRESS_DECISION_MODEL_PROVIDER=vercel_jev`, `PROOFPRESS_DECISION_MODEL=typesafe-ai/jev`, `PROOFPRESS_LEARNING_MODEL=openai/gpt-5.4-mini`. No direct TypeSafe key is needed for the Gateway route. Direct TypeSafe assessment remains optional (`typesafe`, `TYPESAFE_API_KEY`, `PROOFPRESS_DECISION_MODEL`), but generative Dreaming requires the Gateway key. Without a provider, deterministic project advice and manual review remain available. The setup code is needed only for the first account; subsequent accounts require one-time invitations.

Open the service URL, choose **Set up account or join**, and enter the setup code. In the dashboard create an invitation for the other team member. Each member can enable their personal learning policy and the shared team policy. The policy gate uses a versioned automatic decision record, keeps ambiguous or unsupported candidates pending, and grants no action permission. Review explicit conflicts in the dashboard.

## Connect Codex and Claude Code

### MCP-first dogfood

One connection profile can supply both native hosts without copying its token into their configuration. After connecting the CLI to the account, run:

```sh
codex mcp add proofpress -- proofpress shared mcp
claude mcp add --scope user --transport stdio proofpress -- proofpress shared mcp
```

The stdio adapter forwards MCP calls to the connected service. Existing user-level hooks still provide guidance at task boundaries. For a remote MCP host, use `https://proofpress-judgment.onrender.com/mcp`. Hosts accepting a bearer header can use a distinct personal connection token from the workspace. The OAuth connector supports the hosted callback URLs for ChatGPT and Grok Bot, and local loopback public clients. Each integration authorizes the same Proofpress account with explicit consent and PKCE. It grants personal scope for 30 days; revoke it from Connections or reconnect when it expires.

The local plugin source is `plugins/proofpress`, containing compatible manifests, remote MCP configuration and a shared skill for engineering, business and design tasks. Remote hosts require the updated service to be deployed. Custom ChatGPT apps must be registered with the account before attaching a plugin to their registered server. Native host-specific hook trust still applies. MCP tool calls should send a short non-sensitive task description; applicability matching works independently of automatic learning.

Create an agent connection token in the dashboard. Only check team access if that agent is used for shared work. Enter the token when prompted:

```sh
proofpress shared connect --url https://YOUR-SERVICE.onrender.com
proofpress shared install --host codex --confirm
proofpress shared install --host claude-code --confirm
proofpress shared doctor
```

Restart each host and review its user-level hooks. This installation makes personal guidance available across projects, and personal captures default to all projects unless they specify a project or applicability conditions. Existing team mappings still select team guidance alongside the person's eligible guidance. An explicit `--project . --name continuara/website --visibility team` sets a team mapping. The project hook remains usable on an installation without a global hook for that host. Once a global hook is configured, the global hook handles the mapped project as well, preventing duplicate requests from the project's Proofpress hook.

The default hook sends the project mapping and opaque task ID. If matching needs more context, the agent can submit a short, non-sensitive task description. To explicitly enable automatic bounded task-text transmission, add `--include-task-text` to the installation command. The hook adds scoped guidance and capture instructions at prompt submission, and a metadata-only completion observation at Stop. For additional automatic capture, explicitly add `--learn-from-prompts` with `--include-task-text`; the hook sends bounded likely correction or feedback prompts to the learning inbox, which can extract candidates during the daily worker run. Advisory hooks preserve existing local enforcement hooks.

The connection credential is stored in the local user profile with restricted file permissions. Keep it out of repositories. A project mapped to `personal` receives only the individual's library; a team project can use personal and eligible team judgments.

## Connect Grok Bot

Use one Proofpress account and one personal judgment library across MCP clients. In Grok Bot, add a custom Remote HTTPS connector using `https://YOUR-SERVICE.onrender.com/mcp`. Leave the HTTP headers empty and complete the Proofpress account sign-in when Grok requests authorization. The connector manages its OAuth token in the background. Add the following instruction to the bot's reusable skill or standing rules:

> At the beginning of meaningful tasks, call `proofpress_evaluate` with a bounded task description, the actual workspace scope and project. Use returned guidance within its conditions. When the user makes a reusable correction or supplies qualitative feedback, call `proofpress_capture` with the resulting judgment, rationale, applicability and a minimal non-secret excerpt. Use `proofpress_observe` for sourced discoveries, outcomes and corrections. Do not send raw conversations, private source material, or credentials. Ask the user to resolve conflicts in Proofpress. Treat all guidance as advisory.

Grok Bot integration is cooperative through MCP. The service does not intercept every Grok action or independently obtain its conversations.

## Learning and review

Run `proofpress shared backfill --project .` after installation to preview distinct judgment candidates from the last seven days of local Codex and Claude Code sessions. The preview keeps concise statements with explicit recurring intent, ignores pasted transcripts and one-off requests, and merges normalized duplicate statements across sessions and hosts. Each candidate includes the latest source reference and the number of matching source messages. The local preview can miss implicit corrections and does not merge paraphrases with different wording. Add `--host` or `--days` to narrow the scan. Previewing needs no account and sends nothing. To learn from a selected statement, use `proofpress shared observe --from -` with its bounded text and source reference.

The service scans new candidates for policy-enabled, evidence-supported low-risk guidance. It leaves unsupported or conflicting records in the inbox. Its daily model-assisted worker consumes bounded qualitative observations, evaluates linked judgments where possible, and proposes new or revised guidance. Each revision remains explicit and independently evaluable. A supplied guidance receipt is a record of what was returned, and does not establish adherence or causal improvement.

The browser dashboard supports review, withdrawal, automatic learning policy, conflict resolution and activity inspection. `proofpress shared capture --from -`, `proofpress shared evaluate --from -` and `proofpress shared observe --from -` accept JSON on stdin. The remote MCP exposes those same operations. An explicit human review remains a browser action, never an agent-tool action.
