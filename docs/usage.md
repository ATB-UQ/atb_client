# Usage guide

## API keys and configuration

Create a key on your ATB account page (*Manage Account → API keys*), or with an existing key
via `atb keys create`. The client resolves a key in this order:

1. the `api_key=` argument,
2. the `ATB_API_KEY` environment variable,
3. a profile in `~/.config/atb/config.toml` (`ATB_CONFIG` overrides the path):

```toml
[profiles.default]
api_key = "atb_ab12cd34_..."

[profiles.staging]
api_key = "atb_..."
base_url = "https://staging.example.org/api/v1"
timeout = 60
```

Select a profile with `ATBClient(profile="staging")`, `ATB_PROFILE=staging`, or
`atb --profile staging`. `ATB_API_URL` overrides the base URL (default
`https://atb.uq.edu.au/api/v1`). The key is never accepted on the command line, and the
client refuses to send it over plain `http://` to anything but localhost. Keep the config
file private (`chmod 600`).

## Search and get

```python
mol = atb.molecules.get(21)
hits = atb.molecules.search(common_name="pterostilbene", limit=20)  # Page[Molecule]
for m in atb.molecules.search(formula="C6H6").all():                # walks every page
    print(m.molid, m.common_name)
```

A molid merged into another as a duplicate is redirected by the server (`301`) and followed,
so `atb.molecules.get(20)` may return molecule 21.

## Submit and wait

```python
from atb_client import DuplicateMolecule

try:
    mol = atb.molecules.submit(
        open("lig.pdb").read(), format="pdb", netcharge=0, public=True, client_reference="LIG-042"
    )
except DuplicateMolecule as dup:
    mol = dup.molecule  # the normal path on a re-run: adopt the existing entry

mol = mol.wait(timeout=6 * 3600)
```

`DuplicateMolecule.molecule` fetches the existing entry lazily, with one extra `GET`. `wait()`
polls `/status` (no quota cost), backing off from 15 s to 5 minutes, and returns on `finished`
or `capped`. It raises `MoleculeFailed` or `MoleculeRejected` on those terminal stages, and
`Timeout` if `timeout` elapses first.

Submit a batch from an SDF:

```python
batch = atb.molecules.submit_batch(
    sdf=open("ligands.sdf").read(), netcharge_field="charge", public=False, reference_field="_Name"
)
for molid, status in atb.molecules.wait_all(batch.molids, timeout=24 * 3600):
    print(molid, status.stage)
```

## Reading what exists

```python
from atb_client import ATBClient

atb = ATBClient()
mine = atb.me.molecules(is_finished=False)          # GET /molecules?owner=me
for m in atb.molecules.search(q="stilbene", fields=["formula", "common_name"]).all():
    print(m.molid, m.formula)                       # a partial match costs 10 units, not 1

files = atb.files.list(21)                          # FileList: .topology_hash, .forcefield
print([f.name for f in files.cached])               # what can be downloaded right now
old = atb.molecules.topologies(21)                  # every stored version, newest first
print(atb.molecules.qm(21, level=2).levels)         # energies in kJ/mol
print(atb.molecules.validation(21).emin_vac.rmsd_nm)
print(atb.molecules.solvation(21).results)          # TI free energies, kJ/mol
record = atb.molecules.parameters(21, hash=old.items[0].hash)   # the bonded-assignment record
family = atb.molecules.tautomers(21)

print(atb.forcefields.list().default_forcefield)
atb.forcefields.mtb("54A7", format="gxx", path="54A7.mtb")
for motif in atb.parameters.motifs(kind="bond", limit=50):
    print(motif.key_hex, motif.value_median)
print(atb.statistics.get().indicators)
print(atb.structures.rmsd(molids=[21, 22]).rmsd)    # nm, after optimal alignment
print(atb.me.get().scopes, atb.me.usage().daily_remaining)
```

Timestamps are timezone-aware UTC `datetime`s. A molid that was merged into another as a
duplicate is redirected by the server (`301`) and followed, so `atb.molecules.get(20)` may
return molecule 21; the key is sent on only while the redirect stays on the same host.

## Molecule stages

`mol.status.stage` is one of `queued`, `qm0`, `qm1`, `qm2` (in progress) or `finished`,
`capped`, `failed`, `rejected` (terminal). `capped` is a real end state, not "still running":
the molecule reached the highest QM level its size allows (for anything over ~50 atoms that is
qm0) and has its topology. `wait()` returns on `finished` and `capped` and raises on the other
two.

## Downloads and bundles

```python
mol.files.download("itp_aa", "lig.itp", timeout=300)   # hides the 202/job dance
atb.bundles.download(molids=[21, 22], names=["itp_aa", "pdb_aa_opt"], into="ligs/")
atb.forcefields.ifp("54A7", format="gxx", path="54A7.ifp")
atb.forcefields.ifp("54A7", format="gxx", version=2, path="54A7_v2.ifp")   # one version of the set
```

