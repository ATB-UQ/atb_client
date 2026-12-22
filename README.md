# atb-client

Full documentation: <https://atb-uq.github.io/atb_client/>.

Python client and command-line tool for the [Automated Topology Builder](https://atb.uq.edu.au)
(ATB) API v1: submit a structure, wait for its topology, download it in the format your
simulation engine wants, and search what already exists — from a script, with one API key.

- one package, sync and async (`ATBClient`, `AsyncATBClient`), Python 3.10+
- dependencies: `httpx` and `pydantic` 2 only
- retries with backoff on rate limits and transient server errors, honouring `Retry-After`
- typed exceptions carrying the server's problem body
- an `atb` CLI whose exit codes a workflow engine can branch on

> **Status: 0.1.0.dev0, the current ATB client**, used in production by the pipeline drivers; not
> yet on PyPI (install from GitHub). The API v1 server (`website/website/api_v1/`, live since
> 2026-09-24) serves everything this client wraps. `pipeline.*` and `admin.*` need a service or
> admin key.

## The three ATB client libraries

| Package (import name) | Talks to | Status |
|---|---|---|
| `atb_client` | API **v1** (`/api/v1`, keyed, JSON, typed) | **Current.** New code goes here; `atb_client.legacy.API` is an `atb_api`-compatible shim on v1 |
| `atb_api_public` (`atb_api`) | API **v0.1** (token in the `X-ATB-API-Token` header; YAML/JSON/pickle) | **Public legacy**, what users `pip install`; frozen except for fixes the platform needs |
| `API_client` (`API_client`) | API **v0.1** | **Internal fork** of `atb_api` with extra namespaces and the internal-token header; only tests and one `atb_graph_helpers` script still import it |

All three install side by side.

## Install

```bash
pip install "git+https://github.com/ATB-UQ/atb_client"
```

## Quick start

Create a key on your ATB account page (*Manage Account → API keys*), put it in `ATB_API_KEY` (or a
profile in `~/.config/atb/config.toml`), then:

```python
from atb_client import ATBClient, DuplicateMolecule

atb = ATBClient()
try:
    mol = atb.molecules.submit(open("lig.pdb").read(), format="pdb", netcharge=0, public=True)
except DuplicateMolecule as dup:       # the normal path on a re-run: adopt the existing entry
    mol = dup.molecule
mol = mol.wait(timeout=6 * 3600)       # returns on finished/capped
mol.files.download("itp_aa", "lig.itp")
```

```bash
atb get 21
atb download 21 itp_aa pdb_aa_opt -o lig/
```

## Documentation

<https://atb-uq.github.io/atb_client/> (sources in [`docs/`](docs/)):
[usage](docs/usage.md) (keys, search, submission, downloads, stages, conformers, retries, async),
[CLI](docs/cli.md), [errors](docs/errors.md), [HPC and exit codes](docs/hpc.md),
[admin](docs/admin.md), [migrating from `atb_api`](docs/migrating.md).

## Development

```bash
pip install -e ".[dev]"
python -m pytest -q                     # respx-mocked; no network
ATB_LIVE_TESTS=1 ATB_API_KEY=... python -m pytest -q -m live   # read-only smoke test
ruff check src tests && ruff format --check src tests
scripts/generate_models.sh tests/data/openapi.json               # regenerate models
```

### The server's schema and the models

`tests/data/openapi.json` is the server's OpenAPI document, checked in.
`src/atb_client/generated/models.py` is generated from it by `scripts/generate_models.sh`
with `datamodel-code-generator==0.26.5` (the last release that can target Python 3.9;
`uvx --from "datamodel-code-generator[http]==0.26.5" datamodel-codegen` works if you would
rather not install it). CI regenerates it and fails on any difference, and — once v1 is
deployed — diffs against the live `/api/v1/openapi.json`.

The models the client returns are hand-written (`atb_client.models`), not the generated classes:
only identity fields are required (projections, older clients), timestamps are aware UTC
`datetime`s, and `stage`/`state` stay plain strings so a new server stage does not break an older
client. `tests/test_contract.py` holds the two together.

To refresh the schema from a server checkout (no server needs to run):

```bash
cd website && python -c "import json; from website.api_v1.app import create_app; \
    print(json.dumps(create_app('public', redis_client=object()).openapi(), indent=2))" \
    > ../atb_client/tests/data/openapi.json
cd ../atb_client && scripts/generate_models.sh tests/data/openapi.json && python -m pytest -q
```

Always the `public` app: the internal one adds only the root routes, which the client never
calls.

Releases are cut by pushing a `v<version>` tag matching `src/atb_client/_version.py`; GitHub
Actions builds and publishes to PyPI by trusted publishing.

## Licence

GPL-3.0-or-later. See [LICENSE](LICENSE).
