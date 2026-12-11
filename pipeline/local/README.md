# Local runs

Sources that refuse GitHub's runners are collected from a home connection and
published from here. Everything else runs in `.github/workflows/`.

| Script | Source | Why local | Publishes |
|---|---|---|---|
| `auctions.ps1` | dgts.moj.gov.vn (national auction portal) | Connect timeout from Actions runners (2026-12-11); answers a home connection | `data/bds/auctions.json` |

## Setup (once per machine)

The script moves its checkout to `origin/master` on every run, so give it a
checkout of its own rather than the one you work in:

```powershell
git -C D:\CODE\WEB\leonhub_bds worktree add --detach D:\CODE\WEB\leonhub_local origin/master
pip install -r D:\CODE\WEB\leonhub_local\requirements.txt
```

Its warehouse (`warehouse/leonhub.duckdb`, gitignored) is separate from the
Actions cache: the auction history lives on this machine. Copy an existing one
in to keep what was already collected.

A first run with `-Since 01/01/2026` backfills; later runs take the last 30
days and skip notices already stored. Schedule it daily with Task Scheduler
(06:30 local is after the portal's overnight updates):

```powershell
schtasks /Create /TN "LeonHub_DauGia" /SC DAILY /ST 06:30 /F /TR "powershell -NoProfile -ExecutionPolicy Bypass -File D:\CODE\WEB\leonhub_local\pipeline\local\auctions.ps1"
```

The log is `warehouse/local-auctions.log` in that checkout.
