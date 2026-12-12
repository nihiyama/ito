# ito

**English** · [日本語](README.ja.md)

[Quick start](#quick-start) · [Use an existing Mattermost server](#use-an-existing-mattermost-server) · [Choose a model](#choose-a-model) · [Run as a service](#run-as-a-service-and-recover-deliveries) · [Development](#development)

ito is a Python bot for questions, design reviews, and quality reviews in Mattermost.
Requesters get answers in the thread where they asked. In a separate channel, the reviewer can
check sources, discuss the request, and approve the exact draft that goes back to the requester.

## Features

| Feature | How it works |
| --- | --- |
| One case per thread | Mention the bot in the review channel to open a case. Follow-up questions stay in the same thread. |
| Answers and handoffs | The model can answer general questions, ask for missing details, and pass issues that need human judgment to the reviewer. It can answer part of a question before handing off the rest. |
| Draft approval | The reviewer works with drafts and notes in a private thread and sends a specific draft ID and version. Changes to the input invalidate older drafts. |
| Source review (optional) | ito reads Markdown and PDF attachments and registered Git repositories. It separates facts, concerns, and unread material, and shows the list of citations to the reviewer. |
| Reusable review criteria (optional) | Reviewers can approve a criterion, its conditions, and its exceptions for use in later cases. Sending a reply and adopting a criterion are separate actions. |
| Recovery | ito receives events over WebSocket, reconnects after interruptions, and retrieves missed posts through the REST API. PostgreSQL stores sync positions, cases, drafts, and delivery status. |

This repository builds on the bot from `ito-poc` at commit `be90af4`. It excludes the web demo and evaluation dashboard.

## Quick start

Try a full review on a fresh local Mattermost instance without calling an external model API.
If you already have a server, skip to [Use an existing Mattermost server](#use-an-existing-mattermost-server).

### 1. Choose where to run Python

Run commands from the repository root. The local setup uses Docker and Docker Compose v2.
It exposes PostgreSQL on `127.0.0.1:15432` and Mattermost on `127.0.0.1:18065`.
Mattermost and ito use separate database containers.

**On the host**

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and Git.
ito supports Python 3.11 and later. The default development version is 3.11.
These examples use macOS or Linux.

```sh
uv sync --locked
docker compose --profile mattermost up -d --wait db mattermost
uv run python scripts/setup_local.py
```

**In a Dev Container**

Run this command on the host, then open the repository in VS Code and select
**Dev Containers: Reopen in Container**. The container sets up Python, uv, the development
dependencies, and the ito database.

```sh
docker compose --profile mattermost up -d --wait db mattermost
```

If you use the Dev Container CLI, run `devcontainer up --workspace-folder .` on the host
and prefix subsequent container commands with `devcontainer exec --workspace-folder .`.
From the container terminal, initialize Mattermost with the following command.

```sh
uv run python scripts/setup_local.py --container
```

### 2. Load the configuration and start ito

Run the setup script only once, on a **fresh local Mattermost instance** started by this Compose project.
It creates the first administrator and reviewer, `reviewer`, a regular bot account named `ito`,
the team `ito-local`, and two private channels, `review` and `reviewers`.
It saves the bot configuration in `.local/ito.env` and the sign-in password in `.local/reviewer.password`.

```sh
cp -n .local/ito.env .env
uv run alembic upgrade head
uv run ito check
uv run ito
```

The copy command preserves an existing `.env`. Check its connection settings before starting the bot.
The `check` command verifies the bot's credentials, channel membership, database revision, and model
settings. On the first run it records the channel and account IDs in the database.

When the log shows `relay_started`, sign in to [Mattermost](http://localhost:18065) as `reviewer`.
Press Ctrl+C in the terminal to stop ito.

### 3. Try a review

The bot uses Japanese command tags and prompts. Copy the Japanese examples below to exercise
the mock workflow. If your bot has a name other than `ito`, replace `@ito` with its actual mention.

1. In `review`, start a new thread with `@ito この設計をレビューしてください。` (“Please review this design.”).
2. Open the corresponding thread in `reviewers` and reply with `@ito 再試行の回数上限を決めてください。確認ありがとうございます。` (“Please set a retry limit. Thanks for checking.”).
3. Read the proposed message under **送信予定本文** (“Message to send”). Reply in the same thread using the draft ID and version shown by the bot, for example `@ito #送信 A1 v1` (“Send draft A1, version 1”).
4. Check that exactly one approved reply arrived in the original `review` thread. Post `@ito #完了` to close the case.

The `mock` profile returns fixed examples. To try a general question, start a new thread with
`@ito HTTP とは何ですか？` (“What is HTTP?”). Internal notes without a mention stay in the
reviewer's thread. Check the draft before sending because it may incorporate those notes.

## Use an existing Mattermost server

1. On the host, run `uv sync --locked`. To start just the bundled development database, run `docker compose up -d --wait db`. The Dev Container handles both steps automatically. For an external PostgreSQL server, create a dedicated database named `ito` owned by `ito_app`. Use separate credentials in production.
2. Enable bot account creation in Mattermost. Under **Integrations**, create a bot with regular member permissions and save its token. Add the bot to the team and both channels listed below. Add the reviewer to both channels as well.
3. Copy the [configuration template](.env.example) with `cp -n .env.example .env` and run `chmod 600 .env`. Set the database URL, Mattermost URL, bot username, and token.
4. Run `uv run ito ids --reviewer alice` with the reviewer's actual username in place of `alice`. Copy the returned IDs into `.env`.
5. Run `uv run alembic upgrade head`, then `uv run ito check`, then `uv run ito`. Posts from before the first sync do not open new cases.

| Environment variable | What to set |
| --- | --- |
| `ITO_DATABASE_URL` | Use a PostgreSQL URL such as `postgresql://ito_app:password@host:5432/ito`. The Dev Container and the Compose bot service connect to the bundled database automatically. |
| `MATTERMOST_URL` | The server URL as seen by the bot. Omit the `/api/v4` suffix. Use `http://localhost:18065` on the local host or `http://mattermost:8065` inside Compose. |
| `ITO_MATTERMOST_PUBLIC_URL` | The URL people use to open thread links. Defaults to `MATTERMOST_URL`. Use `http://localhost:18065` for both local setups. |
| `MATTERMOST_BOT_TOKEN` | The bot account's access token. To read it from a file, set only `MATTERMOST_BOT_TOKEN_FILE` instead. |
| `MATTERMOST_BOT_USERNAME` | The bot name without `@`. If set, ito checks it against the token owner. Otherwise ito reads the name from the API. |
| `ITO_REVIEW_CHANNEL_ID` | **Review channel** for requests and answers shared by requesters, the reviewer, and other participants. Specify one channel. |
| `ITO_REVIEWER_CHANNEL_ID` | **Reviewer channel** for internal notes, drafts, and send commands. Choose a separate private channel with restricted membership. |
| `ITO_REVIEWER_USER_ID` | The user ID of the one reviewer who can send drafts, reject requests, and close cases. |
| `ITO_RELAY_REFRESH_SECONDS` / `ITO_RELAY_HTTP_TIMEOUT` | Sync interval and HTTP timeout in seconds. Defaults are 30 and 10 respectively. |

Use 26-character channel and user IDs. The two channel IDs must be distinct, and each variable accepts
one ID. Even if the bot belongs to other channels, it ignores their posts.
Startup stops if the public URL, channel pair, bot ID, or reviewer ID differs from the initial registration.
Use a separate database to try another environment.

## Choose a model

Set `ITO_MODEL_PROFILE` to one of the following values. The `.env.example` file selects `mock`.
If you omit the variable, ito defaults to `disabled`.

| Profile | Behavior and required settings |
| --- | --- |
| `disabled` | Accepts requests and hands them to a human. Draft generation and sending approved drafts are disabled. |
| `mock` | Simulates questions, handoffs, drafts, and delivery without calling a model API. |
| `openai` | Uses the OpenAI Responses API. Set `OPENAI_MODEL` and `OPENAI_API_KEY`. |
| `litellm` | Set `LITELLM_BASE_URL` (for example, `https://proxy.example.org/v1`), `LITELLM_MODEL` (the proxy's model alias), and `LITELLM_API_KEY`. |

ito connects to LiteLLM through the OpenAI-compatible **LiteLLM Proxy**. Choose a model that supports
the Responses API, function calling, strict JSON Schema output, and token usage reporting.
Analyzing PDF images also requires image input. ito never switches providers automatically after a failure.

Run `uv run ito model-check` to check the configuration and database usage limits without calling
the model API. While a model-backed case remains open, ito refuses to start with a different profile
or model name.

Normal operation requires no evaluation ID. Each case has call and usage limits. Configure spending
limits with the provider because ito does not impose a billing cap across all cases.
To share a usage limit across evaluation cases, run
`uv run ito evaluations create --profile mock --contract review-perspectives-v1`
and set `ITO_MODEL_EVALUATION_ID` to the returned ID. The `limit_nano` field measures weighted
usage inside ito. Actual charges depend on your provider and model.

**Data handling.** When you select a live model, ito may send questions, reviewer notes, and
source material to the configured endpoint. Requests specify `store=false`. Check retention
settings at both the proxy and the upstream provider. PostgreSQL retains case text, and the
configured storage directory retains source files. Keep `.env`, `.local/`, and `.data/` out of Git.

## Commands and source material

| Example post | Where to use it and what it does |
| --- | --- |
| `@ito #状況` | In either thread, show the current status and the next step. |
| `@ito #取下げ` | The requester withdraws the request in the original thread. |
| `@ito #案破棄 A1 v2` | The reviewer discards the specified draft version in the private thread. |
| `@ito #完了` / `@ito #却下` / `@ito #再開` | The reviewer completes, rejects, or reopens the case. Closing a case leaves both channels in place. |
| `@ito #観点採用 C1 v1` | The reviewer adopts a proposed review criterion after checking its wording and applicability. |

- **Attachments.** Set `ITO_SOURCE_ENABLED=true` and point `ITO_SOURCE_STORAGE_DIR` at writable, persistent storage. Attach a Markdown or PDF file to a new request. On macOS, the PDF worker cannot set a virtual memory limit. Use a Linux container if you need that limit.
- **Git.** Set `ITO_GIT_REPOSITORIES_FILE` to the path of a registry file. An example entry is `[{"alias":"design","url":"https://github.com/example/design.git","paths":["docs"]}]`. Include the registered URL and `ref=main path=docs/design.md` in the request. ito pins the retrieved commit and never executes code from the repository.
- **Review criteria.** Set `ITO_PERSPECTIVES_ENABLED=true` to reuse confirmed criteria. Use `ITO_PERSPECTIVES_CORPUS` to separate collections. Settings for source material and criteria apply to new cases opened after activation.

## Run as a service and recover deliveries

Stop any foreground bot process first. In `.env`, set `MATTERMOST_URL` to a URL reachable from
the bot container. For the bundled Mattermost server, use `http://mattermost:8065`. Keep the public URL unchanged.

```sh
docker compose -f compose.yaml -f compose.bot.yaml build bot
docker compose -f compose.yaml -f compose.bot.yaml run --rm bot migrate
docker compose -f compose.yaml -f compose.bot.yaml run --rm bot check
docker compose -f compose.yaml -f compose.bot.yaml up -d bot
docker compose -f compose.yaml -f compose.bot.yaml logs -f bot
```

The `restart: unless-stopped` policy brings the bot back after a crash or Docker restart.
A database lock prevents two bots from running against the same schema. To update ito, run
`docker compose -f compose.yaml -f compose.bot.yaml stop bot` and repeat the commands above.
To run directly on the host, configure your service manager with the repository as the working
directory, `.venv/bin/ito` as the executable, and automatic restart on failure.

```sh
uv run ito cases list
uv run ito runs
uv run ito deliveries list
uv run ito deliveries reconcile "$DELIVERY_ID"
```

Before running the last command, set the shell variable `DELIVERY_ID` to a delivery UUID from
`deliveries list`. When delivery status is `unknown`, use `reconcile` to look for an existing
Mattermost post before attempting to send again. Only after an administrator confirms the post was
never sent should you stop the bot, follow `ito deliveries resolve-not-sent --help` to clear the
hold, and issue a new send command.

To stop the local stack, use `docker compose -f compose.yaml -f compose.bot.yaml --profile '*' stop`.
If you have no bot `.env` file, use `docker compose --profile '*' stop`. Named volumes retain the
databases, Mattermost data, and source files. Reuse the same database and source storage together on restart.

## Database migrations

Alembic uses [alembic.ini](alembic.ini) and [src/migrations](src/migrations).
It reads `ITO_DATABASE_URL` from the environment or `.env` and normally uses the `ito_relay` schema.
Stop the bot and run these commands from the repository root.

```sh
uv run alembic upgrade head
uv run alembic current
uv run alembic check
```

Both `uv run ito migrate` and Docker's `bot migrate` also run Alembic's `upgrade head`.
ito records the applied revision in `alembic_version` and checks it against the code at startup.
On the first upgrade of a database created by the previous migration system, ito checks the file
names, order, and checksums in `schema_migrations`. It recognizes matching revisions as already
applied and runs only the remaining ones. Missing or inconsistent history stops the upgrade.

### Generate a revision from model changes

1. Bring the development database up to date with `uv run alembic upgrade head`.
2. Edit the SQLAlchemy models in [src/core/models](src/core/models). Import new modules in `__init__.py` so that Alembic sees the tables in `Base.metadata`.
3. Generate a revision. Replace the example message with a description of your change.

```sh
uv run alembic revision --autogenerate -m "add reviewer notification preference"
```

4. Review `upgrade()` and `downgrade()` in [src/migrations/versions](src/migrations/versions). Check column renames, CHECK constraints, partial indexes, and data conversions manually.
5. Run `uv run alembic upgrade head` and `uv run alembic check`, then run the database tests below. Use `uv run alembic history` to inspect the revision history.

Create a new revision to correct one that is already applied. Test downgrades on a disposable
database because they can delete data.

## Development

### Tests

Tests mirror the `src/` layout under `tests/` and use `test_*.py` filenames.
For example, [review.py](src/core/services/review.py) has its tests in
[tests/core/services/test_review.py](tests/core/services/test_review.py).
Shared helpers, including the Mattermost test double and database setup, live in [tests/support](tests/support).

```sh
# CLI and long-running worker
uv run pytest -q tests/bot

# Parsing incoming posts
uv run pytest -q tests/core/schemas/test_posts.py

# Alembic upgrades and recovery (requires the test database)
uv run pytest -q tests/migrations
```

### Run all checks

```sh
uv sync --locked
uv run ruff check .
uv run ruff format --check .
uv run pytest -q
```

Database tests run when `ITO_TEST_DATABASE_URL` is set. The Dev Container sets it automatically.
To run the full suite against the bundled database on the host, install Git and OpenSSL and run these commands.

```sh
docker compose up -d --wait db
ITO_TEST_DATABASE_URL=postgresql://ito_app:ito_local@127.0.0.1:15432/ito uv run pytest -q
```

Each database test creates and drops a separate `ito_relay_test_*` schema. Use a dedicated test database.

### Directory layout

```text
src/
├── migrations/      Alembic environment and revisions in versions/
├── core/
│   ├── infra/       Settings, database engine, Mattermost, models, and source retrieval
│   ├── crud/        Database access, locks, and inbound and outbound queues
│   ├── models/      SQLAlchemy table definitions
│   ├── schemas/     Pydantic post and model contracts and prompts
│   └── services/    Case workflows, drafts, sources, review criteria, and delivery decisions
└── bot/             CLI, main loop, reconnection, and synchronization
```

[Development guidelines (Japanese)](AGENTS.md) · [MIT License](LICENSE)
