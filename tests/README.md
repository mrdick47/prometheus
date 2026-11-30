# Prometheus launcher and updater tests

These checks use tiny stub HTTP servers and policy overrides. They do
not download ZIMs, maps, or models, they do not touch a physical drive,
and they do not install a real crontab.

```bash
# From the repo root
./tests/dry-run.sh
./tests/update-dry-run.sh
```

`dry-run.sh` proves the Phase 3 start/stop contract:

- `stop.sh` succeeds when nothing is running (and with stale PID files)
- `start-auto.sh` starts kiwix-serve first, then llamafile
- a failing or missing AI leaves the library up
- `start-ai.sh` refuses to start unless the library is already healthy
- a failing RAG helper does not take kiwix-serve or llamafile down

`update-dry-run.sh` proves the portable updater (BAC-152):

- `scripts/update` finds the drive root from its own location
- `host.conf` selects the ZEUS weekend-night window versus the default nightly window
- a heat pause at about 75°C (80°C in the test) stops an update, even with `--force`, unless `--ignore-temp` is also passed
- a live lock from another host is left alone; stale locks (dead PID or expired heartbeat) are taken
- a read-only drive exits 0
- missing temperature sensors are skipped, not treated as a failure
- `start-auto` honors `library_only` and `skip_ai_when_hot`
- `install-schedule --dry-run` prints a plan and does not change crontab

Unix scripts are linted with ShellCheck (`shellcheck -s sh` for the
POSIX updater, `shellcheck -x -P SCRIPTDIR` for the bash launchers).
PowerShell scripts are included for Windows but are not executed on
the Linux box; run PSScriptAnalyzer on a Windows or `pwsh` machine
when one is available.

## Indexer tests (BAC-150 / BAC-188 / BAC-189)

```bash
python -m pip install pytest libzim numpy
python -m pytest tests/index -q
```

Build tiny ZIMs on the fly and cover atomic writes, locks, build, incremental
update (changed/new/deleted), crash then resume (and equality with a clean
build), interrupt/pause/resume/cancel, rebuild swap and failed rebuild,
interrupted-swap recovery, model-mismatch, and verify (corrupt, missing, orphan,
stale, bad database).

Clone tests (`tests/index/test_clone.py`): matching ZIM copies and verifies, ZIM mismatch is
skipped and flagged, priority preset filtering and order, standalone vs shared layout
(same source with no local content: skipped vs copied), content plus index bytes in the fit
budget, interrupted copy resumes (torn partial file too), verify repairs or refuses a corrupted
copy, a damaged source is not propagated, unplugged target (exit 4) and resume after replug,
pause/cancel/stop signal, locked source, `--plan` writes nothing, CLI summary and exit codes.
Stale target index (BAC-251): same ZIM and sig but failed entries (fewer chunks, errors),
old extractor, or a bytes-only difference is recopied without `--replace` and the plan says
why; a model change still needs `--replace`.

Chunk cap (BAC-252, `tests/index/test_cap.py`): the 32768 cap is recorded per index (legacy
indexes read as 256); an index whose articles filled a smaller cap is `cap-stale` in status
and verify; `update` on the same ZIM re-embeds only those articles (others keep their rows),
resumes after a crash with only what is left and matches an uninterrupted run; a full-scan
update lifts the cap too; search returns at most 2 hits per article. In `test_clone.py`, a
target index at another cap (or only a different recorded cap) is stale and recopied.
Extractor robustness (`tests/index/test_extract_robust.py`, PDFs built by `tests/index/pdfgen.py`):
a valid page tree deeper than pypdf's 100-level guard (like `Knots (11).pdf`, 160 levels) extracts
every page in order without leaking the raised limit, a cyclic tree and a broken PDF still fail,
lone surrogates from a broken ToUnicode CMap or a JSON sidecar become U+FFFD (valid pairs are
joined, valid text is untouched), the extractor ID is unchanged, and a ZIM with both PDFs builds,
queries and deep-verifies with 0 errors.
Self-retrieval (BAC-255, `tests/index/test_self_retrieval.py`): boilerplate chunks with identical
text in many articles tie exactly and crowd the sample out of the top 3 (on main this reproduces
"self-retrieval failed for 2/3 sampled chunks"); such ties now count as retrieved, including
under the per-article hit limit, while wrong vectors and wrong offsets (segment checksums
re-recorded so only self-retrieval can notice) still fail.
Priority (BAC-254, `tests/index/test_priority.py`, stubbed kernel32 and `os.nice`): Windows passes
the full 64-bit process pseudo-handle and `BELOW_NORMAL_PRIORITY_CLASS`, checks the result and reads
it back; failure, a wrong read-back or an exception logs a warning (also on stderr when stdout is
JSON); POSIX reaches nice 19; `build`/`update`/`rebuild`/`verify`/`clone` apply it with `--priority
low`, and `--priority normal`, `status`, `jobs` and `query` do not.
OCR (BAC-258, `tests/index/test_ocr.py`, PDFs from `tests/index/pdfgen.py`):
* **Mocked engine** (a fake renderer and recognizer, no Tesseract needed):
  * Only no-text PDFs are candidates; an empty HTML page is not.
  * A build never creates the `ocr_text` table.
  * The OCR pass embeds the text in place: same `sig` and `extractor`, own `ocr_engine` ID.
    Query snippets, deep verify and self-retrieval read the OCR text, and a second run does
    nothing.
  * A crash keeps finished pages and the rerun OCRs only the rest; cancel commits nothing;
    pause waits until resume.
  * A failing page is logged and skipped; all pages failing is an error and leaves the PDF
    pending.
  * A rebuild re-uses the OCR cache instead of OCRing again, a full-scan update keeps the OCR
    text, and a changed PDF is pending again.
  * An unfinished index is refused, `ocr` is a low-priority command, and a missing tesseract
    binary gives a clear error.
* **Real engine** (`test_real_tesseract_end_to_end`, skipped unless Tesseract, pypdfium2 and
  Pillow are installed): a two-page bitmap-only PDF is built, flagged as needs OCR, read back
  by Tesseract and indexed.
