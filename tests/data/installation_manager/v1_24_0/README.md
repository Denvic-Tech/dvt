# Release 1.24.0 fixtures

Used by `tests/unit/services/installation_manager/test_v1_24_0_compat.py`. Everything here was
written by the code of release 1.24.0 (commit `ffeca3d`), except `README.md` and `produce.py`.

Produced with:

```sh
git archive ffeca3d | tar -x -C <tree>
unshare -r .venv/bin/python -I tests/data/installation_manager/v1_24_0/produce.py <tree> <out>
```

`produce.py` imports only the 1.24.0 tree. It fakes the Docker CLI, image and port checks,
the systemd unit, the start of the manager container and `safe_path` (the parents of a
temporary directory are not root-owned). Everything else is 1.24.0 code. It runs as uid 0 in a
user namespace, so the 1.24.0 root-owner checks pass. It writes host paths without the
temporary root (`/var/lib/dvt`, ...); the tests put them under their own root. A new run
changes UUIDs, timestamps and random tokens; the tests read these values from the files.

| Fixture | How it was made |
| --- | --- |
| `managed-http/host.json` | 1.24.0 `bootstrap --managed --contained` with a release catalog (`manager_http: true`), separate temporary and backup paths. |
| `managed-http/journal.sql` | `sqlite3` `iterdump` of the journal: 1.24.0 `candidate-init`, then 1.24.0 `OperationStore` writes: an install that succeeded, an update that was cancelled after a registry error, and an update to 1.24.1 at `applying`, which keeps the claim of its executor. The Russian log lines are 1.24.0's own progress messages. |
| `managed-http/artifacts/config/*` | `save_config` and `operator.json`, as the 1.24.0 operator admission writes them for each operation. |
| `wizard-setup/` | 1.24.0 `bootstrap --wizard-default` (the initial-setup manager: `wizard_temporary`, `public_urls`, `manager_origins`); the journal holds only the identity. |
| `wizard-installed/` | 1.24.0 `bootstrap --wizard-source` (the installed host after the setup hand-over, with `manager_origins` and `public_urls`), then `candidate-init` as the 1.24.0 `resume --contained` runs it; the journal holds the update to 1.24.1 at `applying`. |
| `tls/` | 1.24.0 non-managed bootstrap with an administrator's certificate, key and CA, and the containerd image store; the journal holds the update to 1.24.1 at `applying`. The TLS files are not kept; the tests make their own. |
| `launch.json` | The Docker calls of the 1.24.0 `launch()` for each host, action and existing executor container (none, stopped, running), with `docker info` and `container inspect` faked and the journal moved aside. |
| `operator_contract.py` | Verbatim `git show ffeca3d:core/operator_contract.py`: the models the 1.24.0 Gateway validates manager responses with. |
