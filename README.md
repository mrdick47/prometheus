# Prometheus

Prometheus is an offline "restart civilization" knowledge drive: a Kiwix library (Wikipedia,
Stack Exchange, Gutenberg, medical and survival collections as ZIM files), world OpenStreetMap
tiles, a vector search index over the library, and optional local AI (a RAG search API plus
tiered llamafile models). Plug the drive into a computer, start the library, and browse without
the internet.

This repository (<https://github.com/mrdick47/prometheus>) holds the scripts, indexer, configs and
docs. Large data (ZIMs, map tiles, model weights, vector indexes, ISOs) is never stored in git; it
lives on the drives. Every change goes through a pull request, and **every PR updates this README**
when it changes how something is used (see [CONTRIBUTING.md](CONTRIBUTING.md)).

Contents: [Quick start](#quick-start) · [Setup](#setup) · [Drives](#drives-j-and-i) ·
[Commands](#commands-torchps1) · [Indexes](#indexes) · [Cloning](#cloning-to-another-drive-cloneconf) ·
[Chains](#long-unattended-runs-chains) · [OCR](#ocr-for-scanned-pdfs) ·
[Kiwix web server](#kiwix-web-server-browse-the-library) · [Browsing and searching by hand](#browsing-and-searching-by-hand) ·
[Local AI](#local-ai-rag-and-llamafile) · [Deploying changes](#deploying-changes-to-poseidon) ·
[Troubleshooting](#troubleshooting) · [Reference](#reference)

## Quick start

On POSEIDON (Windows), from any PowerShell or cmd window:

```powershell
J:\scripts\torch help                     # every command, one screen
J:\scripts\torch kiwix start              # library web server -> http://127.0.0.1:8080/
J:\scripts\torch status                   # what is indexed, stale, running
J:\scripts\torch update all               # refresh indexes after ZIM updates (BelowNormal)
J:\scripts\torch clone -To I:\            # plan -> confirm -> copy indexes -> deep verify
J:\scripts\torch ai start                 # RAG search API -> http://127.0.0.1:8082/
J:\scripts\torch ai query "purify water with bleach"
J:\scripts\torch kiwix stop ; J:\scripts\torch ai stop
```

`torch` is `scripts\torch.cmd`, which runs `scripts\torch.ps1` with `-ExecutionPolicy Bypass`, so it
works even where script execution is blocked. `.\scripts\torch.ps1 <verb>` is the same thing. All
scripts find the drive root from their own location: run the copy on the drive you want to act on
(or pass `-Drive`).

**Double-click launchers (Windows).** On Windows, run Prometheus by double-clicking a `.bat` file
in File Explorer. Each launcher runs its PowerShell script with `-ExecutionPolicy Bypass`, so it
works from any drive letter and where script execution is blocked, and passes arguments through.
If the script exits with an error, the window shows the exit code and waits for a key (`pause`) so
it doesn't vanish; a clean exit (exit code 0) closes it.

*Drive root (day to day).* The repo root is the drive root, so these sit next to `library\` on the
drive, with a short plain-text `README.txt`:

| File | Does | Runs |
| --- | --- | --- |
| `Start Library.bat` | Start the library (Kiwix) -> http://127.0.0.1:8080/ | `scripts\torch.ps1 kiwix start` |
| `Stop Library.bat` | Stop the library | `scripts\torch.ps1 kiwix stop` |
| `Start AI.bat` | Start the AI chat (chat server, plus the llamafile model of the automatically chosen tier when double-clicked) and open the library chat page -> http://127.0.0.1:8082/ | `scripts\torch.ps1 ai start -Tier auto` |
| `Stop AI.bat` | Stop the AI chat server and the llamafile model (the library keeps running) | `scripts\torch.ps1 ai stop` |
| `Search.bat` | Search the indexes from a window (asks for the text when double-clicked) | `scripts\torch.ps1 query "<text>"` |
| `README.txt` | This short guide, in plain text | |

Each root launcher runs
`powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\torch.ps1" <verb> %*`, so every
script still lives in one copy, in `scripts\`.

*`scripts\` (supplemental).* Less frequent jobs have a `.bat` next to their `.ps1`:
`index.bat`, `clone-drive.bat`, `update.bat`, `start-auto.bat`, `install-schedule.bat` and
`uninstall-schedule.bat`; for `torch` itself, `torch.cmd`. Each runs
`powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0<name>.ps1" %*`. The daily actions
above are only in the drive root, not duplicated here (`torch seed` and `torch tools ...` are
`torch` verbs, so run them through `torch.cmd`). Running a `.ps1` directly, e.g.
`powershell -ExecutionPolicy Bypass -File .\scripts\update.ps1`, stays available as the advanced way.

*Cloning to another drive* (`torch clone -To I:\`, `index clone`, `clone-drive`, and a chain with
`-CloneTo`) always runs a separate **drive-files step** whenever a target drive is given. It runs
whatever the index clone's exit code is and even when no index is copied (an empty plan, or a
chain with nothing to copy); `--plan` still writes nothing. It copies, from the source drive to the
target drive:

- the drive-root launchers and `README.txt`;
- all of `scripts\` (including `lib\` and `prometheus_index`);
- the installed portable drive tools the launchers and `torch` use: `apps\python`,
  `apps\kiwix-tools`, `apps\tesseract`, `apps\7zip`.

It is incremental: a target file with the same SHA-256 is skipped, and every copied file is
verified by SHA-256. Nothing on the target is deleted. `apps\_offline` (the tools store, about
2 GB) is still carried and seeded by `torch clone` / chain `-SeedTarget` as before. ZIMs, models
(llamafile) and `config\` are not part of this step.

The front door was called `prom` (`prom.cmd` / `prom.ps1`) until 2026-11-30; it is now `torch`
with the same verbs and options, and a deploy removes the old names so only one front door exists.

## Setup

### Setup / seeding a drive

Everything Prometheus runs comes from the drive itself; nothing is installed on the PC (no
Program Files, no PATH, no registry). `torch seed` installs the pinned tools into `<drive>\apps\`
from the drive's offline store, with every file hash-checked:

| Tool | Version | Where | Used by |
| --- | --- | --- | --- |
| 7-Zip | 26.06 | `apps\7zip` | unpacking the Tesseract installer (never run) |
| Tesseract + `eng` data | 5.4.0.20240606 (UB Mannheim) | `apps\tesseract` | `torch ocr` |
| kiwix-tools (+ VC++ runtime DLLs) | 3.8.1 | `apps\kiwix-tools` | `torch kiwix` |
| Python (embeddable CPython) + every wheel | 3.10.11 | `apps\python` | every indexer / OCR / AI command |

```powershell
J:\scripts\torch tools fetch            # once, with internet: artifacts -> J:\apps\_offline (~2.0 GB)
J:\scripts\torch seed                   # offline: unpack, hash-check, install into J:\apps\
J:\scripts\torch tools status -Verify   # installed vs pinned; re-hashes the installed files
J:\scripts\torch seed -Drive I:\        # another drive, from its own apps\_offline
J:\scripts\torch tools carry -To I:\    # copy J:\apps\_offline to I: first (hash-checked)
```

* **Pinned:** `scripts\prometheus_index\tools-manifest.json` lists every artifact (URL, size,
  sha256) and every file each tool installs (sha256). It is generated by
  `devtools/make_tools_manifest.py`, never edited by hand. A copy goes to `apps\_offline\manifest.json`.
* **Offline store:** `apps\_offline\<tool>\` keeps the installers, archives and the wheelhouse
  (51 artifacts, about 2.0 GB: 2,024,922,137 bytes; 1.63 GB of it the seven CUDA runtime wheels and
  245 MB the `onnxruntime-gpu` wheel). `seed` never downloads; a missing or wrong file stops it with
  the exact name. Installed (file data), `apps\python` is about 2.9 GiB (2,978 MiB in ~5,060 files,
  most of it the CUDA runtime) and the installed tools together about 3.1 GiB; with `_offline`
  about 5.0 GiB. On exFAT the space used is much larger, see [disk use on exFAT](#drive-tools-disk-use-on-exfat).
* **onnxruntime is the GPU build** (`onnxruntime-gpu` 1.23.2) **with its CUDA 12 / cuDNN 9
  runtime**: the seven `nvidia-*-cu12` wheels at the exact versions in POSEIDON's `run\venv-index`
  (cublas 12.9.2.10, cuda-nvrtc 12.9.86, cuda-runtime 12.9.79, cudnn 9.28.1.4, cufft 11.4.1.4,
  curand 10.3.10.19, nvjitlink 12.9.86). The generator refuses a GPU pin without exactly that set,
  and `torch tools compare-venv` expects full parity with the venv (every pinned wheel, the CUDA
  wheels included). Seed and `torch tools update` unpack them into
  `apps\python\Lib\site-packages\nvidia\<lib>\bin`; `embed.py` adds only those folders (under
  the drive Python's own site-packages, never a venv or a PC path) with `os.add_dll_directory` and
  preloads them through onnxruntime. Only the NVIDIA driver (`nvcuda.dll`) comes from the PC; no
  CUDA toolkit is needed.
* **CPU fallback:** with no NVIDIA driver, `CUDA_VISIBLE_DEVICES=-1` (or empty), a CPU build of
  onnxruntime, a CUDA DLL that does not load or a CUDA provider that does not start, embedding runs
  on CPU (same model, fp32, same vectors) and logs one line:
  `embed: CUDA not used (<reason>); embedding on CPU`. `--device cuda` fails instead.
* **Nothing is run from an installer.** Tesseract's NSIS installer is unpacked with the drive's
  7-Zip (itself unpacked from the official 7-Zip archive by `7zr.exe`, a 32-bit exe that Windows
  x64 runs through WoW64) and only the 27 runtime files, `eng.traineddata` and the configs are kept.
  It needs no VC++ runtime (its DLL imports are all Windows system DLLs). kiwix-tools and the
  Python wheels (onnxruntime, libzim) need the VC++ 2015-2022 runtime; its DLLs (from Microsoft's
  `msvc-runtime` wheel) go next to them, so the PC's own redistributable does not matter.
* **Python:** the official embeddable CPython with `python310._pth` pointing at
  `Lib\site-packages` and the drive's `scripts\` (it ignores PYTHONPATH and the PC's Python).
  The wheels are unpacked by `torch seed` itself (hash-checked, no pip, no network).
* **Tool lookup is drive first** and never silently falls back: Python = `PROMETHEUS_PYTHON`, then
  `apps\python`, then `run\venv-index` or PATH **with a warning**; Tesseract = `tesseract_cmd` /
  `PROMETHEUS_TESSERACT` if set, then `apps\tesseract` (with `TESSDATA_PREFIX` set to its
  `tessdata`), then PATH / Program Files **with a warning**; kiwix = `apps\kiwix-tools`, then the
  legacy `apps\windows-x86_64` **with a warning**.
* **Clones carry the tools:** `torch clone -To I:\` copies `apps\_offline` to I: and seeds it
  there after the deep verify (`-NoTools` skips that); a chain does it with `-SeedTarget`. Both
  check first (`tools carry --to I:\ --check`): with no complete tools store on the source (or
  no room on the target) they refuse **before** any plan, copy or verify; run `torch tools fetch`,
  or clone with `-NoTools`.
* `seed` writes only under `<drive>\apps\` (never `config\`) and refuses to run while a job or
  server is running on that drive.

### Keeping tools updated

The drive only ever gets what the manifest in `scripts\` pins, so a tool changes in two steps:
a PR that moves the pin (regenerate `tools-manifest.json` with `devtools/make_tools_manifest.py`),
then `torch tools update` on the drive after that PR is deployed.

```powershell
torch tools update --check          # pinned vs newest upstream (Python, Tesseract, kiwix, 7-Zip, wheels)
torch tools update --plan           # what would change, MB to download, OCR'd articles that go stale
torch tools update                  # the same plan, then y/N, then fetch, stage, verify, swap
torch tools update tesseract -Yes   # one tool, no prompt
torch tools rollback tesseract      # swap apps\tesseract and apps\tesseract.prev back (and again)
```

* **Staged and atomic:** a tool is built in `apps\_staging\<tool>` from hash-checked artifacts,
  every pinned file is checked, then the folder is swapped in by rename. The replaced copy is kept
  as `apps\<tool>.prev` for `rollback`, but only when it verifies: a copy that is damaged, modified or was
  not installed by `seed` is moved to `apps\<tool>.damaged` instead (one slot, an older `.damaged` is
  deleted) and the verified `.prev` stays, so `rollback` always has a good copy to return to. Nothing is deleted before the swap has worked:
  with `apps\<tool>` missing, a lone `.prev` is left alone, and an older `.prev`/`.damaged` is
  renamed aside, kept until the new copy verifies (put back on the slot if a rename fails, or if the new copy does not verify), and deleted only after that. If the swapped-in copy fails its tree-digest check, the
  swap is reverted at once (the previous copy is current again, and the older slot copy is put back). `rollback` never leaves
  `apps\<tool>` missing: if a rename fails (a locked exe) the current copy goes back, and a `.prev`
  that no longer verifies is not swapped in. `torch tools` runs from a separate copy of the pinned
  Python (`apps\_runner`), so it can swap `apps\python` too.
* **Refuses while busy:** any running index/OCR/clone job, chain, kiwix-serve, RAG server or
  llamafile on the drive (PID files, job files, index locks) stops `update`, `rollback` and `seed`.
* **Before/after table:** every apply prints tool, version and manifest id before and after.
* **Network and partial files (psp2i lessons):** `tools fetch` checks first that the download hosts
  are reachable (one connect per host), uses a 20 s socket timeout so Ctrl+C is never stuck behind
  one long read, retries a failed download up to 4 times (5, 10, 20 s apart), and gives up at once
  on a 404/403/410 (a gone URL is never retried). An artifact it gives up on is named at the end
  and the others are kept; run `fetch` again to retry only the missing ones. A download goes to
  `<file>.part` and is renamed only after the size and sha256 match; stale `.part` files from an
  interrupted run are deleted at the start of the next `fetch`, except a `.part` still being
  written (mtime within the last 60 seconds), so a concurrent `torch clone` or a second fetch
  keeps its in-flight file. A local write error (disk full, a permission on the `.part`) is not
  retried. The models download (`torch fetch-model`) follows the same rules, including retrying
  an incomplete HTTP body (`IncompleteRead`), and no longer trusts a `tokenizer.json` that does
  not parse.
* **"Installed" means the files are there:** besides the record file, `seed`, `update` and
  `tools status` check that the exe and every pinned file exist at the size recorded at install
  time (a stat, no hashing). A deleted or cut-short file shows as `damaged` / `modified` and
  `seed` reinstalls it (the bad copy is kept as `.damaged`, the verified `.prev` is left alone; delete
  `apps\<tool>.damaged` when you no longer need it; `torch tools status` lists it in a `damaged` column); `tools status -Verify` still re-hashes
  everything.
* **Windows 260-character paths:** an archive or wheel whose longest path would pass 259
  characters is refused **before** anything is written, and one within 30 characters of the limit
  warns. Run Prometheus from the drive root (`J:\`), not from a deep folder; `torch` warns when the
  drive folder is longer than 40 characters.
* **OCR staleness:** an OCR'd article's engine ID includes the Tesseract version and the sha256 of
  its language data (`...-eng-t5.4.0.20240606-d<12 hex>`). Only a change of that ID makes OCR'd
  articles stale (the next `torch ocr` redoes them, in place); `--plan` and the y/N prompt say how
  many before anything changes. Updating Python, kiwix or 7-Zip never touches OCR. A Python
  update can change index content only through the extractor's packages:
  `torch tools compare-venv` shows the pinned versions next to `run\venv-index`'s.

### Windows host (POSEIDON is the reference)

Until a drive is seeded (above), the indexer runs from a venv; `torch` warns when it does.

1. **Python 3.10+** (POSEIDON: 3.10.11) and a venv on the drive:
   ```powershell
   cd J:\
   py -3.10 -m venv run\venv-index
   run\venv-index\Scripts\pip install -r scripts\prometheus_index\requirements.txt
   J:\scripts\torch fetch-model             # embedding model into models\embed\ (needs network once)
   ```
   On a CUDA host install `onnxruntime-gpu` and the CUDA 12 / cuDNN 9 runtime wheels (the versions
   `scripts\prometheus_index\tools-manifest.json` pins) instead of `onnxruntime`; `torch status`
   and the logs show the device used. A seeded drive needs none of this (see drive tools).
2. **OCR (optional, for scanned PDFs):** see [OCR](#ocr-for-scanned-pdfs).
3. **Kiwix tools:** `torch seed` installs them into `apps\kiwix-tools\`. Older drives:
   `apps\kiwix-tools_win-x86_64-3.8.1.zip` ships on the drive and `torch kiwix start` unpacks it
   into `apps\windows-x86_64\` the first time (with a warning to seed).
4. **Local LLM (optional):** put a `.llamafile` (or a GGUF plus the llamafile runtime in `apps\`)
   in `models\low|mid|high\`. Nothing downloads a model for you.

The venv is part of the drive (`J:\run\venv-index`). Do not change it outside an approved deploy.

### Linux and macOS

```bash
python3 -m venv run/venv-index
run/venv-index/bin/pip install -r scripts/prometheus_index/requirements.txt
scripts/index fetch-model
chmod +x scripts/*            # git does not keep executable bits
```

`scripts/index`, `scripts/start-library.sh`, `scripts/start-ai.sh`, `scripts/stop.sh` and
`scripts/update` are the POSIX equivalents. `torch.ps1` also runs under PowerShell 7 (`pwsh`), which
is how its tests run on Linux.

## Drives (J: and I:)

| Drive | Role | What lives there |
| --- | --- | --- |
| `J:\` (POSEIDON internal, ~5.5 TiB) | **Build drive.** All indexing, rebuilds and OCR run here, at BelowNormal priority. | All ZIMs (`library\`), all indexes (`index\`), scripts, venv, models, logs (`run\`). |
| `I:\` (PRO-1TB T3 SSD) | **Grab-and-go clone.** Receives finished indexes from J:; nothing is built on I:. | A subset of ZIMs and the matching indexes, chosen by `J:\config\clone.conf`. |

Rules of thumb:

- Build and verify on J:, then clone to I:. Never index directly on I:.
- I: is **standalone** (`layout=standalone`): an index is copied only when its ZIM is already on
  I:, so I: works on its own. **Shared** (`layout=shared`, both drives carry a matching
  `prometheus-drive.json`) lets one drive hold indexes for content on the other; use it only for
  a drive set that always travels together.
- The clone **budget** is I: free space minus `headroom_gb` (25 GiB) unless `budget_gb` is set.
  When the budget runs out, sources earlier in `sources=` win.
- A clone from J: gives I: the same `scripts\`, drive-root launchers, `README.txt` and installed
  portable tools (drive-files step above), so I: runs on its own on any PC. I: has no `config\`
  of its own unless it is copied separately; without it the defaults apply.

Layout of a drive: `library\` ZIMs · `index\<source>\` vector index (state.db + seg-*.vec/.rec) ·
`models\embed|low|mid|high` · `apps\` portable kiwix/llamafile · `maps\` world OSM tiles + viewer ·
`iso\` · `custom-additions\` · `scripts\` · `config\` · `run\` (logs, PIDs, job files, venv). See
[docs/LAYOUT.md](docs/LAYOUT.md).

## Commands (`torch.ps1`)

| Command | What it does |
| --- | --- |
| `torch status` / `torch jobs` | Index table (state, size, articles, chunks) / running, paused, interrupted jobs with ETA |
| `torch build\|update\|rebuild <src...\|all>` | Build new, refresh changed, or rebuild from scratch (old index stays live until the swap) |
| `torch verify <src...\|all> [--deep] [--drive I:\]` | Integrity check; `--deep` re-hashes every segment |
| `torch pause\|resume\|cancel <src\|all> [--discard]` | Control a running build/update/clone/ocr from another window |
| `torch query "text" [-k 5]` | Search the indexes from the console (one-off; loads the model each time) |
| `torch ocr --plan` / `torch ocr <src\|all> [--no-defer]` | OCR scanned PDFs (see [OCR](#ocr-for-scanned-pdfs)) |
| `torch clone -To I:\ [-Yes] [-NoVerify] [-NoTools] [src...]` | Plan, confirm, copy, deep-verify the target, then carry and seed the drive tools |
| `torch seed [-Drive I:\]` | Install the pinned drive tools offline from `apps\_offline` (see [seeding](#setup--seeding-a-drive)) |
| `torch tools status\|fetch\|update\|rollback\|carry\|compare-venv` | Drive tools: state, download, update (`--check`, `--plan`), rollback (see [updates](#keeping-tools-updated)) |
| `torch chain start\|status\|stop\|help` | Long unattended runs (see [Chains](#long-unattended-runs-chains)) |
| `torch kiwix start\|stop\|status [-Drive J:\|I:\] [-Port 8080] [-Lan]` | The library web server |
| `torch kiwix firewall add\|remove\|status` | The one LAN rule: TCP 8080, Private, LocalSubnet (see [LAN access](#lan-access)) |
| `torch ai start\|stop\|status\|query\|serve` | RAG search API on 8082 (+ llamafile with `-Tier`) |
| `torch models fetch\|verify` | Pinned AI model files in [`scripts/models.manifest`](scripts/models.manifest): download the missing ones (online, hash-checked), or Get-FileHash every present one (see [models/README.md](models/README.md)) |
| `torch remove <src> [--yes]`, `torch fetch-model` | Delete one index; download the embedding model |

Every index verb takes the same arguments as `scripts\index.ps1` (and `python -m prometheus_index`);
long jobs default to `--priority low` (BelowNormal on Windows, nice 19 elsewhere). Exit codes:
0 ok, 1 a source failed, 2 usage/unavailable, 3 cancelled, 130 interrupted (Ctrl+C / pause).

## Indexes

```powershell
torch status                                   # what needs work
torch build mdwiki_en_all                      # new source
torch update all                               # after a ZIM update: only changed articles re-embed
torch rebuild wikivoyage_en_all_maxi           # from scratch, swapped in when finished
torch verify all --deep                        # J: integrity
torch verify all --drive I:\ --deep            # J: and I:
torch pause all ; torch resume all              # from a second window
torch cancel wikipedia_en_all_maxi --discard   # stop and drop partial work
```

States in `torch status`: `up to date`, `stale` (ZIM changed: `update`), `cap-stale` (built with an
older per-article cap: `update`), `model-mismatch` / extractor change (`rebuild`), `building`,
`failed`, `orphaned`, `none`. Builds are checkpointed: a crash, power cut or Ctrl+C resumes where it
stopped. Details: [docs/INDEX.md](docs/INDEX.md). Logs: `run\logs\index\<time>-<cmd>.log`.

## Cloning to another drive (`clone.conf`)

`config\clone.conf` on the **target** drive is read first, then the source drive's (I: has none, so
`J:\config\clone.conf` is the I: preset):

```ini
[clone]
sources=wikipedia_en_medicine_maxi, medlineplus.gov_en_all, armypubs_en_all, ...   # priority order; * wildcards
layout=standalone        # standalone | shared | auto
budget_gb=0              # 0 = target free space minus headroom_gb
headroom_gb=25
```

```powershell
torch clone -To I:\                 # shows the plan (copy / up-to-date / skip + why), asks y/N,
                                   # copies, then runs: torch verify all --drive I:\ --deep
torch clone -To I:\ -Yes armypubs_en_all     # one source, no prompt
J:\scripts\index.ps1 clone --to I:\ --plan --json   # raw plan (what the chain gate reads)
```

`config/clone.conf` in this repo is the deployed `J:\config\clone.conf` (I: preset: 38 sources,
`layout=standalone`, `budget_gb=0`, `headroom_gb=25`) plus the five Phase 2 sources at the end of
`sources=`: `mdwiki_en_all`, `wiktionary_en_all_nopic`, `wikipedia_en_all_maxi`,
`stackoverflow.com_en_all`, `survivorlibrary.com_en_all` (their ZIMs are already on I:; until a
source has a J: index the clone skips it). `gutenberg_en_all` stays on J: only (its 206 GiB ZIM is
not on I:). Deploys never copy `config\`: the drive file changes in its own approved step
([Changing a drive's clone.conf](#changing-a-drives-cloneconf)). One-off overrides:
`index.ps1 clone --headroom-gb N --layout X` (not via `torch clone`).

**Chat history and memory (`chat_data=` in `clone.conf`).** `skip` (default, also when the key is
missing): `data\chat` is per-drive and never copied. `copy-missing`: copy chats and `memory.json`
the target lacks; never overwrite, never delete. See [Chat history and memory](#chat-history-and-memory).

**Models (`models=` in `clone.conf`).** After the index clone, the clone copies models from the
source `models\` in a separate step. `models=smallest` (the default, also when the key is
missing) picks the single smallest model on the source: an embedding model directory
`models\embed\<name>\`, a `.llamafile` or a `.gguf` in `models\low|mid|high\`. It also copies what
Start AI needs to load it: the whole embedding-model directory (`embed.json`, `model.onnx`,
`tokenizer.json`, needed by RAG search, which `Start AI.bat` starts), an `mmproj` next to a
`.gguf`, and, for a `.gguf` with no `.llamafile`, the llamafile runtime in `apps\`. `models=none`
copies no models. A comma-separated list of file names or paths under `models\` (for example
`models=low\tiny.llamafile, embed\bge-small-en-v1.5`) overrides the default. A tier folder
name in that list (`models=low,mid,high`) means every model in `models\<tier>\`, and `models=all`
copies every model on the source (the embedding models and all tier models). The model counts
toward the clone budget after the planned indexes; if it does not fit, the clone logs a warning
and skips it, and the clone's exit code does not change. Every model file is checked by SHA-256,
and a target that already has an identical copy is skipped. `--plan` shows the model and writes
nothing. A `models=` key does not change the deployed `J:\config\clone.conf` until its own
approved config change.

Copies are checksummed and resumable; re-run the same command after an interruption. A changed
index (new extractor, cap, chunks, bytes or errors) is re-copied. ZIMs are copied only with
`--with-content`. A source not listed in `sources=` is never cloned.

## Long unattended runs (chains)

`torch chain start` runs a whole job detached at BelowNormal (it keeps going after you close the
window) and writes `J:\run\chains\<name>-<time>\status.json`, `chain.log`, `command.txt`:

```powershell
# nightly-style: update, check, copy only what changed, verify I:
torch chain start -Name upd -Update all -CloneTo I:\ -ExpectCopy *
# a targeted fix with an exact copy gate and a known error allowance
torch chain start -Update zimgit-post-disaster_en -AllowErrors zimgit-post-disaster_en=1 `
                 -CloneTo I:\ -ExpectCopy zimgit-post-disaster_en
torch chain start -SelfTest -Update all -CloneTo I:\ -ExpectCopy *   # read-only dry run
torch chain status          # newest chain: state, step, last log lines
torch chain stop            # STOP file: stops before the next step (then: torch pause all)
torch chain help            # all options (-Build -Rebuild -Ocr -NoDefer -NoVerify -HeadroomGB -StartAt ...)
```

**Deferred sources (`-NoDefer`).** `defer_ocr` in `config\index.conf` (Survivor Library) keeps
`all` runs from starting a multi-day build or OCR pass. A chain that names a deferred source in
`-Build`, `-Rebuild`, `-Update` or `-Ocr` refuses to start (exit 2) unless `-NoDefer` is given;
with it, every one of those steps runs with `--no-defer`. Once a deferred source has an index,
verify, status, query, the RAG server and the clone treat it like any other index (no flag
needed); only build, update, rebuild and ocr still need `--no-defer`.

**Phase 2 (the five new sources, prepared, not run).** After the [clone.conf
change](#changing-a-drives-cloneconf) is on J: (the plan gate stops on sources clone.conf does
not list):

```powershell
torch chain start -Name phase2 -NoDefer `
  -Build mdwiki_en_all,wiktionary_en_all_nopic,wikipedia_en_all_maxi,stackoverflow.com_en_all,survivorlibrary.com_en_all `
  -Ocr survivorlibrary.com_en_all -CloneTo I:\ -SeedTarget
```

Step 1 builds the five in one `index build` (smallest ZIM first: mdwiki, wiktionary,
stackoverflow, wikipedia, survivorlibrary), step 4 OCRs Survivor Library's scanned PDFs, then the
usual meta check, deep verify, plan gate (copies limited to the five), clone and target verify.
`torch pause all` / `torch resume all` pause the long steps; OCR resumes per page. A new source
with extraction errors (likely for Survivor's PDFs) stops the chain at step 5 by design: read
`chain.log`, then resume with `-StartAt 5 -AllowErrors survivorlibrary.com_en_all=N` and the same
options. Rough time on POSEIDON: 7-14 days, most of it Survivor OCR (see the PR #17 estimate).

Space on I: (exFAT, 256 KiB clusters; 274.6 GiB free on 2026-11-30): the five new indexes
50.1-65.6 GiB (about 57.6 mid; their few hundred files add under 0.2 GiB of cluster slack) plus
the drive tools from `-SeedTarget` at **6.3 GiB on disk** (`_offline` 1.9 GiB + installed 4.4 GiB,
see [disk use on exFAT](#drive-tools-disk-use-on-exfat)): 56.4-71.9 GiB, leaving about 203-218 GiB
free, well above the 25 GiB headroom. The plan gate counts only the index copies; `tools carry`
checks the tools store's own space before it copies.

Steps: 0 nothing else running → 1 build → 2 rebuild → 3 update → 4 OCR → 5 meta check (errors,
run state; `-AllowErrors src=N`) → 6 deep verify on J: → 7 **plan gate** (copies must be inside
`-ExpectCopy`, default = the sources this chain touched; no ZIM copies; fits in free space minus
`-HeadroomGB`) → 8 clone → 9 deep verify of the target. Any failed gate stops the chain with the
reason in `status.json`; resume with the same options plus `-StartAt N`.

**Two separate headroom settings.** `headroom_gb` in `clone.conf` (25) is the clone's own reserve:
the plan's budget is target free space minus it, so the clone never plans past it. The chain's
`-HeadroomGB` (default 25) is a separate, second check the chain gate applies to the same plan
(planned bytes must fit in free space minus `-HeadroomGB`). Both must pass, so the larger one wins
in practice; `-HeadroomGB` never changes `clone.conf`, and lowering it does not lower the clone's
reserve.

## Drive tools disk use on exFAT

exFAT gives every file and every directory at least one cluster, so many small files cost far more
than their size: J: has 2 MiB clusters, I: 256 KiB. Figures for the pinned set (onnxruntime-gpu +
CUDA wheels), computed from file counts and sizes: J:\apps as seeded on 2026-11-30 (its
`apps\python` counts include the `__pycache__` files runs have written), with the CPU onnxruntime
wheel's files replaced by the GPU wheel's and the seven CUDA wheels' files added; each file and
directory rounded up to a cluster.

| `apps\` | files | dirs | data | on J: (2 MiB) | on I: (256 KiB) |
| --- | ---: | ---: | ---: | ---: | ---: |
| `_offline` (store + manifest) | 52 | 5 | 1,931 MiB | 2,012 MiB | 1,940 MiB |
| `python` | 5,064 | 586 | 2,978 MiB | 14,148 MiB | 4,312 MiB |
| `tesseract` | 56 | 3 | 120 MiB | 224 MiB | 131 MiB |
| `kiwix-tools` | 12 | 1 | 44 MiB | 62 MiB | 45 MiB |
| `7zip` | 4 | 1 | 2 MiB | 10 MiB | 4 MiB |
| `_runner` (J: only) | 35 | 1 | 16 MiB | 80 MiB | - |
| **total** | | | **5.0 GiB** | **16.2 GiB** | **6.3 GiB** |

On J: a `torch tools update` also keeps the replaced copy as `apps\python.prev` (for
`torch tools rollback`): about 10.7 GiB on disk for the CPU-onnxruntime build seeded on 2026-11-30.

## OCR for scanned PDFs

Some PDFs inside ZIMs are scans with no text layer (armypubs, cd3wd, the Knots PDFs in
zimgit-post-disaster, most of Survivor Library). `torch ocr` renders those pages with pypdfium2,
runs Tesseract, and adds the text to the existing index. Only those articles change; nothing is
rebuilt, and the OCR text is cached in `run\ocr-cache\` so later rebuilds reuse it.

Install: `torch seed` (see [seeding](#setup--seeding-a-drive)) puts Tesseract 5.4.0.20240606
with `eng.traineddata` in `apps\tesseract\` and pytesseract, pypdfium2 and Pillow in the drive's
Python; nothing goes into Program Files. On a host still running from `run\venv-index`:
`run\venv-index\Scripts\python.exe -m pip install --require-hashes -r scripts\prometheus_index\requirements-ocr.txt`
(pytesseract 0.3.13, pypdfium2 5.15.2, Pillow 12.3.0 and their dependency packaging 26.4, each
pinned with sha256 hashes). `torch ocr --plan` prints the engine ID it would use; a Tesseract from
PATH or Program Files is used only with a warning.

```powershell
torch ocr --plan                              # which PDFs, how many pages, per source
torch ocr all                                 # every candidate (Survivor Library stays deferred)
torch ocr survivorlibrary.com_en_all --no-defer
torch pause all ; torch resume all             # resumable per page
```

Settings in `config\index.conf`: `ocr_dpi=300`, `ocr_lang=eng`, `ocr_workers=0` (= half the cores),
`ocr_page_timeout=180` (seconds one page may take; Tesseract is killed after that, `0` = no limit),
`defer_ocr=`. A page that times out is a page error and a warning with the path and page number,
but no blank page is cached, so `torch ocr` again retries it and the article stays unfinished; a
page that times out a second time is accepted blank and the article is reported `partial`
(`partial_pages` in its cache file); `ocr_partial_exit=0` makes a run whose only problem is
partial articles exit 0 instead of 1 (default `1`; unfinished articles always exit 1). The first
Ctrl+C prints `stopping after this page; Ctrl+C again to stop now`. Throughput measured on the box: ~0.6-0.8 s per page per core (simple pages); dense
book pages are slower. Details: [docs/INDEX.md](docs/INDEX.md#ocr-for-scanned-pdfs-bac-258).

## Kiwix web server (browse the library)

```powershell
torch kiwix start                    # J: library -> http://127.0.0.1:8080/
torch kiwix start -Drive I:\ -Port 8083     # the I: library at the same time -> http://127.0.0.1:8083/
torch kiwix status [-Drive I:\]
torch kiwix stop   [-Drive I:\]
torch kiwix start -Lan               # also reachable from other computers (see below)
```

What it does: unpacks `apps\kiwix-tools_win-x86_64-*.zip` into `apps\windows-x86_64\` if needed,
writes `run\kiwix\library.xml` listing every `library\*.zim` on that drive (rebuilt only when the
set of ZIMs changes; kiwix-serve reloads it live), and runs kiwix-serve hidden with
`--monitorLibrary`. PID: `<drive>\run\kiwix-serve.pid`; logs: `<drive>\run\logs\kiwix-serve.log*`.
The server is started detached at BelowNormal through `Win32_Process.Create` (as `torch chain
start` is), so `kiwix start` returns as soon as the server answers, even when its output is piped
or captured (`torch kiwix start | more`, a scheduled task, a remote shell). The PID file holds the
kiwix-serve PID itself, so `stop` and `status` act on the server. `ai start` works the same way
(`run\rag.pid`, `run\logs\rag.log`, `rag-console.log*`).
Ports: 8080 library (default), 8081 llamafile, **8082 RAG (reserved)**; use 8083+ for a second
library.

### LAN access

Only the Kiwix library is ever offered to other computers, and only on purpose:

* `torch kiwix start` listens on 127.0.0.1. `torch kiwix start -Lan` listens on every IPv4
  interface; other PCs then open `http://<POSEIDON's IP>:8080/` (find it with `ipconfig`).
* Windows also needs one inbound firewall rule. `torch kiwix firewall` manages exactly that rule,
  named `Prometheus Kiwix 8080`: inbound, allow, **TCP 8080 only, Private profile only, remote
  addresses LocalSubnet only** (POSEIDON's network "BaconNet" is a Private profile).

```powershell
torch kiwix firewall status     # absent / present and correct / differs (what), + network profiles
torch kiwix firewall add        # create it (elevated); already correct = nothing changes
torch kiwix firewall remove     # delete it (elevated); already gone = nothing changes
```

  `add` and `remove` are idempotent and need an elevated PowerShell. Without one they change
  nothing and print the exact command to run, e.g.
  `Start-Process powershell.exe -Verb RunAs -ArgumentList '-NoProfile -ExecutionPolicy Bypass -NoExit -File "J:\scripts\torch.ps1" kiwix firewall add'`
  (plus the equivalent `New-NetFirewallRule ...` line for a window that is already elevated). A
  rule with that name but other settings (another port, profile or address range, disabled, or a
  duplicate) is reported by `status` and replaced by `add`. Exit codes: status 0 correct /
  1 absent / 3 differs; add/remove 0 done or nothing to do / 1 needs elevation; 2 = not Windows.
* The rule covers 8080 only. `-Lan -Port 8083` says so: other PCs cannot reach a second library.
* **The AI stays on this PC.** The RAG API (8082) binds 127.0.0.1 only: `prometheus_index.rag`
  refuses any non-loopback `--host`, and `torch ai start` / `ai serve` pass `--host 127.0.0.1`.
  `torch ai start -Tier` starts llamafile (8081) on 127.0.0.1 as well. No firewall rule is ever
  made for 8081 or 8082.
* Without the rule Windows may show an "allow access" prompt the first time kiwix-serve listens
  on the LAN; until someone allows it, only this PC can connect.
* Older launchers still work: `scripts\start-library.ps1` / `stop.ps1` (they serve the ZIMs
  directly and bind per `config\prometheus.conf`, default `0.0.0.0`; they do not use torch's
  loopback rules).

## Browsing and searching by hand

- **In a browser** (with `torch kiwix start`): <http://127.0.0.1:8080/> lists every book with
  filters by language and category. Inside a book, the top bar has a search box: titles are
  suggested as you type, and Enter runs a full-text search of that book. Direct URLs:
  - an article: `http://127.0.0.1:8080/content/<zim name without .zim>/<path>`,
    e.g. `/content/wikipedia_en_all_maxi_2026-08/A/Water_purification`;
  - full-text search: `http://127.0.0.1:8080/search?books.name=<zim name>&pattern=water+filter`
    (repeat `books.name=` to search several books in one go).
  Full-text search needs the ZIM's built-in full-text index; Kiwix-published ZIMs have one.
- **Kiwix Desktop** (no server needed): unzip `apps\kiwix-desktop_windows_x64_2.5.1.zip` anywhere
  (e.g. `C:\Tools\kiwix-desktop`; on Linux use the `.appimage`), run `kiwix-desktop.exe`, then
  *Open file* for one ZIM, or set *Settings → Monitor directory* to `J:\library` (or
  `I:\library`) to list them all. It has the same title and full-text search. Kiwix Desktop
  2.4/2.5 can fail to open or save PDFs inside ZIMs; use the browser + `torch kiwix start` for those.
- **One ZIM without the rest:** `apps\windows-x86_64\kiwix-serve.exe --port 8090 J:\library\<file>.zim`
  (after `torch kiwix start` has unpacked the tools once), or open it in Kiwix Desktop.
- **PDFs and other media** live *inside* the ZIMs (Survivor Library, armypubs, cd3wd,
  zimgit-* collections). Browse to them in Kiwix (the PDF opens in the browser's viewer and can be
  saved). `torch query "text"` / `torch ai query "text"` print the source and article path of each
  hit, and the AI output includes a ready `http://127.0.0.1:8080/content/...` link.
- **Outside the ZIMs:** `maps\` (world OSM tiles and the offline viewer, see [docs/LAYOUT.md](docs/LAYOUT.md)),
  `iso\` (offline installers), `custom-additions\` (plain files: open in Explorer),
  `docs\EMERGENCY.md` and `docs\QUICKSTART.md` (printable instructions).

## Local AI (RAG and llamafile)

```powershell
torch ai start                       # library chat page + JSON API on http://127.0.0.1:8082/ (J: indexes)
torch ai start -Drive I:\          # also search I: sources that J: lacks (same source: J: copy wins)
torch ai status
torch ai query "how to set a broken leg" -K 5 -Source wikipedia_en_medicine_maxi,armypubs_en_all
torch ai start -Tier mid             # also start a llamafile model if one is on the drive
torch ai stop
torch ai serve                       # run the RAG server in this window (debugging)
```

**Library chat page:** open `http://127.0.0.1:8082/` in a browser (the drive-root `Start AI.bat`
opens it). It is a dark-by-default Material 3 style chat page (light theme via the toggle) served by
`scripts/prometheus_index/rag.py` from `scripts/prometheus_index/chat_page.html`: ask a question,
see the answer with clickable Kiwix source links, and ask follow-ups (the last few turns are sent
along). While the llamafile model is loading the page says "AI model is still starting…", and when no
model is running it says "No AI model found"; in both cases it shows library search results instead.
`Start AI.bat` with no arguments runs `ai start -Tier auto`; with arguments they are passed through
(`Start AI.bat -Tier mid`). `torch ai start -Tier` also starts the model when the chat server is
already running.

**Thinking toggle:** the **Thinking** switch under the chat box (off by default, remembered by
the browser) asks the model to reason step by step first: the page sends `"think": true` and
`rag.py` passes `chat_template_kwargs {"enable_thinking": true}` to llamafile. The reasoning comes
from llamafile's `reasoning_content` when it sends one, otherwise from the `<think>...</think>`
text in the reply (`scripts/prometheus_index/thinking.py` captures it and handles a reply with no
opening tag, an unclosed block and an empty block; what counts as the answer is decided by the
shared `strip_thinking` in `rag.py`). A reasoning-only reply is still a 502 error when thinking is
off; with the Thinking switch on it is shown with its thinking and a "No answer" note instead.
When the page does not send `think`, the server's `Rag.enable_thinking` setting (default false)
applies. It is shown per answer in a collapsed **Show thinking** disclosure (no disclosure when there is no reasoning) and, as the Qwen model card
asks, it is never sent back to the model with later questions. All model text is shown as plain
text (escaped, never run as HTML).

### Chat history and memory

Both stay on the drive the chat server runs from, in `data\chat\` (`CHAT_DATA_DIR` in
`config\prometheus.conf`; the default is used when the key is missing). Nothing leaves the
computer and the API only answers on 127.0.0.1.

- **Chats:** every answered question is saved to `data\chat\history\<chat id>.json` (question,
  answer, thinking and sources). The **Chats** button lists saved chats, opens one (you can keep
  asking in it) and deletes one; **New chat** starts over.
- **Don't save this chat:** a per-chat switch next to Thinking (off by default, not remembered for
  the next chat). While it is on, the page sends `"save": false` and the server writes nothing for
  that chat; turns saved before it was switched on stay on the drive until the chat is deleted.
- **Memory:** the **Memory** button shows facts about you (add, edit, delete). They go into the
  model's instructions in every chat, oldest first, up to `CHAT_MEMORY_MAX_CHARS` characters
  (1500; the list stops before the first fact that does not fit; 0 = none). The model may
  suggest a fact (a `REMEMBER:` line, which the page shows as **Remember this?** with **Save to
  memory** and **Dismiss**); nothing is saved until you click Save. `CHAT_MEMORY_PROPOSALS=0`
  turns suggestions off.
- Every write is atomic (temp file in the same folder, fsync, rename). A `memory.json` that cannot
  be read is kept as `memory.json.corrupt-<time>` instead of being overwritten.
- **Per drive, by choice:** J: and I: each keep their own history and memory. Deploys never copy
  `data\` (the deploy guard refuses it), and `torch clone` skips it, so a clone never overwrites or
  deletes the target's chats or memory. To carry chats to a new drive, set
  `chat_data=copy-missing` in `clone.conf`: it copies only chats and a `memory.json` that the
  target does not have yet, and never overwrites or deletes (default `chat_data=skip`).

**AI tiers (low, mid, high):** `-Tier auto` picks the highest tier that fits this computer:
`high` for an NVIDIA GPU with at least 12 GiB VRAM (POSEIDON's 16 GiB), `mid` for a 6-8 GiB NVIDIA
GPU or a strong CPU (at least 12 logical processors) with at least 32 GiB RAM, otherwise `low`
(CPU-only laptops). If the chosen tier's folder `models\<tier>\` has no model, or its model exits
before it becomes healthy, the launcher tries the next lower tier, one at a time (high, then mid,
then low). A model that is still loading is left alone. An explicit `-Tier low|mid|high` starts from
that tier. The chosen tier and the reason are written to `run\ai-tier.json` and shown by `/health`
(`tier`, `tier_reason`) and in the chat page's model status. Thresholds can be changed with
`HIGH_MIN_VRAM_GB`, `MID_MIN_VRAM_GB`, `MID_CPU_MIN_RAM_GB` and `MID_CPU_MIN_THREADS` in
`config\prometheus.conf`. This is separate from the `start-auto` hardware tiers (BAC-147).
The model files are pinned (file name, source repo, size, sha256) in `scripts/models.manifest`; see
[models/README.md](models/README.md). `Stop AI.bat` (and `torch ai stop`) delete `run\ai-tier.json`.
The chat server asks the model not to think (`chat_template_kwargs.enable_thinking=false`), removes any
`<think>` reasoning from answers and history, answers only `localhost`/`127.0.0.1`/`[::1]` Host headers,
and `POST /ask` needs `Content-Type: application/json`.

HTTP API (JSON): `/health` (`llm_state` is `up`, `loading` or `missing`; `tier` and `tier_reason`
come from `run\ai-tier.json`), `/sources`,
`/query?q=TEXT&k=5&source=a,b` (top chunks with score,
source, title, path, snippet and a Kiwix link), `/ask?q=TEXT` or `POST /ask` with JSON
`{"q": TEXT, "history": [...], "think": false, "save": true, "chat_id": null}` (retrieves, then asks the local
LLM on 8081 to answer with citations; returns 503 when no model runs; the answer carries
`thinking`, `memory_proposals` and, when `"save": true`, the saved chat's id), `/chats`,
`/chats/<id>` (GET, DELETE) and `/memory`, `/memory/<id>` (GET, POST, PUT, DELETE). All requests
need a `localhost`/`127.0.0.1`/`[::1]` Host, POST and PUT need `Content-Type: application/json`,
and a write from another site's Origin is refused. Example:
`Invoke-RestMethod "http://127.0.0.1:8082/query?q=boil+water&k=3&source=zimgit-water_en"`.

**Speed:** search is a brute-force scan of the int8 vectors. On POSEIDON a query over all 50 J:
indexes (33.7 M chunks) took about 7.5 minutes for the first query, so pass `-Source`/`&source=` with a few relevant
indexes for interactive use. Fast whole-library search needs an approximate-nearest-neighbour
index (follow-up work). llamafile tiers: low ~3B (8 GB RAM), mid ~8B (16 GB), high 14-32B (32 GB +
GPU); `scripts\start-auto.ps1` picks one from RAM/GPU. The library never depends on the AI.

## Deploying changes to POSEIDON

Changes reach `J:\scripts` only through a merged PR and an approved deploy. **The deploy set is
`scripts\` plus exactly six drive-root files, by name: `Start Library.bat`, `Stop Library.bat`,
`Start AI.bat`, `Stop AI.bat`, `Search.bat` and `README.txt`.** Those six use the same deploy steps as
`scripts\` (backup, SHA-256 check against the git blob, log). `config\` (clone.conf, index.conf, host.conf, prometheus.conf) is never
copied by a deploy, so the drive's own settings (for example `J:\config\clone.conf` with
`layout=standalone`, `headroom_gb=25` and its source list) are never overwritten.

1. Merge on GitHub; note the merge SHA.
2. List the files to copy, and the files the PR renamed away or deleted, and check both lists:
   `python -m prometheus_index.deployguard files <path>...` refuses anything outside `scripts/` and those six root files
   (the same rule covers removals: a deploy never deletes outside `J:\scripts`).
3. Back up all of `J:\scripts` to `J:\run\deploy-backup-<date>-pre-<sha>\` and hash-check the copy.
4. Copy the files from that exact commit (zip or blobs), then **hash-check** each deployed file
   against the git blob (SHA-256 of the file = SHA-256 of `git show <sha>:<path>`). Then delete
   the renamed-away or deleted files from `J:\scripts`, so an old name cannot keep working.
4a. Missing config files: run `python -m prometheus_index.deployguard ensure-config <drive root>`
   (`--plan` lists only). It creates each of `config\prometheus.conf`, `clone.conf`, `host.conf`,
   `index.conf` and `sources.conf` that the drive lacks from the repo default in
   `scripts\defaults\`, logs each created file, and never overwrites an existing one (see
   [Missing files are generated](#missing-files-are-generated)).
5. Venv changes (new pip pins, e.g. `requirements-ocr.txt`) and drive tools (`torch tools fetch`,
   `torch seed` / `torch tools update`, which write only under `apps\`) only when the deploy plan
   lists them.
6. Smoke test: `torch status`, `torch jobs`, `torch verify <one source>`, `torch help`,
   `torch kiwix status`.
7. Roll back by copying the backup folder over `J:\scripts` and deleting the files the deploy added.

### Missing files are generated

Richard, 2026-12-08: "If there are ever any missing files, they should be generated new." When a
config file the launchers or tools read is missing on a drive, it is created fresh and the
creation is logged. It is never a silent fallback, and an existing file is never overwritten, so
a drive's own settings stay. The repo default is kept in `scripts\defaults\` (the same content
as the repo's `config\`; a test keeps the two equal).

- **Deploy:** after copying `scripts\`, run `python -m prometheus_index.deployguard ensure-config <drive root>`.
  It prints one line per missing file and a summary with counts per outcome (`created`,
  `already present`, `kept existing`, `skipped`, `no default`); under `--plan` the lines say
  `would create` and nothing is written.
- **Start scripts:** `Initialize-Prometheus` (PowerShell) and `prometheus_init` (shell) restore
  missing files before reading `prometheus.conf`, so `Start AI.bat`, `torch ai start` and the other
  launchers no longer stop with "config not found". The shell start scripts call
  `deployguard ensure-config`; without Python they use a hard link (`ln`) from a `mktemp` temp
  file, which also fails when the target exists. The creation lines are written after the log
  file is set, so they are in `run\logs\prometheus.log` too. Before this, a missing
  `prometheus.conf` also crashed the logger under StrictMode (`$script:PROMETHEUS_LOG_FILE` not
  set yet); logging now falls back to the console.
- **Clone:** after the drive-files step, each config file the target lacks is created. It is
  seeded from the **source drive's own `config\<name>`** when the source has one, and from the
  repo default in `scripts\defaults\` otherwise; the log says which one was used. So a clone
  target gets the source drive's `clone.conf` (for example I:, a copy of J:'s plus `models=all`)
  rather than the repo default. `clone --plan` lists the configs it would create.
- **Clone exit code:** when the clone skipped a missing config on the target (no no-overwrite
  placement was available), it logs a WARN naming those files and exits 1, even if the indexes
  were copied. The copied indexes stay. A config with no default anywhere (the source drive has
  no `scripts\defaults\` and no config of its own) is logged as a WARN only and does not change
  the exit code.
- **Shell start scripts and Python:** `deployguard ensure-config` exits 3 when a file was
  skipped or has no default, and python exits 1 when it cannot load the module. The shell
  start scripts treat only 0 and 3 as "ensure-config ran"; on any other exit code they
  create the missing configs with hard links (`ln`) instead.
- **Never overwrite:** each new file is written to a uniquely named temp file and then placed
  only if the target is still absent: a hard link (`os.link`), or, on file systems without hard
  links (exFAT), `os.rename` on Windows (which fails when the target exists) or
  `renameat2(RENAME_NOREPLACE)` on Linux. When neither is available the file is skipped and
  logged. The PowerShell start scripts use `[IO.File]::Move` without overwrite. The temp file is
  removed on every path.

### GPU offload for llamafile

llamafile 0.10.7's docs (`docs/support.md`) say owners of NVIDIA and AMD cards need `-ngl 999` to
enable maximum offloading, Apple Metal offloads by default, and llamafile silently falls back to
the CPU when no GPU backend can be set up. `LLAMAFILE_ARGS` stays `--server`; the
start scripts add `-ngl 999` themselves:

- `LLAMAFILE_GPU_OFFLOAD=auto` (default): add `-ngl 999` when this computer has a GPU llamafile
  can use (an NVIDIA GPU found by nvidia-smi or the Windows display registry, or a discrete
  AMD/Radeon/NVIDIA or Intel Arc GPU, or an Apple Silicon GPU). CPU-only hosts get no `-ngl` and
  start as before.
- `always`: always add `-ngl 999`. `never`: never add it.
- If `LLAMAFILE_ARGS` already sets `-ngl`, `--gpu-layers`, `--n-gpu-layers`, `--gpu` or `--cpu`,
  in any form (`-ngl 0` and `--gpu=disabled` included), nothing is added, even with `always`. The llamafile start line in `prometheus.log` says whether GPU offload was added.

### llamafile arguments (LLAMAFILE_ARGS)

The pinned llamafile 0.10.7 (source tag 0.10.7, `llamafile/args.cpp`) accepts `--server`, which
selects server mode, but does not know `--nobrowser`: it exits with
`error: invalid argument: --nobrowser`. The repo default is now `LLAMAFILE_ARGS=--server`
(`config/prometheus.conf` and `scripts/defaults/prometheus.conf`).

A drive config written earlier can still say `LLAMAFILE_ARGS=--server --nobrowser`. The
PowerShell and shell launchers drop `--nobrowser` (also `--nobrowser=...`) from LLAMAFILE_ARGS
before starting llamafile and log `WARN LLAMAFILE_ARGS: dropping --nobrowser, ...`, so those
drives keep working without a config change.

When a tier's model fails to start, the tier-fallback message ("high tier failed to load ... fell
back to mid") and the final tier state include the first non-empty line of
`run\logs\llamafile.log.err` (the model's stderr on Windows), or of `llamafile.log` when there
is no `.err` file (the shell launchers merge stderr into the log), for example
`high tier failed to load (llamafile: error: invalid argument: --nobrowser), fell back to mid`.

### llamafile health wait by tier

The start scripts wait for llamafile's `/v1/models` to answer. The wait is tier-aware:

| Tier | Default wait |
|------|--------------|
| high | 180 s |
| mid  | 45 s |
| low  | 45 s |

45 s was too short for the high tier (9B Q5) on POSEIDON's RTX 4070 Ti SUPER. Override with
`LLAMAFILE_HEALTH_TIMEOUT` (every tier) or `LLAMAFILE_HEALTH_TIMEOUT_HIGH`, `_MID`, `_LOW` in
`config\prometheus.conf`. `HEALTH_TIMEOUT_SEC` still applies to kiwix-serve and the RAG server.
The wait ends early when the llamafile process exits; then the next lower tier is tried. A model
that is still loading when the wait ends is left running, and `run\ai-tier.json` says
"model still loading".

`/health` refreshes that reason: when `llm_state` is `up` and `tier_reason` still says
"model still loading", it reports "model ready (finished loading after the start script's health
wait)" and rewrites `run\ai-tier.json` the same way.

llamafile 0.10.7 on Windows writes its output to `run\logs\llamafile.log.err`, and
`llamafile.log` stays empty. The tier-fallback messages read the first non-empty line of
`llamafile.log.err` first, and fall back to `llamafile.log` only when `.err` is missing or empty.

### Changing a drive's clone.conf

A drive config change is a separate, approved step, never part of a deploy. For
`J:\config\clone.conf` (for example the five Phase 2 sources in the repo's `config/clone.conf`):

1. Back it up: `Copy-Item J:\config\clone.conf J:\run\clone.conf.bak-<date>` and note its sha256
   (`Get-FileHash`). The deployed file as of 2026-11-30 is sha256 `8775f75a...fda31`.
2. Check the new file against the drive's, from `J:\scripts` with the drive's Python
   (`J:\apps\python\python.exe`, or `J:\run\venv-index\Scripts\python.exe` until `torch seed`
   has run): `python -m prometheus_index.deployguard clone-conf J:\config\clone.conf <new file>`.
   It exits 0 only when the new file is not weaker: it **accepts added (or reordered) sources**
   and **refuses** a removed source, a lower `headroom_gb`, a different `layout`, or a higher
   (or newly non-zero) `budget_gb`, printing each reason.
3. Copy the checked file over `J:\config\clone.conf`, compare its sha256 with the file you
   checked, and look at `J:\scripts\index.ps1 clone --to I:\ --plan` (a plan copies nothing).
4. Roll back by copying the backup over it.

The repo's `config/clone.conf` is the deployed preset plus the Phase 2 sources; tests keep it at
`layout=standalone`, `budget_gb=0`, `headroom_gb=25` and check that deployguard accepts it
against a byte-exact copy of the deployed file (`tests/index/fixtures/`).

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| "running scripts is disabled" | Use `J:\scripts\torch ...` (the .cmd) or `powershell -ExecutionPolicy Bypass -File J:\scripts\torch.ps1 ...` |
| `torch kiwix start`: port already serving | Something else is on 8080: `torch kiwix status`, `Get-NetTCPConnection -LocalPort 8080`; or use `-Port 8083` |
| Library list is missing a new ZIM | It refreshes on the next `torch kiwix start`; or `torch kiwix stop; torch kiwix start` |
| `kiwix start` warns "could not add ... skipped" or about non-ASCII names | `library.xml` is only marked current when every ZIM was added, so it is rebuilt on the next start until the problem is fixed. Give ZIM files plain ASCII names: `kiwix-manage` reads its arguments in the ANSI code page |
| `case-collision` in a plan or in `torch status` | J: and I: (NTFS/exFAT) ignore case, so `Alpha_en_...zim` and `alpha_en_...zim`, or index folders `Alpha_en` and `alpha_en`, are one file/folder there. The later source is skipped and a clone refuses to copy over a name that differs only by case; rename one of them first |
| Non-ASCII characters in a log line | Console output and pipes use a legacy code page on Windows. A character it cannot hold is written as a `\uXXXX` escape instead of stopping the run; the log files under `run\logs` are UTF-8 and show it correctly |
| Other PCs cannot open the library | `torch kiwix start -Lan`, `torch kiwix firewall status` (then `add`, elevated), use POSEIDON's IP, same subnet, Private network |
| `index: ... busy` / locked | Another job holds the source: `torch jobs`; wait, `torch pause`, or `torch cancel` |
| State `stale` / `cap-stale` | `torch update <src>` |
| State `model-mismatch` | Built with another model or extractor: `torch rebuild <src>` |
| `errors=N` after a build | Look in the run log (`run\logs\index\`) for the entry; known-bad PDFs can be allowed per chain with `-AllowErrors src=N` |
| verify: `self-retrieval failed for x/y sampled chunks` | Re-run `torch verify <src> --deep`; if it repeats, `torch update <src>`; chains can accept it with `-AllowSelfRetrievalMiss` |
| Chain stopped | `torch chain status` shows why (gate, exit code, STOP); fix, then rerun with `-StartAt N` |
| Clone plan wants unexpected copies | Something changed on J: since the last clone; check `torch status`, then use `-ExpectCopy` deliberately |
| `ocr`: engine unavailable (exit 2) | Tesseract or the OCR pip packages are missing; see [OCR](#ocr-for-scanned-pdfs) |
| RAG query very slow | Restrict with `-Source a,b`; see [Speed](#local-ai-rag-and-llamafile) |
| `ai start` fails | `run\logs\rag.log` and `rag-console.log.err`; `torch ai serve` shows errors live |
| Ctrl+C does not stop an index, OCR or clone run at once | The first Ctrl+C (or Ctrl+Break) asks for a clean stop at the next checkpoint; a **second** one ends the run without waiting for a Tesseract call that is stuck (finished pages are already on disk, every write is atomic, rerun resumes; the page that was running is simply redone). A stuck `tesseract.exe` child can outlive the stop; end it in Task Manager if it stays (a Windows job object to kill it automatically is planned). Under `cmd`, a batch file answers Ctrl+C with "Terminate batch job (Y/N)?": answer `Y`, or use `torch.ps1` / `torch.cmd` through PowerShell. `torch kiwix stop`, `torch ai stop` and the stop scripts now end the whole process tree (`taskkill /T /F`, run first while the parent is still alive, then the PID itself); `scripts/update` releases its lock and exits on Ctrl+C or a stop request |
| Disk space | `torch clone` plans against free space minus headroom; J: needs room for a `.rebuild` copy during `rebuild` |

## Reference

- [docs/INDEX.md](docs/INDEX.md) indexer internals, clone details, OCR · [docs/UPDATE.md](docs/UPDATE.md)
  self-updater and schedules · [docs/LAYOUT.md](docs/LAYOUT.md) · [docs/EMERGENCY.md](docs/EMERGENCY.md) ·
  [docs/QUICKSTART.md](docs/QUICKSTART.md) · [tests/README.md](tests/README.md).
- Older launchers (still supported): `start-library.ps1|.sh`, `start-ai.ps1|.sh <low|mid|high>`,
  `start-auto.ps1|.sh`, `stop.ps1|.sh`, `clone-drive(.ps1)`, `index(.ps1)`, `update(.ps1)`,
  `install-schedule(.ps1)`; on Windows they have double-click `.bat` launchers in the drive root
  (daily use) or beside them in `scripts\` (see Quick start).
  Raw commands if no script runs:
  `apps\windows-x86_64\kiwix-serve.exe --port 8080 J:\library\*.zim` (Linux:
  `./apps/linux-x86_64/kiwix-serve --port 8080 library/*.zim`), and
  `models\mid\<model>.llamafile --server --host 127.0.0.1 --port 8081`.
- Self-updater: `scripts\update.ps1` / `scripts/update [--dry-run]`, schedule with
  `install-schedule`; one host at a time via `run\update.lock\`.
- Tracking: Linear project [Prometheus](https://linear.app/bacon-lab/project/prometheus-ecc96b9a459b)
  (Bacon Lab). No license file has been chosen yet.