Once the server serves the ATB parameter library (the bonded cutover), each force field is a
versioned parameter set: `forcefields.list()` gives its `parameter_set`, `versions` and
`head_version`, `ifp(..., version=N)` fetches that version (default the newest), and GXX is the
only IFP format and the default. `format="g96"` and `rules=True` then raise `atb_client.Retired`
(410). Until then the server's default format is G96 and `version=` raises `NotFound`; passing
`format="gxx"` explicitly works against both.

File names follow one vocabulary: `<format>_<atoms>[_<geometry>]` — `itp_aa`, `mtb_ua`,
`pdb_aa_opt`, `pdb_ua_unopt`, `g96_aa_opt`, `top_aa`, `lgf`, plus `qm0_log`, `qm1_log`,
`qm2_log`, `qm_data`, `emin_vac`, `emin_vac_ref`. `mol.files.list()` shows what exists for the
current topology, with each name's v0.1 alias. Pin a version with `hash=`; a version no
longer stored raises `TopologyVersionGone`. QM logs, `qm_data` and `atb_log` are restricted
to partner and admin accounts and service keys.

## Jobs and `?wait`

Anything that may be slow is a job (D8): the server answers `202 Accepted` and the client
polls `GET /jobs/{id}` until it ends. Most calls hide this — `download()`, `submit()`,
`structures.search()` — and only return once the job is done, up to their own `timeout`. Call
a job-backed method with `wait=False` to get the pending `Job` back immediately instead, and
resolve it later:

```python
job = atb.structures.search(structure=open("lig.pdb").read(), wait=False)
result = job.result(timeout=600)  # blocks for this job specifically
```

Polling a job or a molecule's `/status` costs no quota.

## Rotamer searches and conformers

A rotamer job searches a molecule's conformations (GFN2-xTB) and submits the lowest minima
to the ATB. Any `read` key can follow one; requesting one is an admin call.

```python
page = atb.rotamer_jobs.list(compound_id=7)         # page.total > 0: it has had a job
job = atb.rotamer_jobs.get(page.items[0].id)        # minima, their outcomes, coverage, advice
job = atb.rotamer_jobs.wait(job.id, until="complete", timeout=24 * 3600)
                                                    # RotamerJobFailed if failed or cancelled
for c in atb.compounds.conformers(7, max_relative_energy=25.0).all():
    print(c.molid, c.relative_energy)               # kJ/mol from the lowest; unscored last
near = atb.molecules.conformations(21, max_relative_energy=25.0)   # molid order, filtered

# retry-safe submission: the same key and structure never submits twice
pending = atb.molecules.submit(pdb, netcharge=0, idempotency_key="run-42-lig-7", wait=False)
```

`submit(wait=False)` returns the pending `Job` when the server answers `202` (poll it with
`atb.jobs.get` / `atb.jobs.wait`); `idempotency_key` is sent as the `Idempotency-Key` header, a
retry with the same body is answered from the original job, and the same key with another
body raises `IdempotencyKeyReused`.

## Rate limits and retries

Transient failures — `429`, `502`, `503`, `504`, and connection errors — are retried with
exponential backoff and jitter, up to `max_attempts` (default 5), honouring `Retry-After`
when the server sends one. A `Retry-After` longer than `max_retry_after` (default 60 s — a
daily limit resetting at midnight, say) is not slept on: `RateLimited` is raised at once with
`.retry_after` set, so the caller can decide. Tune both on the client:

```python
atb = ATBClient(max_attempts=8, max_retry_after=120)
```

A method that takes its own `timeout=` (`download()`, `submit()`, `wait()`, ...) keeps its retries
inside it: a retry that could not start before the timeout is not made, and the error it would have
retried is raised. The last attempt may run up to 10 s past the timeout, so that an answer the
server sends at the deadline is not lost. The limit is on waiting for the server: a download that
keeps delivering data is not cut off. The client's own `timeout=` (`ATBClient(timeout=...)`) is
different: it limits each connect, read and write of one attempt.

`atb.me.usage()` returns today's weighted request count and limits, at no quota cost.

## Async

`AsyncATBClient` has the same surface, every call a coroutine; iterators become async
iterators and `DuplicateMolecule.molecule` is awaitable:

```python
import asyncio
from atb_client import AsyncATBClient

async def main(molids):
    async with AsyncATBClient() as atb:
        mols = await asyncio.gather(*(atb.molecules.get(m) for m in molids))
        return await asyncio.gather(*(m.wait(timeout=86400) for m in mols))
```

Both clients come from one generator-based implementation (see `atb_client._base`), so they
cannot drift apart.
