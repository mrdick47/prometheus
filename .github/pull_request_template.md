## What and why

Linear: BAC-

## Checklist

- [ ] **README.md updated** for every user-facing change (commands, options, ports, config keys, install steps, file locations, troubleshooting), or: no user-facing change because ...
- [ ] `docs/` updated where deeper detail lives (e.g. `docs/INDEX.md` for the indexer)
- [ ] Full suite run on the head SHA: `python -m pytest tests -q` → N passed, N skipped (pwsh / tesseract / kiwix available? say which)
- [ ] Head verified: `git cat-file -e <sha>` and a clean `git status`
- [ ] PowerShell scripts ASCII-only and Windows PowerShell 5.1 compatible (if touched)
- [ ] No data, logs, venvs or secrets committed
- [ ] Deploy notes: files to copy (scripts/ only, checked with `python -m prometheus_index.deployguard files ...`; config/ is never deployed), venv/pip or installer changes, anything written on the drives at first run
