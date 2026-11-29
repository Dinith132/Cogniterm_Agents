# Cogniterm Agents

Python backend for Cogniterm. It turns a natural-language request into a plan, generates shell commands for each step, waits for the desktop app to run them, and writes a short report when the run finishes.

The [Cogniterm](https://github.com/Dinith132/Cogniterm) desktop app talks to this server over HTTP and WebSocket.

## What it does

- **Planner** splits the request into ordered steps.
- **Coder** writes the command for the current step, using output from earlier steps.
- **Step manager** checks whether the command output actually completed the step.
- **Debugger** rewrites a failed command, up to two retries.
- **Summarizer** produces the final report from the steps that succeeded.

Commands are not executed inside this process. The server sends each command to the connected client and waits for `EXECUTE_CODE_RESULT` or `COMMAND_REJECTED`.

## LLM failover

API keys live in a local SQLite database (`data/cogniterm.db`) and are never returned in full by the API. On each call, [LiteLLM](https://github.com/BerriAI/litellm) tries enabled keys in priority order.

Supported providers:

| Provider | Stored as |
| --- | --- |
| Google Gemini | `gemini` |
| OpenAI | `openai` |
| Anthropic | `anthropic` |
| xAI Grok | `grok` |
| OpenRouter | `openrouter` |
| llama.cpp (`llama-server` on `http://127.0.0.1:8080/v1`) | `llamacpp` |

A key that fails is cooled down for 60 seconds. If every key fails, the WebSocket sends `NO_KEYS_ERROR` instead of crashing the connection.

## Run locally

Python 3.10 or newer.

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python server.py
```

The API listens on `http://0.0.0.0:8000`. The desktop app expects:

- REST: `http://localhost:8000`
- WebSocket: `ws://localhost:8000/ws`

Add at least one API key before sending a request. The desktop Settings screen does this, or you can use the REST API below.

## REST API

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/keys` | List keys. Secrets are masked. |
| `POST` | `/keys` | Add a key. |
| `PATCH` | `/keys/{id}` | Update label, model, secret, priority, or enabled. |
| `PUT` | `/keys/order` | Set failover order. The first id is tried first. |
| `POST` | `/keys/{id}/test` | Run a short live call with that key. |
| `DELETE` | `/keys/{id}` | Delete a key. |
| `GET` | `/settings` | Read settings. Currently `auto_approve`. |
| `PUT` | `/settings` | Update settings. |

Interactive docs are at `http://localhost:8000/docs` while the server is running.

## WebSocket

Connect to `/ws` and send the user request as a plain text frame. The server streams JSON messages such as `PLAN_STEPS`, `STEP_CODE`, `STEP_EXECUTION_REQUEST`, `SUMMARY_REPORT`, and `REQUEST_COMPLETE`, then a final `{"__END__": "__END__"}` frame.

When a `STEP_EXECUTION_REQUEST` arrives, the client runs the command and replies with JSON:

```json
{
  "type": "EXECUTE_CODE_RESULT",
  "request_id": "req-…",
  "step_id": "step-…",
  "output": "command stdout and stderr",
  "success": true
}
```

Send `COMMAND_REJECTED` with the same `request_id` and `step_id` to stop the run.

## Tests

```bash
pytest
```

## Layout

```
server.py          FastAPI app, WebSocket endpoint
main.py            Orchestrator
agents/            Planner, coder, debugger, step manager, summarizer
api/               REST models and routes
db/                SQLite schema and queries
llm/               Provider failover
```

`data/*.db` is gitignored. Keys are stored in plaintext for local use. Do not expose this server on a public network until keys are encrypted and the API requires authentication.
