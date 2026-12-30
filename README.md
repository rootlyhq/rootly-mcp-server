<!-- mcp-name: com.rootly/mcp-server -->
# Rootly MCP Server

[![PyPI version](https://badge.fury.io/py/rootly-mcp-server.svg)](https://pypi.org/project/rootly-mcp-server/)
[![PyPI - Downloads](https://img.shields.io/pypi/dm/rootly-mcp-server)](https://pypi.org/project/rootly-mcp-server/)
[![Python Version](https://img.shields.io/pypi/pyversions/rootly-mcp-server.svg)](https://pypi.org/project/rootly-mcp-server/)

An MCP server for the [Rootly API](https://docs.rootly.com/api-reference/overview) for Cursor, Windsurf, Claude, and other MCP clients.

![Demo GIF](https://raw.githubusercontent.com/rootlyhq/rootly-mcp-server/refs/heads/main/rootly-mcp-server-demo.gif)

## Quick Start

Use the hosted MCP server. No local installation required.

### Hosted Transport Options

- **Streamable HTTP (recommended):** `https://mcp.rootly.com/mcp`
- **Code Mode:** `https://mcp.rootly.com/mcp-codemode`

> [!WARNING]
> **SSE was removed on 2026-11-20.** `https://mcp.rootly.com/sse` and `/messages/` now answer `410 Gone`, and the self-hosted `--transport sse` option is gone. Switch your client to Streamable HTTP (`https://mcp.rootly.com/mcp`) or Code Mode (`https://mcp.rootly.com/mcp-codemode`); for most clients that means changing the URL and, if your client config has one, setting the transport to `http`/`streamable-http`.

### Toolsets

Every client loads the whole tool list into the model's context, and every public Rootly API operation is a tool: listing them all costs about 190k tokens. So there are three ways in, and none of them lists the whole catalog:

- **`search_tools`**: describe the task ("post an update to a status page"); returns matching tools with their parameters
- **`call_tool`**: runs a tool found that way, by its exact name
- **Code Mode** (`/mcp-codemode`): the model writes a short script that finds and chains tools in one step; best for multi-step work

A connection to `/mcp` lists only `search_tools` and `call_tool` (2 tools, under 1k tokens) and reaches every tool through them.

Tools are grouped into **toolsets**. Add `?toolsets=` to list a toolset's tools directly, or `?toolsets=all` for the previous behaviour (every tool listed).

| Toolset | What it covers |
|---|---|
| `core` | Everyday incident response: find and update incidents, alerts, who is on call (~30 tools) |
| `incidents` | Action items, events, roles, retrospectives, form field selections, meeting recordings |
| `alerts` | Alerts, alert sources, routes and routing rules, urgencies, heartbeats, live call routers |
| `oncall` | Schedules, rotations, shifts, overrides, escalation policies and paths |
| `workflows` | Workflows, workflow runs and playbooks; view a workflow's steps |
| `workflow_tasks` | Add or edit the steps a workflow runs: post to Slack, page on-call, open a ticket, call a URL |
| `catalog` | Services, functionalities, teams, environments, catalogs |
| `status_pages` | Status pages, components, announcements, subscribers, templates, pulses, and incident updates posted to them |
| `communications` | Stakeholder communications: groups, stages, templates and types |
| `config` | Severities, causes, incident types, forms, retrospective processes, dashboards |
| `users` | Users, notification rules, contact methods |
| `ai` | AI SRE investigations and AI skills |
| `investigations` | AI SRE investigations without AI skills |
| `automations` | AI automations: prompts Rootly AI runs on its own, on a schedule or trigger |
| `observability` | Rootly Observability logs and patterns |
| `admin` | API keys, secrets, roles and permission sets, webhooks, IP allowlist, domains, SAML, agents, pay reports; every call asks first |
| `audit` | Audit log |

- **Pick toolsets:** `https://mcp.rootly.com/mcp?toolsets=core,workflows`, or send `X-MCP-Toolsets: core,workflows`
- **Actions that run later are separate:** `workflow_tasks` and `automations` set up things Rootly does on its own afterwards (workflow steps, AI automations). Leaving them out keeps those tools off the list, but an assistant can still find and run them with `search_tools` / `call_tool`. To stop an assistant from setting them up, use `ROOTLY_MCP_ENABLED_TOOLS` (only the tools you name exist) or connect with an API key whose role cannot change workflows
- **Everything listed:** `?toolsets=all` (about 650 tools)
- **Read-only:** add `readonly=true` (or `X-MCP-Readonly: true`), e.g. `?toolsets=all&readonly=true`. Any value other than `false`/`0`/`no`/`off` turns it on. Write tools are hidden and refused, and the server also refuses any non-GET request to the Rootly API on that connection. It is a per-connection guard; for a hard guarantee, connect with a Rootly API key whose role cannot write
- **Deprecated: `?tool_profile=` and `X-Rootly-Tool-Profile`.** They still work (`full`/`all` mean `?toolsets=all`; `slim` keeps its fixed ~85-tool list) and will be removed; switch to `?toolsets=`. Each use is logged so remaining clients can be found
- **Server-wide default:** `ROOTLY_MCP_TOOLSETS=core,alerts` sets what a client gets with no selection (default: `search_tools` and `call_tool` only); `ROOTLY_MCP_HOSTED_TOOL_PROFILE=slim` makes slim the default instead
- **Exact custom override:** `ROOTLY_MCP_ENABLED_TOOLS=...` replaces toolsets entirely

Toolsets decide what is listed, not what may run: a tool outside the selection is found with `search_tools` and run with `call_tool` (or by its name), and the server instructions say so. `readonly=true` does decide what may run: on a read-only connection `search_tools` returns read-only tools and a write is refused. Code Mode (`/mcp-codemode`) always has the full catalog; `readonly=true` applies there too, to every tool a script calls. `readonly` also applies under the slim profile and `ROOTLY_MCP_ENABLED_TOOLS`.

### General Remote Setup

**With OAuth2 (recommended):**

```json
{
  "mcpServers": {
    "rootly": {
      "url": "https://mcp.rootly.com/mcp"
    }
  }
}
```

Your MCP client handles OAuth2 login automatically — a browser window opens for you to authenticate with Rootly. No API token needed.

**With API Token:**

```json
{
  "mcpServers": {
    "rootly": {
      "url": "https://mcp.rootly.com/mcp",
      "headers": {
        "Authorization": "Bearer YOUR_ROOTLY_API_TOKEN"
      }
    }
  }
}
```

Code Mode:

```json
{
  "mcpServers": {
    "rootly": {
      "url": "https://mcp.rootly.com/mcp-codemode"
    }
  }
}
```

If your config still points at `https://mcp.rootly.com/sse`, replace it with `https://mcp.rootly.com/mcp` (SSE was removed, see above).

### Agent Setup

<details>
<summary><strong>Claude Code</strong></summary>

<br>

**With OAuth2 (recommended):**

```bash
claude mcp add --transport http rootly https://mcp.rootly.com/mcp

# Code Mode:
claude mcp add --transport http rootly-codemode https://mcp.rootly.com/mcp-codemode
```

**With API Token:**

```bash
claude mcp add --transport http rootly https://mcp.rootly.com/mcp \
  --header "Authorization: Bearer YOUR_ROOTLY_API_TOKEN"
```

**Manual Configuration** — Create `.mcp.json` in your project root:

```json
{
  "mcpServers": {
    "rootly": {
      "type": "http",
      "url": "https://mcp.rootly.com/mcp"
    }
  }
}
```

</details>

<details>
<summary><strong>Gemini CLI</strong></summary>

<br>

Install the extension:

```bash
gemini extensions install https://github.com/rootlyhq/rootly-mcp-server
```

Or configure manually in `~/.gemini/settings.json`:

```json
{
  "mcpServers": {
    "rootly": {
      "command": "uvx",
      "args": ["--from", "rootly-mcp-server", "rootly-mcp-server"],
      "env": {
        "ROOTLY_API_TOKEN": "<YOUR_ROOTLY_API_TOKEN>"
      }
    }
  }
}
```

</details>

<details>
<summary><strong>Cursor</strong></summary>

<br>

Add to `.cursor/mcp.json` or `~/.cursor/mcp.json`:

**With OAuth2 (recommended):**

```json
{
  "mcpServers": {
    "rootly": {
      "url": "https://mcp.rootly.com/mcp"
    }
  }
}
```

**With API Token:**

```json
{
  "mcpServers": {
    "rootly": {
      "url": "https://mcp.rootly.com/mcp",
      "headers": {
        "Authorization": "Bearer <YOUR_ROOTLY_API_TOKEN>"
      }
    }
  }
}
```

</details>

<details>
<summary><strong>Windsurf</strong></summary>

<br>

Add to `~/.codeium/windsurf/mcp_config.json`:

**With OAuth2 (recommended):**

```json
{
  "mcpServers": {
    "rootly": {
      "serverUrl": "https://mcp.rootly.com/mcp"
    }
  }
}
```

**With API Token:**

```json
{
  "mcpServers": {
    "rootly": {
      "serverUrl": "https://mcp.rootly.com/mcp",
      "headers": {
        "Authorization": "Bearer <YOUR_ROOTLY_API_TOKEN>"
      }
    }
  }
}
```

</details>

<details>
<summary><strong>Codex</strong></summary>

<br>

Add to `~/.codex/config.toml`:

**With OAuth2 (recommended):**

```toml
[mcp_servers.rootly]
url = "https://mcp.rootly.com/mcp"
```

**With API Token:**

```toml
[mcp_servers.rootly]
url = "https://mcp.rootly.com/mcp"
bearer_token_env_var = "ROOTLY_API_TOKEN"
```

</details>

<details>
<summary><strong>Claude Desktop</strong></summary>

<br>

**With OAuth2 (recommended):**

Add to `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "rootly": {
      "url": "https://mcp.rootly.com/mcp"
    }
  }
}
```

Claude Desktop handles OAuth2 login automatically.

**With API Token (via mcp-remote):**

```json
{
  "mcpServers": {
    "rootly": {
      "command": "npx",
      "args": [
        "-y",
        "mcp-remote",
        "https://mcp.rootly.com/mcp",
        "--transport",
        "http",
        "--header",
        "Authorization: Bearer <YOUR_ROOTLY_API_TOKEN>"
      ]
    }
  }
}
```

</details>

<details>
<summary><strong>OpenCode V2</strong></summary>

<br>

Add the hosted Rootly server to `opencode.json` in your project root. If your
project already has an OpenCode config, add `rootly` to its `mcp.servers` object.

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "servers": {
      "rootly": {
        "type": "remote",
        "url": "https://mcp.rootly.com/mcp?toolsets=all&readonly=true",
        "oauth": {
          "scope": "openid profile email ir.incidents:read ir.services:read ir.groups:read ir.retrospectives:read ir.status_pages:read oc.alerts:read oc.alert_groups:read oc.schedules:read oc.escalation_policies:read"
        }
      }
    }
  }
}
```

From the same project, install the [Rootly agent skills](https://github.com/rootlyhq/agent-skills):

```bash
npx skills add rootlyhq/agent-skills --agent opencode --copy --yes
```

The command installs the seven workflows and their reference files under
`.agents/skills/`. Start `opencode` in the project, open `/mcps`, and select
`rootly` to sign in with your Rootly account. Use `/skills` to find a workflow.
For example, select `incident-response` and ask OpenCode to summarize a recent
incident and cite the Rootly records it used.

The OAuth scope limits access to the listed Rootly resources. Add the relevant
read scope if a workflow needs another type of record.

See the [OpenCode MCP guide](https://opencode.ai/docs/mcp-servers/) for sign-in
and troubleshooting.

</details>

<details>
<summary><strong>Databricks</strong></summary>

<br>

Register the hosted server in Unity Gateway so Supervisor Agent, AI Playground, and other Databricks agents can use it:

1. In your workspace, open **Unity Gateway > MCPs**, click **+ MCP**, and choose **Connect an existing MCP server**.
2. Pick a catalog and schema, name the MCP, and create a new connection with URL `https://mcp.rootly.com/mcp`.
3. Choose an authentication method:
   - **Dynamic Client Registration (recommended):** each user signs in to Rootly with their own account.
   - **Bearer token:** paste a Rootly API token.
4. Click **Create & load tools**, click **Login** if prompted, and select the tools to expose.

Or create the connection with the Databricks SDK:

```python
from databricks.sdk import WorkspaceClient
from databricks.sdk.service import catalog as c

WorkspaceClient().connections.create(
    name="rootly_connection",
    parent="schemas/main.default",
    connection_type=c.ConnectionType.HTTP,
    options={
        "host": "https://mcp.rootly.com",
        "port": "443",
        "base_path": "/mcp",
        "bearer_token": "<YOUR_ROOTLY_API_TOKEN>",
    },
)
```

The full profile exposes about 250 tools. Use Unity Gateway tool selection to expose only what your agents need. See [docs/databricks-marketplace.md](docs/databricks-marketplace.md) for the Marketplace listing details.

</details>

## Rootly CLI

Standalone CLI for incidents, alerts, services, and on-call operations.

Install via Homebrew:

```bash
brew install rootlyhq/tap/rootly-cli
```

Or via Go:

```bash
go install github.com/rootlyhq/rootly-cli/cmd/rootly@latest
```

For more details, see the [Rootly CLI repository](https://github.com/rootlyhq/rootly-cli).

## Alternative Installation (Local)

Run the MCP server locally if you do not want to use the hosted service.

### Prerequisites

- Python 3.12 or higher
- `uv` package manager
  ```bash
  curl -LsSf https://astral.sh/uv/install.sh | sh
  ```
- [Rootly API token](https://docs.rootly.com/api-reference/overview#how-to-generate-an-api-key%3F)

### API Token Types

Choose the token type based on the access you need:

- **Global API Key**: Full access across the Rootly instance. Best for organization-wide visibility.
- **Team API Key**: Access limited to entities owned by that team.
- **Personal API Key**: Access matches the user who created it.

A **Global API Key** is recommended for organization-wide queries and for actions that modify data, especially when workflows may span multiple teams, schedules, or incidents.

### With uv

```json
{
  "mcpServers": {
    "rootly": {
      "command": "uv",
      "args": [
        "tool",
        "run",
        "--from",
        "rootly-mcp-server",
        "rootly-mcp-server"
      ],
      "env": {
        "ROOTLY_API_TOKEN": "<YOUR_ROOTLY_API_TOKEN>",
        "ROOTLY_MCP_ENABLE_WRITE_TOOLS": "true"
      }
    }
  }
}
```

## Self-Hosted Transport Options

Choose one transport per server process:

- **Streamable HTTP** endpoint path: `/mcp`
- **Code Mode** endpoint path: `/mcp-codemode` with `--transport both` in hosted mode. One `execute` call may make at most 50 tool calls; set `ROOTLY_CODE_MODE_MAX_TOOL_CALLS` to a positive integer to change that.

- Hosted default: `search_tools` / `call_tool` only; `?toolsets=core` lists the everyday tools, `?toolsets=all` every tool (see [Toolsets](#toolsets))
- Hosted slim profile (deprecated): about 85 high-usage tools via `?tool_profile=slim`
- Self-hosted default: the same (`ROOTLY_MCP_TOOLSETS=all` lists every tool)

To restrict either deployment to read-only tools, start the server with `--no-enable-write-tools` or set `ROOTLY_MCP_ENABLE_WRITE_TOOLS=false`.

For hosted clients, choose toolsets with `?toolsets=` on the MCP URL or the `X-MCP-Toolsets` header (see [Toolsets](#toolsets)).

To override the hosted or self-hosted default profile entirely, set `ROOTLY_MCP_ENABLED_TOOLS` (or pass `--enabled-tools`) with a comma-separated allowlist of exact tool names. When that variable is set, it fully replaces the default selection.

To expose only a specific subset of MCP tools on a self-hosted deployment, set `ROOTLY_MCP_ENABLED_TOOLS` (or pass `--enabled-tools`) with a comma-separated allowlist of exact tool names, for example `list_incidents,get_incident,get_server_version`.

### MCP events (experimental)

The server can announce when an AI SRE investigation finishes, so a client does not have to poll `get_investigation`. This uses the MCP Events extension (SEP-3415), which is a beta and may change.

```bash
pip install 'rootly-mcp-server[events]'
ROOTLY_MCP_ENABLE_EVENTS=1 rootly-mcp-server
```

It adds one event type, `investigation.finished`, which fires when an investigation completes, fails or is cancelled. Subscribe with no arguments for every investigation you can see, or narrow it with `investigation_id`, `alert_id` or `incident_id`. The event carries the status, outcome and a link only; call `get_investigation` for the summary and root cause. The server reads the investigations API with the caller's own token, so a client only sees what its token can see.

Local servers offer poll and push delivery. Hosted servers offer poll only. Events are off by default and are not offered in Code Mode. The published Docker image does not include the `events` extra, so build your own image with `uv sync --extra events` if you want them there.

An investigation that finishes before you subscribe is not replayed, so after subscribing to a specific run, call `get_investigation` once to catch one that already finished. Delivery latency is the server's poll interval (about 30 seconds). Each poll reads up to 250 recent investigations, newest created first, and looks back two hours, so an investigation that runs longer than two hours can be missed. If a poll hits the 250 limit while still inside that window, the batch is marked truncated. Claude Code needs v2.1.345 or later, `CLAUDE_CODE_EXPERIMENTAL_MCP_EVENTS=1`, and a permission mode other than bypass or plan.

### PostHog MCP analytics

Hosted deployments send MCP telemetry to PostHog only. Setting
`POSTHOG_PROJECT_TOKEN` (and optionally `POSTHOG_HOST`, default
`https://us.i.posthog.com`) sends `$mcp_*` events with no injected `context`,
`conversation_id` or `llm_model` parameters, credential scrubbing before send,
and hosted users identified by Rootly user ID only. Without the token (the
default for local and self-hosted installs) nothing is sent. Protocol
handshake and listing events (`$mcp_initialize`, `$mcp_tools_list`,
`$mcp_resources_list`, `$mcp_prompts_list`) are sent once per caller and
organization per UTC day in each server process. The server uses the event's
timestamp to determine its day, so activity shortly before midnight counts on
the day it occurred. Tool calls are never sampled.

Failed calls carry the real exception type, the upstream HTTP status and an
`mcp_error_expected` flag. Expected failures (guided errors and Rootly API
401/403/404/409/429 answers) open no Error Tracking issue. On the stateless
hosted transport, PostHog sessions are tied together through the
`Mcp-Session-Id` header minted at `initialize`. Clients holding a cached tool
list that still send `context` or `session_id` are tolerated; the stray
argument is dropped before validation.

With the token set, the server also exposes the PostHog SDK's `send_feedback`
tool, listed under every toolset selection (including `?readonly=true`) and in
Code Mode; an explicit `ROOTLY_MCP_ENABLED_TOOLS` / `--enabled-tools` list
includes it only if it names `send_feedback`. An agent calls it when a capability is missing or a tool failed or
misled it. Each report is a `$mcp_feedback` event, shown on the **Missing
capabilities** tab of PostHog MCP analytics. Report fields are
credential-scrubbed, and each caller can send 5 reports per hour per server
process. Report text is written by the caller's agent: treat it as untrusted
data wherever it is read.

### OpenAI Apps domain verification

Hosted deployments expose an unauthenticated domain-verification endpoint used by the OpenAI plugin directory:

- **Endpoint:** `GET /.well-known/openai-apps-challenge`
- **Environment variable:** `ROOTLY_OPENAI_APPS_CHALLENGE_TOKEN`

Set `ROOTLY_OPENAI_APPS_CHALLENGE_TOKEN` to the token generated in the OpenAI submission portal. The endpoint returns that exact token as `text/plain` (with `Cache-Control: no-store`), and returns `404` when the variable is unset or empty. The token is read from the environment at request time — never hardcode or commit it. The route is served on both the dual-transport (`--transport both`) and profiled streamable-HTTP hosted deployments and is not subject to Bearer authentication.

To discover the exact tool names available under your current self-hosted configuration, run:

```bash
ROOTLY_API_TOKEN=<YOUR_ROOTLY_API_TOKEN> \
uv run python -m rootly_mcp_server --list-tools
```

This prints the effective MCP tool names after applying your current settings, including `ROOTLY_MCP_ENABLE_WRITE_TOOLS` and `ROOTLY_MCP_ENABLED_TOOLS`.

Smoke-test a self-hosted allowlist:

```bash
ROOTLY_API_TOKEN=<YOUR_ROOTLY_API_TOKEN> \
ROOTLY_MCP_ENABLED_TOOLS=list_incidents,get_incident,get_server_version \
uv run python -m rootly_mcp_server --transport streamable-http --log-level ERROR
```

Then connect an MCP client to `http://127.0.0.1:8000/mcp` and verify `tools/list` returns only:

```text
get_server_version
get_incident
list_incidents
```

To include specific write tools for self-hosted testing, add both the write flag and the allowlist:

```bash
ROOTLY_API_TOKEN=<YOUR_ROOTLY_API_TOKEN> \
ROOTLY_MCP_ENABLE_WRITE_TOOLS=true \
ROOTLY_MCP_ENABLED_TOOLS=create_incident,create_workflow_task,list_teams \
uv run python -m rootly_mcp_server --transport streamable-http --log-level ERROR
```

Example Docker run (Streamable HTTP):

```bash
docker run -p 8000:8000 \
  -e ROOTLY_TRANSPORT=streamable-http \
  -e ROOTLY_API_TOKEN=<YOUR_ROOTLY_API_TOKEN> \
  -e ROOTLY_MCP_ENABLE_WRITE_TOOLS=true \
  rootly-mcp-server
```

Example Docker run (Streamable HTTP + Code Mode):

```bash
docker run -p 8000:8000 \
  -e ROOTLY_TRANSPORT=both \
  -e ROOTLY_API_TOKEN=<YOUR_ROOTLY_API_TOKEN> \
  rootly-mcp-server
```

## Workflow-Focused Tool Subsets

The full surface exposes about 650 tools. [Toolsets](#toolsets) cover most needs; for an exact list, use `ROOTLY_MCP_ENABLED_TOOLS`:

### 🚨 Incident Response (25 tools)
*Essential tools for emergency responders and incident commanders*

```bash
ROOTLY_MCP_ENABLED_TOOLS="list_incidents,get_incident,create_incident,update_incident,search_incidents,find_related_incidents,suggest_solutions,create_incident_action_item,list_incident_action_items,update_incident_form_field_selection,list_teams,get_current_user,list_services,list_severities,get_alert,list_alerts,get_alert_by_short_id,list_escalation_policies,get_escalation_policy,list_on_call_roles,list_schedules,get_schedule_shifts,get_oncall_handoff_summary,get_shift_incidents"
```

### 📅 On-Call Management (33 tools)
*For schedule coordinators and on-call managers*

```bash
ROOTLY_MCP_ENABLED_TOOLS="list_schedules,get_schedule,update_schedule,get_schedule_shifts,list_shifts,create_schedule_rotation,update_schedule_rotation,list_schedule_rotations,get_schedule_rotation,list_schedule_rotation_users,update_schedule_rotation_user,create_on_call_shadow,update_on_call_shadow,list_on_call_shadows,create_override_shift,update_override_shift,list_override_shifts,list_on_call_roles,update_on_call_role,get_oncall_schedule_summary,get_oncall_shift_metrics,check_responder_availability,create_override_recommendation,list_teams,get_team,list_users,get_user,get_current_user,list_escalation_policies,update_escalation_policy,list_escalation_paths,update_escalation_path,list_escalation_levels"
```

### 📊 Monitoring & Alerting (42 tools)
*For platform teams setting up observability*

```bash
ROOTLY_MCP_ENABLED_TOOLS="list_alerts,get_alert,get_alert_by_short_id,create_alert_group,update_alert_group,list_alert_groups,create_alert_route,update_alert_route,list_alert_routes,get_alert_route,list_alert_events,get_alert_event,update_alert_event,create_heartbeat,update_heartbeat,list_heartbeats,get_heartbeat,create_pulse,update_pulse,list_pulses,get_pulse,create_dashboard,update_dashboard,list_dashboards,get_dashboard,create_dashboard_panel,update_dashboard_panel,list_status_pages,get_status_page,update_status_page,list_status_page_templates,get_status_page_template,list_communications_templates,update_communications_template,create_live_call_router,update_live_call_router,list_services,list_teams,get_current_user,list_environments,list_severities"
```

### 📋 Post-Incident Analysis (30 tools)
*For SREs doing retrospectives and process improvement*

```bash
ROOTLY_MCP_ENABLED_TOOLS="get_incident,update_incident,find_related_incidents,suggest_solutions,list_incident_action_items,create_incident_action_item,update_incident_form_field_selection,create_post_incident_review,update_post_incident_review,list_post_incident_reviews,get_post_incident_review,create_retrospective_step,update_retrospective_step,list_retrospective_steps,create_retrospective_process,update_retrospective_process,list_retrospective_processes,create_playbook,update_playbook,list_playbooks,get_playbook,create_playbook_task,update_playbook_task,list_causes,get_cause,update_cause,list_incident_types,get_incident_type,update_incident_type,get_current_user"
```

### 📈 Analytics & Reporting (15 tools)
*For leadership and metrics teams (read-only focus)*

```bash
ROOTLY_MCP_ENABLED_TOOLS="list_incidents,search_incidents,collect_incidents,list_teams,list_services,list_schedules,get_oncall_shift_metrics,get_shift_incidents,list_dashboards,get_dashboard,list_alerts,list_heartbeats,list_pulses,get_current_user"
```

### Multiple MCP Instances for Different Teams

You can run multiple MCP instances with different tool subsets:

```json
{
  "mcpServers": {
    "rootly-incident-response": {
      "command": "uvx", "args": ["--from", "rootly-mcp-server", "rootly-mcp-server"],
      "env": {
        "ROOTLY_API_TOKEN": "<token>",
        "ROOTLY_MCP_ENABLED_TOOLS": "list_incidents,get_incident,create_incident,find_related_incidents,suggest_solutions..."
      }
    },
    "rootly-oncall-management": {
      "command": "uvx", "args": ["--from", "rootly-mcp-server", "rootly-mcp-server"],
      "env": {
        "ROOTLY_API_TOKEN": "<token>",
        "ROOTLY_MCP_ENABLED_TOOLS": "list_schedules,update_schedule,create_override_shift,get_oncall_shift_metrics..."
      }
    }
  }
}
```

### With uvx

```json
{
  "mcpServers": {
    "rootly": {
      "command": "uvx",
      "args": [
        "--from",
        "rootly-mcp-server",
        "rootly-mcp-server"
      ],
      "env": {
        "ROOTLY_API_TOKEN": "<YOUR_ROOTLY_API_TOKEN>"
      }
    }
  }
}
```

## Features

- **Dynamic Tool Generation**: Automatically creates MCP resources from Rootly's OpenAPI (Swagger) specification
- **Smart Pagination**: Uses bounded pagination and compact incident responses to prevent context window overflow
- **API Filtering**: Limits exposed API endpoints for security and performance
- **Intelligent Incident Analysis**: Smart tools that analyze historical incident data
  - **`find_related_incidents`**: Uses TF-IDF similarity analysis to find historically similar incidents
  - **`suggest_solutions`**: Mines past incident resolutions to recommend actionable solutions
- **MCP Resources**: Exposes incidents, teams, on-call status, and workflow guides as structured resources for AI context
- **Intelligent Pattern Recognition**: Automatically identifies services, error types, and resolution patterns
- **On-Call Health Integration (self-hosted only)**: Detects workload health risk in scheduled responders

## Supported Tools

The default tool surface depends on deployment profile:

- Hosted and self-hosted default: **2 tools** listed (`search_tools` and `call_tool`, which reach every tool)
- `?toolsets=all`: about **650 tools** listed
- Hosted slim profile (deprecated): about **85 tools**

### Custom Agentic Tools

- `check_oncall_health_risk` - self-hosted only
- `check_responder_availability`
- `collect_incidents`
- `create_incident` - create a new incident with a scoped set of fields for agent workflows
- `create_override_recommendation`
- `find_related_incidents`
- `get_incident` - retrieve a single incident for direct verification, including PIR-related fields
- `get_alert_by_short_id`
- `get_investigation` - an AI SRE investigation's current status, outcome, summary and root cause (by id, or latest for an alert/incident)
- `get_oncall_handoff_summary`
- `get_oncall_schedule_summary`
- `get_oncall_shift_metrics`
- `get_server_version`
- `get_shift_incidents`
- `list_endpoints` (deprecated: use `search_tools`; removed in the next major release)
- `list_investigations`
- `list_incidents`
- `list_shifts`
- `search_incidents`
- `start_investigation`, `cancel_investigation` - start or cancel an AI SRE investigation; write tools
- `suggest_solutions`

The retired `get_investigation_progress` tool has been removed. Use
`get_investigation` to check the current status and result after starting an
investigation; the API no longer provides a step-by-step progress stream.
- `update_incident` - update native incident fields with severity validation; retrospective status changes require the Rootly UI

### OpenAPI-Generated Tools

> **Tool naming:** all tools use `snake_case`. The historical `camelCase` names
> (e.g. `getScheduleShifts`, `listIncidents`) are no longer advertised in
> `tools/list`, but remain callable as hidden aliases — they are transparently
> routed to their `snake_case` canonical. Update configs and `ROOTLY_MCP_ENABLED_TOOLS`
> allowlists to the `snake_case` names; legacy camelCase allowlist entries are
> auto-canonicalized.

```text
list_workflow_runs
create_incident_action_item
create_incident_form_field_selection
create_workflow_task
get_alert
get_alert_event
get_alert_group
get_alert_route
get_alert_source
get_alert_urgency
get_catalog
get_catalog_entity
get_catalog_property
get_cause
get_current_user
get_custom_form
get_environment
get_escalation_level
get_escalation_path
get_escalation_policy
get_form_field
get_form_field_option
get_functionality
get_functionality_incidents_chart
get_functionality_uptime_chart
get_incident_action_items
get_incident_form_field_selection
get_incident_type
get_on_call_role
get_on_call_shadow
get_override_shift
get_schedule
get_schedule_rotation
get_schedule_shifts
get_service
get_service_incidents_chart
get_service_uptime_chart
get_severity
get_status_page
get_status_page_template
get_team
get_team_incidents_chart
get_user
get_workflow
get_workflow_form_field_condition
get_workflow_group
get_workflow_task
list_alert_events
list_alert_groups
list_alert_routes
list_alert_sources
list_alert_urgencies
list_alerts
list_all_incident_action_items
list_catalog_entities
list_catalog_properties
list_catalogs
list_causes
list_custom_forms
list_environments
list_escalation_levels
list_escalation_levels_paths
list_escalation_paths
list_escalation_policies
list_form_field_options
list_form_fields
list_functionalities
list_incident_action_items
list_incident_alerts
list_incident_form_field_selections
list_incident_types
list_observability_logs
list_observability_patterns
count_observability_logs
list_on_call_roles
list_on_call_shadows
list_override_shifts
list_schedule_rotation_active_days
list_schedule_rotation_users
list_schedule_rotations
list_schedules
list_services
list_severities
list_shifts
list_status_page_templates
list_status_pages
list_teams
list_users
list_workflow_form_field_conditions
list_workflow_groups
list_workflows
list_workflow_tasks
update_environment
update_escalation_level
update_escalation_path
update_escalation_policy
update_functionality
update_incident_type
update_on_call_role
update_on_call_shadow
update_override_shift
update_schedule
update_schedule_rotation
update_service
update_severity
update_team
update_workflow
update_incident_form_field_selection
update_workflow_task
```

Every public Rootly API operation is a tool, deletes included when write tools are enabled, so the MCP can do whatever your API key can. The only operations left out are the legacy alert routing rules (replaced by alert routes) and ones that answer with a stream, which a tool call cannot return.

**Confirmation.** Every write and delete asks before it runs, and so does every call in the `admin` toolset (API keys, authorizations, secrets, roles and permission sets, webhooks, on-call pay reports, IP allowlist, verified domains, status page SAML, private agents, edge connectors), reads included, because they return keys and secrets. Reads elsewhere run without asking. How the server asks depends on the client:

- A client that answers MCP input requests shows the preview and runs the call only if the user accepts.
- On stdio, a client that supports elicitation is asked the same way.
- Any other client gets the preview and a `confirmation_token` instead. Sending the same call again with that token runs it (through `call_tool`, pass it as `call_tool`'s `confirmation_token`). The token is valid for 5 minutes, only for the same tool and arguments, and only for the API key that asked. The agent should show the preview to the user and send the token only once they agree.

Code Mode always uses the token. `ROOTLY_MCP_CONFIRM_WRITES=false` turns confirmation off for a self-hosted server.

## On-Call Health Integration (Self-Hosted Only)

Integrates with [On-Call Health](https://oncallhealth.ai) to detect workload health risk in scheduled responders.

`check_oncall_health_risk` is unavailable on the hosted MCP service, including
the full and slim profiles, Streamable HTTP, and Code Mode. It is not
registered in hosted mode, so an API key or `ROOTLY_MCP_ENABLED_TOOLS` allowlist
cannot enable it. Ordinary on-call scheduling and incident tools remain available.

Self-hosted deployments retain this integration. Operators are responsible for
appropriate employee disclosure and data handling for their deployment.

### Setup

Set the `ONCALLHEALTH_API_KEY` environment variable:

```json
{
  "mcpServers": {
    "rootly": {
      "command": "uvx",
      "args": ["--from", "rootly-mcp-server", "rootly-mcp-server"],
      "env": {
        "ROOTLY_API_TOKEN": "your_rootly_token",
        "ONCALLHEALTH_API_KEY": "och_live_your_key"
      }
    }
  }
}
```

### Usage

```
check_oncall_health_risk(
    start_date="2026-02-09",
    end_date="2026-02-15"
)
```

Returns at-risk users who are scheduled, recommended safe replacements, and action summaries.

## Example Skills

Pre-built Claude Code skills:

### 🚨 [Rootly Incident Responder](examples/skills/rootly-incident-responder.md)

This skill:
- Analyzes production incidents with full context
- Finds similar historical incidents using ML-based similarity matching
- Suggests solutions based on past successful resolutions
- Coordinates with on-call teams across timezones
- Correlates incidents with recent code changes and deployments
- Creates action items and remediation plans
- Provides confidence scores and time estimates

**Quick Start:**
```bash
# Copy the skill to your project
mkdir -p .claude/skills
cp examples/skills/rootly-incident-responder.md .claude/skills/

# Then in Claude Code, invoke it:
# @rootly-incident-responder analyze incident #12345
```

It demonstrates a full incident response workflow using Rootly tools and GitHub context.

### On-Call Shift Metrics

Get on-call shift metrics for any time period, grouped by user, team, or schedule. Includes primary/secondary role tracking, shift counts, hours, and days on-call.

```
get_oncall_shift_metrics(
    start_date="2025-10-01",
    end_date="2025-10-31",
    group_by="user"
)
```

### On-Call Handoff Summary

Complete handoff: current/next on-call + incidents during shifts.

```python
# All on-call (any timezone)
get_oncall_handoff_summary(team_ids="team-1,team-2", timezone="America/Los_Angeles")

# Regional filter - only show APAC on-call during APAC business hours
get_oncall_handoff_summary(timezone="Asia/Tokyo", filter_by_region=True)
```

Regional filtering shows only people on-call during business hours (9am-5pm) in the specified timezone.

Returns: `schedules` with `current_oncall`, `next_oncall`, and `shift_incidents`

### MCP Resources for Context

AI agents can access these resources for situational awareness:

- **`incident://{incident_id}`** - Detailed incident information for specific incidents
- **`team://{team_id}`** - Team details including name, color, and metadata  
- **`rootly://incidents`** - List of recent incidents for quick reference
- **`rootly://oncall-status`** - Current on-call status across all schedules (critical for incident response)
- **`rootly://workflow-guide`** - Step-by-step workflow guidance for common operations

Example usage: *"Check the current on-call status"* → AI reads `rootly://oncall-status` resource

### Shift Incidents

Incidents during a time period, with filtering by severity/status/tags.

```python
get_shift_incidents(
    start_time="2025-10-20T09:00:00Z",
    end_time="2025-10-20T17:00:00Z",
    severity="critical",  # optional
    status="resolved",  # optional
    tags="database,api",  # optional
)
```

Returns: `incidents` list + `summary` (counts, avg resolution time, grouping)


## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for developer setup and guidelines.

## Play with it on Postman
[<img src="https://run.pstmn.io/button.svg" alt="Run In Postman" style="width: 128px; height: 32px;">](https://god.gw.postman.com/run-collection/45004446-1074ba3c-44fe-40e3-a932-af7c071b96eb?action=collection%2Ffork&source=rip_markdown&collection-url=entityId%3D45004446-1074ba3c-44fe-40e3-a932-af7c071b96eb%26entityType%3Dcollection%26workspaceId%3D4bec6e3c-50a0-4746-85f1-00a703c32f24)


## About Rootly AI Labs

This project was developed by [Rootly AI Labs](https://labs.rootly.ai/), where we're building the future of system reliability and operational excellence. As an open-source incubator, we share ideas, experiment, and rapidly prototype solutions that benefit the entire community.
![Rootly AI logo](https://github.com/rootlyhq/EventOrOutage/raw/main/rootly-ai.png)
