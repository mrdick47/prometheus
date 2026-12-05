# Prometheus indexer (BAC-150, BAC-188, BAC-189)

One checkpointed vector index per source, built on any host, resumable after
a crash, a power cut, an unplugged drive or Ctrl-C. Phase 4 runs the first full
build on POSEIDON's GPU; later updates re-embed only what changed.

```
scripts/index build|update|rebuild|verify|status <source|all>      (Linux/macOS)
scripts\index.ps1 build|update|rebuild|verify|status <source|all>  (Windows)
```

| Command | What it does |
| --- | --- |
| `index build <source\|all>` | Build from scratch. `all` means every eligible source with no finished index. Resumes a partial build. |
| `index update <source\|all>` | Incremental. Unchanged ZIM = instant no-op. Changed ZIM = only new/changed articles are embedded, deleted ones are dropped. |
| `index rebuild <source\|all>` | Rebuild into `index/.<source>.rebuild/` and swap it in only when finished. A failed or interrupted rebuild leaves the old index working and resumes next run. |
| `index verify <source\|all> [--deep] [--samples N]` | Per index: sqlite check, segment sizes (and `--deep` SHA-256), orphan/missing files, ZIM still matches (sampled article hashes), self-retrieval through the offsets. Reports `corrupt`, `stale`, `cap-stale`, `model-mismatch`, `building`, `missing`, `orphaned`. Exit 1 only for corrupt/failed indexes. |
| `index status` | Table: source, drive, state (`none`, `up to date`, `stale`, `cap-stale`, `building`, `failed`, `model-mismatch`, `orphaned`), size, model, quantization, build date, articles, chunks. |
| `index query "text" [-k 5]` | Search all indexes on connected drives; prints source, title, article path and byte offsets, and the text read back from the ZIM. |
| `index remove <source> [--yes]` | Delete one source's index (asks first). |
| `index pause\|resume\|cancel <source> [--discard]` | Control a running job from another shell (see below). |
| `index jobs` | Running, paused, interrupted jobs with progress and ETA. |
| `index clone --to <drive> [--plan]` | Copy finished indexes from this drive to another drive without re-embedding (see "Cloning to another drive"). |
| `index fetch-model` | Download the default embedding model into `models/embed/` (network; verified by SHA-256). Normal operation is offline. |

Common options: `--drive PATH` (repeatable, or `PROMETHEUS_DRIVES`) adds
other drives, `--device auto|cpu|cuda`, `--max-source-gb N` (skip bigger ZIMs,
they stay queued), `--priority low|normal` (low is the default: `build`,
`update`, `rebuild`, `verify` and `clone` run at BelowNormal on Windows and
nice 19 elsewhere, log the priority applied, and warn if it could not be set),
`--allow-unverified` (tests only).

## Full build versus incremental update

* First time on a drive: `scripts/index build all` (add `--max-source-gb 5` to do
  the small sources first; run again later without the cap and finished ones
  are skipped). Do this on a GPU host.
* After a ZIM is replaced by the updater: `scripts/index update <source>`. An
  article is re-embedded only when the SHA-256 of its ZIM content changed.
* Per-article chunk cap (BAC-252): an article is indexed up to
  `extract.MAX_CHUNKS_PER_ARTICLE` = 32768 chunks (about 39 MB of text, a safety limit
  above the longest real article). The cap is recorded in each index (`max_chunks`
  meta; indexes from before BAC-252 have none and count as 256). When an index was
  built at a smaller cap and some articles filled it, `status`/`verify` show
  `cap-stale` with the number of truncated articles. `scripts/index update <source>`
  on the same ZIM then does a **targeted re-embed**: it reads only those articles by
  path, re-embeds them at the new cap and leaves every other article untouched (no
  full scan, no rebuild). Each checkpoint is one transaction; re-embedded articles move
  to a new generation so a crashed or paused run resumes with only what is left; the
  new cap is recorded by the final transaction. Until then `index clone` treats the
  index as incomplete. A full-scan `update` (new ZIM) or `rebuild` lifts the cap too.
