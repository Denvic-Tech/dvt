<div align="center">

# DVT

### Denvic Visual Transformer

**Build, run, and monitor data pipelines in a visual node-based workspace.**

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL_v3-blue.svg)](LICENSE)
[![Python 3.13](https://img.shields.io/badge/Python-3.13-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Docker](https://img.shields.io/badge/Docker-ready-2496ED?logo=docker&logoColor=white)](https://www.docker.com/)
[![GitHub](https://img.shields.io/badge/source-GitHub-181717?logo=github)](https://github.com/Denvic-Tech/dvt)

[Getting started](#getting-started) · [Features](#features) · [Architecture](#architecture) · [Development](docs/DEVELOPMENT.ru.md) · [Русский](docs/README.ru.md) · [License](#license)

</div>

---

## What is DVT?

DVT is an open-source visual ETL platform for creating and executing data pipelines as graphs of reusable nodes.

Instead of wiring every workflow together in code, you build a pipeline in the web UI, connect data sources, transformations, and destinations, then run and monitor it through DVT's distributed execution backend.

DVT is designed for self-hosted environments and extensibility: the platform provides a Node DSL, an extension system, APIs, scheduling, real-time execution events, and a worker-based runtime for scaling pipeline execution.

## Documentation and external links

- Main user documentation: https://docs.denvic.tech/dvt_docs/dvt_docs/
- Developer website and technical support (extended plans): https://denvic.tech/products/dvt-visual-etl/
- Support channel: https://t.me/extractor1CBI

## Features

<table>
<tr>
<td width="50%" valign="top">

### 🧩 Visual pipelines

Build ETL workflows in a node-based editor and keep complex data flows understandable at a glance.

### ⚡ Distributed execution

Run pipelines asynchronously through task workers backed by PostgreSQL, Celery, and Valkey.

### 🧱 Extensible Node DSL

Create reusable sources, transformations, destinations, and system nodes using DVT's Python DSL.

### 🧰 Extension system

Add functionality through documented extension interfaces without having to modify DVT Core.

</td>
<td width="50%" valign="top">

### 🗓️ Scheduling

Run projects automatically on cron schedules using the built-in project scheduler.

### 📡 Real-time monitoring

Receive execution status and events in the UI over WebSocket while pipelines are running.

### 🔌 API-first backend

Use the FastAPI Gateway and OpenAPI surface to integrate DVT with surrounding systems.

### 🐳 Self-hosted deployment

Deploy DVT on your own infrastructure with Docker and Docker Compose.

</td>
</tr>
</table>

## Getting started

### Run DVT with the installer

On a Linux amd64 host with systemd and root or sudo access, run in an administrative terminal:

```bash
bash <(sudo curl -fsSL https://raw.distribution.denvic.tech/dvt/install.sh)
```

The command starts the installer from the latest ready stable release in the signed
catalog. On a clean host, it can install Docker Engine and Compose automatically.
Keep the terminal open until you submit the installation form.

1. Open the complete **Manager** link printed in the terminal, including its
   one-time `#pairing=…` code. The new installer uses HTTP on port `8888` and
   selects a free port when the default is occupied.
2. Select the DVT version, server addresses, installation directory, application
   port, worker count, and optional AI MCP.
3. Click **Установить DVT** and follow the progress log.
4. After installation succeeds, click **Открыть DVT** and create the first administrator.

The pairing code is valid for ten minutes. Repeat the command in an interactive
terminal to obtain a new link. Use a trusted network or restrict access to the
manager port because HTTP transmits data in plain text. Existing installations
with local HTTPS use the access instructions printed by their installer.

Use `--channel rc` to start from the latest ready release candidate, or
`--version 1.24.0` to select an exact release. If the server is behind NAT,
`--public-url` sets the DVT address explicitly. Host requirements, address setup,
and installer options are described in the
[installation and upgrade guide](services/installation_manager/customer_installation.md).

### Configure a running installation

Open **Настройки** as a superadministrator. On manager-controlled installations,
**Сеть** publishes one or more host IP and port pairs to the proxy's HTTP port.
Keep the independent manager link available. Sign in through the primary URL and
confirm within 120 seconds of readiness, or the manager restores the previous route.

**Выполнение и ресурсы** controls worker count, CPU and memory per worker, memory
protection and task duration. New installations default to four single-slot workers.
Reducing capacity or replacing workers waits for accepted work to finish.
See the [configuration and recovery guide](services/installation_manager/customer_installation.md#настройки-экземпляра).

### Update an existing installation

A superadministrator opens **Настройки → Обслуживание**, selects a reachable release,
and prepares the update while DVT remains available. Save the operation ID and
open the independent manager before applying the update. Confirm the maintenance
window, then follow the operation log while the main UI may be temporarily unavailable.

The guide covers [updates from the previous manager](services/installation_manager/customer_installation.md),
[offline installation and updates](scripts/offline/README.md), and
[continuation and recovery by operation ID](services/installation_manager/recovery.md).

### Start the development stack

For local development, clone the repository with its UI submodule:

```bash
git clone --recurse-submodules https://github.com/Denvic-Tech/dvt.git
cd dvt
```

Then start the Docker development environment:

```bash
docker compose --project-directory . \
  -f docker/docker-compose.base.yaml \
  -f docker/docker-compose.dev.yaml \
  up --build
```

Default development endpoints include:

| Service | URL |
| --- | --- |
| DVT UI | `http://localhost:81` |
| Gateway API docs | `http://localhost:8001/api/docs` |
| Project Scheduler API docs | `http://localhost:8002/docs` |
| Reverse proxy | `http://localhost:80` |

### Run Python on the host

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and the
[Linux system dependencies](docs/DEVELOPMENT.ru.md#требования) if applicable. Run these commands
from the repository root on Linux or Windows.

```shell
uv sync --locked
uv run --locked python -m contracts.tools.gen_protos
```

The [Development Guide](docs/DEVELOPMENT.ru.md) covers individual service startup, migrations,
testing, Docker workflows, UI submodule handling, and troubleshooting.

### Change the DVT version

The development environment includes `bump` on Linux and Windows. A fresh `uv sync --locked`
installs it. After pulling this change into an existing checkout, run `uv sync --locked --inexact`
once to add the command and keep extra packages installed by extensions.

Run these commands from the DVT repository root to preview and apply the next RC.

```shell
git fetch --tags
uv run --no-sync bump rc --dry-run
uv run bump rc
```

| Command | Starting version | Result |
| --- | --- | --- |
| `uv run bump major` | `1.25.0` | `2.0.0` |
| `uv run bump minor` | `1.25.0` | `1.26.0` |
| `uv run bump patch` | `1.25.0` | `1.25.1` |
| `uv run bump minor --rc` | `1.25.0` | `1.26.0rc1` |
| `uv run bump rc` | `1.25.0rc5` | `1.25.0rc6` |
| `uv run bump stable` | `1.25.0rc5` | `1.25.0` |

Use `--rc` with major, minor, or patch to start a candidate cycle. Finish an active
cycle before changing any of those components. The command checks local tags and uses
`uv version --no-sync` followed by `uv lock --check`. It restores both files if either step fails.

By default, `uv run` can update the lockfile and environment before `bump` starts, even for
a preview. After setup, use `uv run --no-sync bump rc --dry-run` to skip this initial sync.
The original `python scripts/release/version.py` entry point also works without installing
the command.

After validation, `bump` suggests a commit such as `UPD version 1.25.0rc5 -> 1.25.0rc6`.
In a terminal, press Enter to leave the changes uncommitted or type `y` to commit only
`pyproject.toml` and `uv.lock`. Other staged changes stay staged.

| Command | Commit behavior |
| --- | --- |
| `uv run bump rc` | Ask in a terminal. Skip the prompt in CI or with redirected input or output. |
| `uv run bump rc --commit` | Commit without prompting, including in CI. |
| `uv run bump rc --no-commit` | Leave the changes for manual review. |

If either file already has staged or unstaged changes, the default skips the offer.
`--commit` stops before the bump in that case. A dry run never commits. If either file
changes during confirmation or a Git hook rejects the commit, review the changes and
commit manually. Running another bump would advance the version again.

Create the Git tag and push manually. Python version `1.25.0rc6` corresponds to tag
`1.25.0-rc6`. Stable tags match the Python version exactly.

Signed packaging and the install and update tests use the `release-tools` dependency group
from the tagged commit. It combines the installation manager's runtime with the backend's
Alembic pin. CI runs `uv sync --locked --only-group release-tools` in a temporary image,
so Alembic stays out of the shipped installation manager.

## Architecture

DVT separates the public API, orchestration, execution, scheduling, and UI into focused services while keeping PostgreSQL as the authoritative task lifecycle store.

```mermaid
flowchart LR
    U[User] --> UI[Web UI]
    UI --> G[Gateway API]
    G --> DB[(PostgreSQL)]
    G --> O[Orchestrator]
    O --> V[(Valkey / Celery)]
    V --> W[Task Workers]
    W --> DB
    W --> V
    S[Project Scheduler] --> G
    G -. real-time events .-> UI
```

### Main components

- **Gateway** — FastAPI entrypoint for authentication, projects, graphs, execution APIs, OpenAPI, and WebSocket communication.
- **Orchestrator** — manages durable dispatch and worker lifecycle reconciliation.
- **Task Worker** — executes pipelines using the shared runtime and Node DSL.
- **Project Scheduler** — triggers scheduled project runs.
- **Installation Manager** — installation, updates, backups, and recovery through an independent web manager, a detached executor, and a durable operation journal.
- **migrate** — one-time service using the Gateway image to apply core migrations and prepare extensions before application services start.
- **UI** — visual node editor maintained in the [`Denvic-Tech/dvt-ui`](https://github.com/Denvic-Tech/dvt-ui) repository and pinned here as a Git submodule.
- **PostgreSQL** — authoritative storage for projects, graphs, tasks, schedules, and lifecycle state.
- **Valkey / Celery** — task transport, worker communication, and execution telemetry.

More implementation details are available in the **[Development Guide](docs/DEVELOPMENT.ru.md)**.

## Repository layout

```text
src/                 Core application and pipeline runtime
services/            Deployable backend services and UI submodule
core/                Shared infrastructure primitives
contracts/           gRPC / protobuf contracts
dvt_extension_api/   Public extension API
extensions/          Extension packages and runtime integrations
migrations/          Database migrations
docker/              Development and test Compose configuration
scripts/             Service, Docker, and maintenance helpers
tests/               Unit, integration, and end-to-end tests
docs/                Project documentation
```

## Extending DVT

DVT is built around extensibility at two levels:

1. **Nodes** — implement new ETL capabilities using the Node DSL in `src/nodes/`.
2. **Extensions** — integrate additional functionality through the documented DVT Extension Interfaces.

The DVT Core is licensed under AGPLv3. The repository also includes a **DVT Extension Exception** that permits qualifying extensions to use separate licenses when they interact with DVT Core exclusively through the documented extension interfaces. See [`COPYING`](COPYING) for the complete terms.

## Contributing

Contributions are welcome.

Before making changes:

1. Read the **[Development Guide](docs/DEVELOPMENT.ru.md)** for environment setup, architecture, and test workflows.
2. Keep changes focused and add tests for behavior you introduce or modify.
3. Run the relevant full unit and integration suites before opening a pull request.
4. Use the public GitHub repository as the source of truth for contributions.

Developer and coding-agent conventions are documented in [`AGENTS.md`](AGENTS.md).

## Related repositories

- **DVT Core:** [`Denvic-Tech/dvt`](https://github.com/Denvic-Tech/dvt)
- **DVT UI:** [`Denvic-Tech/dvt-ui`](https://github.com/Denvic-Tech/dvt-ui)

## License

DVT Core is licensed under the **GNU Affero General Public License v3.0 (AGPL-3.0-only)**.

See [`LICENSE`](LICENSE) for the full AGPLv3 text and [`COPYING`](COPYING) for the DVT licensing terms and Extension Exception.

---

<div align="center">

**DVT — visual pipelines, open infrastructure.**

</div>
