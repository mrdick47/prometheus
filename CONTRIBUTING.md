# Contributing to Prometheus

Every change goes through a pull request on <https://github.com/mrdick47/prometheus> and is tied to
a Linear card in Bacon Lab / Prometheus (put `BAC-NNN` in the branch name and PR title).

## Rules for every PR

1. **Update the README in the same PR** whenever the change affects how anything is set up, run,
   cloned, served, searched, deployed or debugged: new or changed commands, options, ports,
   config keys, install steps, file locations, troubleshooting. If nothing user-facing changed,
   say so in the PR checklist. Deeper detail goes in `docs/` (indexer: `docs/INDEX.md`), but the
   README must always show how to use it.
2. **Tests.** Run the full suite on the exact head commit you are asking to merge:
   ```bash
   python -m pip install pytest libzim numpy pypdf      # plus scripts/prometheus_index/requirements*.txt
   python -m pytest tests -q
   ```
   - PowerShell tests (`tests/index/test_torch_scripts.py`, parse checks) run when `pwsh` is on
     PATH; install PowerShell 7 to run them on Linux. Scripts must stay ASCII and Windows
     PowerShell 5.1 compatible (POSEIDON runs 5.1).
   - Real-engine OCR tests run when `tesseract` is installed; Kiwix server tests run when
     `PROMETHEUS_TEST_KIWIX_DIR` points at a kiwix-tools directory.
   - Report the pass/skip counts and the head SHA in the PR.
3. **Verify the head.** Before asking for a merge: `git cat-file -e <sha>`, a clean
   `git status`, and the suite run on that SHA.
4. **No data in git.** ZIMs, indexes, models, OCR caches, logs and venvs live on the drives.
5. **Safety.** Long jobs default to low priority. Nothing in this repo formats or wipes a drive,
   installs software, or opens firewall ports on its own; those steps are documented for a human
   to run at an approved deploy.
6. **Deploys** follow the README "Deploying changes to POSEIDON" section (backup, exact-commit
   copy, hash check, smoke test). The deploy set is `scripts/` plus the six drive-root files (`Start Library.bat`, `Stop Library.bat`, `Start AI.bat`, `Stop AI.bat`, `Search.bat`, `README.txt`); `config/` on a drive is never
   overwritten by a deploy, and `deployguard clone-conf` refuses a weaker clone.conf. Merges and
   deploys need an explicit OK.

## Keeping PRs from colliding

- Keep README edits in one place per PR; if several PRs are in flight, land the README update last
  (or rebase it on the others) instead of editing the same lines in parallel.
- Prefer new files/modules over large edits to shared ones when a feature can stand alone.