* New embedding model, new chunking/extractor version or quantization change:
  `status` shows `model-mismatch`; run `scripts/index rebuild all`.

## What is stored (and not)

Per source, on **the same drive as the source ZIM** (a shared-layout clone, see below, can also place a copy on another drive): `<drive>/index/<source>/`.

* `state.db`: sqlite (rollback journal, `synchronous=FULL`): meta, segment
  table with SHA-256s, article table (`path`, content hash, segment, row range).
* `seg-NNNNNN.vec`: int8 vectors (fixed scale 127 on L2-normalised floats).
* `seg-NNNNNN.rec`: 16-byte records: article id, chunk number, start, end.

No chunk text is stored. A hit is (article path, byte offsets, content hash);
text is obtained by reading the entry from the ZIM, running the deterministic
extractor (`extract.EXTRACTOR_VERSION`, recorded per index) and slicing the bytes.
PDF entries with a text layer are indexed through `pypdf`; PDFs without
text are counted as `needs_ocr_pdfs` and recorded without chunks.
`pypdf` needs `cryptography>=3.1` to open AES-encrypted PDFs; without it
those entries are skipped with `DependencyError`.

Embedding model: **bge-small-en-v1.5** (33 M parameters, 384-d, fp32 ONNX,
about 130 MB) in `models/embed/bge-small-en-v1.5/` (`embed.json`, `model.onnx`,
`tokenizer.json`). It fits an RTX 4070 Ti SUPER 16 GB with huge headroom and
also runs on CPU. CUDA is used through onnxruntime when available, otherwise the
CPU provider. fp32 is used on both so vectors do not depend on the device.
Search returns at most 2 hits per article, so one long book cannot fill the
result list. Size per chunk: 384 B vector + 16 B record (no HNSW graph: search is a
brute-force int8 scan, which is fine up to a few million chunks per source; add
an ANN structure or binary quantization + rerank before the largest sources).

## Crash safety, exFAT and locks

* exFAT has no symlinks, hardlinks or journal. Everything durable is written
  as temp file in the same directory, `fsync`, `os.replace`, directory `fsync`
  (skipped on Windows, which cannot open directories). Replace on exFAT is not
  guaranteed atomic through a power cut, so segments are immutable and checksummed
  and nothing relies on a rename alone.
* A **checkpoint** is one sqlite transaction that registers a finished segment,
  upserts the articles it covers and advances the cursor. Segment files are
  written and fsynced first; a crash before commit leaves an unregistered file
  that is removed on the next start, a crash after commit loses nothing.
* Resume = start the same command again. An in-progress run (`run_state=running`)
  continues from its cursor (same ZIM) with the same run generation; if the ZIM
  changed meanwhile the run restarts and article hashes keep unchanged work.
* A lock file per source, `<drive>/index/<source>.lock` (host, pid, heartbeat),
  created with `O_EXCL`. Locks of dead PIDs on this host, or older than
  `lock_stale_after_sec`, are taken over; a live lock from another host is
  respected and the source is skipped.
* Rebuild swap: `index/<source>` -> `.<source>.old`, `.<source>.rebuild` ->
  `index/<source>`, delete `.old`. A crash in between is repaired on the next run.
* An unplugged drive behaves like a crash: files are valid up to the last
  checkpoint; start the command again after replugging.

## Pause, resume, cancel (BAC-189)

* Ctrl-C or SIGTERM: finishes the current article, writes a checkpoint, exits
  with code 130. Rerun to resume.
* `index pause <source>` writes `<drive>/run/index-control/<source>.ctl`; the job
  checkpoints and idles (job state `paused`) until `index resume <source>`.
* `index cancel <source>` checkpoints and exits 3, keeping progress.
  `--discard` also deletes the partial work: a never-finished build or a partial
  rebuild directory. A finished index is never deleted by a cancel.
* Job state lives in `<drive>/run/index-jobs/<source>.json`; `index jobs` lists it.

## Cloning to another drive (`index clone`, `scripts/clone-drive`)

Embedding the same source twice (once per drive) gives byte-identical indexes, so a
second drive gets its indexes by copying the finished ones from the first. This is a
standalone command, run on its own after the build on the big drive has finished. It
never embeds, never writes to the source drive (apart from the usual lock and job
files) and works on any drive pair; the source is the drive the scripts live on, or
`--from PATH`.

```
scripts/index clone --to <target drive root> --plan          # show the plan, write nothing
scripts/index clone --to <target drive root>                 # do it
scripts/clone-drive --to <target drive root> [options]       # same thing (clone-drive.ps1 on Windows)
```

Options: `--plan` (alias `--dry-run`), `--layout auto|standalone|shared`, `--with-content`
(also copy a source's ZIM, with its `run/verified` marker, when the target lacks it),
`--budget-gb N`, `--headroom-gb N`, `--replace`, `--deep` (hash whole ZIMs and re-check every
segment checksum when comparing), `--discard`, `--json`, and source ids to narrow it down.

What it decides, per source on the source drive (verified, not deferred, finished and
not stale index):

1. **Preset.** `config/clone.conf` on the target drive (else the source drive) lists the
   sources that drive should hold, in priority order. Unlisted sources are skipped.
   No list = everything.
2. **Content must match.** The target's ZIM for that source has to be the same file
   (ZIM UUID in the header and size; `--deep` also compares SHA-256). A different ZIM
   (other version or content) is **flagged and skipped** (`zim-differs`); it is never overwritten.
   Embed that source on the target instead (`scripts/index build|rebuild`), or update the ZIM first.
3. **Layout (mode).**
   * `standalone` (mirror, the default): an index is copied only for content the target
     holds. A source whose ZIM is not on the target is skipped (`no-local-content`) and
     logged, unless `--with-content` copies the ZIM too.
   * `shared` (BAC-187 drive set): the target may also hold indexes for content stored on
     the other drive, so those are copied without their ZIM.
   `auto` picks `shared` when both drives carry a `prometheus-drive.json` with the same
   `set_id` (the BAC-187 member-drive marker) and `standalone` otherwise. `--layout` or
   `layout=` in `clone.conf` overrides it. Note: a shared-layout index on a drive without its ZIM
   shows as `orphaned` in `status` on that drive alone and is not queried until its ZIM is connected.
4. **Fit budget.** Content plus index are budgeted together: for each source the cost is
   the ZIM bytes (only when `--with-content` has to copy it) **plus the index bytes**. The
   budget is `budget_gb` / `--budget-gb`, else target free space minus `headroom_gb`
   (space held by a half-finished earlier clone counts as free). Sources are fitted in
   preset order; one that does not fit is `excluded` with the numbers, and the rest
   are still tried.
5. **Existing target index.** `up-to-date` only when it has the same ZIM and config
   signature **and** the same extractor identity (e.g. `html-v1+pdf-pypdf-v1+ft`),
   per-article chunk cap (`max_chunks`, BAC-252), chunk count, total index bytes and recorded build errors as the source (BAC-251). If any of
   those differ, or only the extractor part of the signature differs (an old-extractor
   build), the target index is **stale**: it is recopied through the normal staging,
   verify and atomic swap path without `--replace`, and the plan's WHY column lists each
   field as `target != source` (e.g. `chunks 288387 != 291751; errors 1237 != 0`).
   An index built with a different model or chunking is left alone unless `--replace`.
   A partial, failed or corrupt target index is replaced.

How a copy stays safe:

* Files are copied (SHA-256 taken while reading the source) into `index/.<source>.clone/`
  on the target, as `*.tmp` and renamed per file. Segment files are also checked against
  the checksums recorded in the source's `state.db`, so a damaged source index is
  reported (`SourceCorrupt`) and not copied. `state.db` goes last.
* Every copied file is re-hashed, the copy's `state.db` is opened and checked, and only
  then is the staging directory renamed over `index/<source>` (old index kept until the
  rename is done; a crash in between is repaired by the next run). A file that fails
  verification is recopied once; if it still fails the staging is removed and the source is
  reported `failed`. A half index is never visible as `index/<source>`.
* `.clone.json` in the staging directory is the resume state (finished files and the
  identity of the source index). Rerun the same command to resume: finished files are
  skipped, a partly written file is compared with the source and continued from the last
  good byte, and if the source index changed meanwhile the staging is dropped and redone.
* Pause/resume/cancel use the BAC-189 control files: `index pause|resume|cancel <source>`
  (written to the source drive, or to the target with `--drive <target>`; both are
  checked), Ctrl-C/SIGTERM checkpoints and exits 130. `cancel --discard` removes the
  staging. `index jobs` lists clone jobs (`mode clone`) on the target drive.
* Unplugged drive: any I/O error is checked against the two drive roots. If one is gone the run
  stops with exit code 4, keeping the staging only. Replug and rerun. The source index is only
  ever read.
* A source whose index lock is held (an index job is still running on it) is `locked` and skipped.

Exit codes: 0 ok (skips and exclusions are normal), 1 a source failed or was locked, 2 usage or
drive not found, 3 cancelled, 4 drive unplugged, 130 interrupted. The log
(`<source drive>/run/logs/index/<time>-clone.log`) ends with a summary of copied, up-to-date,
skipped (with reasons), excluded and failed sources and the bytes copied.

Runbook after a full build on the big drive for the 1 TB drive (for example J:\ to I:\):

1. Make sure no index job is running (`scripts/index jobs`); the build must have finished.
2. `scripts/index clone --to I:\ --plan` and read the table: expect `copy` for sources both drives hold,
   `skip no-local-content` for the rest, `zim-differs` for any ZIM that is not identical.
3. `scripts/index clone --to I:\`. Pause with `scripts/index pause all`, Ctrl-C is also fine.
4. If it stops (unplug, power), replug and run the same command again.
5. `scripts/index verify all --drive I:\` (add `--deep` for a full re-hash) and `scripts/index status --drive I:\`.

## Host limits and logs

`config/host.conf` (per hostname, `[default]` otherwise) and `config/index.conf`
supply `index_device`, `index_threads`, `checkpoint_chunks`, `embed_batch`,
`lock_stale_after_sec`. Workers run at below-normal priority by default. Quiet
hours, market hours and temperature pauses from `host.conf` are not applied by
the indexer yet (follow-up); schedule it through the updater windows.
One log per run: `<drive>/run/logs/index/<timestamp>-<command>.log`. Unreadable
entries and PDFs without text are listed there and never abort the run.

## Safety rules

The indexer only reads `library/`, only indexes ZIMs that have a matching
`run/verified/<file>.verified.json` marker (size must match) and never writes
outside `index/`, `run/` and (via `fetch-model`) `models/embed/`.

## Install

OCR has its own extra install step, described in the OCR section above.

```
python3 -m venv run/venv-index
run/venv-index/bin/pip install -r scripts/prometheus_index/requirements.txt   # Windows: run\venv-index\Scripts\pip
scripts/index fetch-model
```

That requirements file includes `cryptography>=3.1`, which `pypdf` needs
to open AES-encrypted PDFs, and `fonttools>=4.0`, which is part of the
extractor identity. A fresh host should install from that file rather than
picking packages by hand. `scripts/index` and `scripts/index.ps1` use the
venv but do not install dependencies themselves.

On a CUDA host use `onnxruntime-gpu` plus the CUDA 12 / cuDNN 9 runtime (the
`nvidia-*-cu12` pip wheels) instead of `onnxruntime`. `scripts/index status` and
the log show which device was used. The drive Python (`torch seed`) pins
`onnxruntime-gpu` 1.23.2 and the seven `nvidia-*-cu12` wheels at the versions in
POSEIDON's index venv (the build the indexes were made with); `embed.py` loads
them only from the drive Python's own `site-packages/nvidia/*/bin` (only the
NVIDIA driver comes from the host) and otherwise embeds on CPU with one log line,
`embed: CUDA not used (<reason>); embedding on CPU` (no driver,
`CUDA_VISIBLE_DEVICES=-1`, a CPU build, a DLL that does not load).
`torch tools compare-venv` expects full parity with the pinned wheels, CUDA
runtime included.

## OCR for scanned PDFs (BAC-258)

A PDF whose text layer is shorter than `min_text_bytes_for_pdf` (200 B) is indexed with no
chunks and counted as `needs_ocr`. `index ocr` reads those PDFs with Tesseract:

```
scripts/index ocr --plan                 # read-only: which PDFs, how many pages
scripts/index ocr armypubs_en_all        # OCR one source (or several, or all)
scripts/index ocr all --max-articles 5   # a short trial run
scripts/index pause|resume|cancel armypubs_en_all
```

* **What it does:**
  * Pages are rendered by pypdfium2 at `ocr_dpi` (300) in grey, so no poppler is needed.
  * Tesseract reads them in `ocr_lang` (eng), `ocr_workers` pages in parallel (0 = half the
    logical CPUs), one thread each.
  * One page may take `ocr_page_timeout` seconds (180; 0 = no limit): then its Tesseract child is
    killed, the page counts as a page error and is warned about with path and page, and **no blank
    page file is written**, so a resume retries it and the article is left unfinished (counted in
    `errors`). A second timeout on the same page accepts it as blank, the article is finished and
    reported `partial` (`partial_articles`, and `partial_pages` in its cache file).
    An article whose every page times out twice finishes on that second run (blank, partial); the
    accepted blanks are not counted as "every page failed". A page counts as blank only while its
    text is empty. `ocr_partial_exit` (default 1) decides the exit code of a run whose only problem
    is such partial articles: 1 (current) or 0 (errors always exit 1). The first Ctrl+C prints
    `stopping after this page; Ctrl+C again to stop now`.
  * The page texts are joined, normalised and chunked like any other text and embedded.
  * Only the OCR'd articles get new rows; nothing else is touched.
* **IDs:** the OCR engine has its own ID, `ocr-tesseract-v1-pdfium-r300-eng-t<version>-d<hash>`:
  the base, then the Tesseract version and 12 hex of the sha256 of the language data (the
  fingerprint). It is stored per article and in meta `ocr_engine`, `ocr_articles`, `ocr_pending`
  and `ocr_completed`. An article OCR'd by another engine ID is stale: `ocr --plan` lists it and
  `ocr` redoes it in place (`torch tools update --plan` counts them before a Tesseract update). A
  rebuild re-uses the cache whatever the fingerprint and keeps the ID that made the text. The
  source signature and `extractor` stay the same, so OCR never makes an index model-mismatch
  or forces a rebuild.
* **Where the text lives:** the PDF has no text to re-extract, so the OCR text goes in an
  `ocr_text` table in `state.db` (zlib, keyed by path and ZIM content hash). Query, verify and
  self-retrieval read it there, and clone copies it with `state.db`. The table is created by the
  first OCR write, so indexes that never ran OCR keep a byte-identical `state.db` and do not
  turn clone-stale.
* **Resumable:**
  * Each finished page is written to `run/ocr-work/<source>/<hash>/pNNNNN.txt`.
  * Each finished PDF is one index checkpoint (vectors and `ocr_text` in one transaction), after
    which its work dir is deleted.
  * After a crash, Ctrl+C or `cancel`, a rerun redoes only the pages that were in flight.
    `cancel --discard` drops the unfinished pages.
* **Pause:** `index pause|resume|cancel <source>` works between pages, and `index jobs` shows
  mode `ocr`.
* **Low priority:** `ocr` is a `--priority low` command (the default, BAC-254). Tesseract child
  processes inherit BelowNormal on Windows and nice 19 on POSIX.
* **Cache:** finished text is also kept in `run/ocr-cache/<source>/<hash>.json.gz`. A later
  `rebuild` (fresh `state.db`) or a new ZIM release with the same PDF re-uses it
  (`ocr_from_cache` in the result) instead of OCRing again.
* **When a PDF changes:** a changed PDF (different content hash) is indexed again with no text
  and shows up in `ocr --plan` again.
* **Not covered:** PDFs that have a text layer on some pages but are scanned on others. They are
  above the 200 B threshold, so they are not OCR'd.
* **Survivor Library:** it stays in `defer_ocr`, so `build all` skips its 205 GiB. Build it on
  purpose with `scripts/index build survivorlibrary.com_en_all --no-defer`, then run
  `scripts/index ocr survivorlibrary.com_en_all --no-defer` (or one chain:
  `torch chain start -Build survivorlibrary.com_en_all -Ocr survivorlibrary.com_en_all -NoDefer ...`).
  Once its index exists, `defer_ocr` only gates build, update, rebuild and ocr: verify, status,
  query, the RAG server and clone use it like any other index.

`status` still shows the build's `needs_ocr_pdfs` count. That count is per run: an update
reports only the PDFs it re-read. `ocr --plan` scans the index itself and is the accurate
list.

### Install (Windows, e.g. POSEIDON)

**Use `torch seed`.** It installs the pinned Tesseract 5.4.0.20240606 (UB Mannheim build, with
`eng.traineddata`) portable into `<drive>\apps\tesseract`, and pytesseract, pypdfium2 and Pillow
into the drive's own Python (`<drive>\apps\python`), all offline from `<drive>\apps\_offline` and
hash-checked (README "Setup / seeding a drive"; `torch tools fetch` fills that store once, with
internet). The installer is unpacked with the drive's 7-Zip and never run; nothing goes into
Program Files, PATH or the registry, and the indexer uses the drive's copy first. Check with
`torch tools status -Verify` and `torch ocr --plan` (it prints the engine ID it would use).

**Fallback only (the indexer warns whenever it falls back to a system Tesseract).** If a drive
cannot be seeded, a Tesseract from PATH or `C:\Program Files\Tesseract-OCR` still works, with a
`WARNING: OCR uses tesseract from ...` line on `ocr` and `ocr --plan`; `tesseract_cmd=` in
`config/index.conf` or `PROMETHEUS_TESSERACT` names one on purpose (no warning). A system-wide install
needs an administrator: the same installer (`tesseract-ocr-w64-setup-5.4.0.20240606.exe`, sha256
`c885fff6998e0608ba4bb8ab51436e1c6775c2bafc2559a19b423e18678b60c9`) run with `/S` installs to
Program Files. Prefer `torch seed`; a different build stamps a different engine ID, so its OCR'd
articles go stale when the drive's own Tesseract is seeded later. For a host still running from
`run\venv-index`, the Python packages are
`run\venv-index\Scripts\python.exe -m pip install --require-hashes -r scripts\prometheus_index\requirements-ocr.txt`.
A missing binary or language file makes `index ocr` exit 2 with the exact thing to install.

On Linux (development): `apt install tesseract-ocr tesseract-ocr-eng`, plus the same pip file
(again with the PATH warning).

## Not done yet

* PDFs with a partial text layer (scanned on some pages) are not OCR'd (see OCR above).
* `custom-additions/docs/` as a per-drive source (BAC-188, BAC-158).
* Picker/updater hooks, quiet hours / temperature pause, ANN or binary+rerank.

## Tests

```
python -m pip install pytest libzim numpy
python -m pytest tests/index -q
```
