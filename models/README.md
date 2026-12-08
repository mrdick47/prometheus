# models/

AI model weights for Start AI (three tiers) and the embedding model for search. Git ignores weight
files (`*.gguf`, `*.llamafile`, and similar); the exact files, sizes and SHA-256 hashes are pinned
in [`scripts/models.manifest`](../scripts/models.manifest), the one file the scripts read.

| Subfolder | Role |
| --- | --- |
| `low/` | CPU-only laptops (ZEUS class, 8-16 GB RAM) |
| `mid/` | a 6-8 GiB NVIDIA GPU, or a strong CPU (12+ threads) with 32+ GiB RAM |
| `high/` | a 12+ GiB NVIDIA GPU (POSEIDON: 16 GiB) |
| `embed/` | small embedding model for search (`bge-small-en-v1.5`) |

`Start AI.bat` picks the highest tier that fits the computer and falls back one tier at a time
(high, then mid, then low) when a tier has no model or its model does not start. The launcher takes
the first `*.llamafile` in the folder, else the first `*.gguf`; a file with `mmproj` in its name
(a multimodal projector) is never the model. A `.gguf` needs the llamafile runtime in `apps\`.

## Pinned files

Licenses: Qwen3.5 models Apache-2.0 (official model cards linked below), llamafile Apache-2.0.
All three GGUFs come from one quantizer, bartowski, so sizes and hashes are from one place.
Size and sha256 come from the Hugging Face file listing of the exact file
(`https://huggingface.co/api/models/<repo>/tree/main`, fields `size` and `lfs.oid`); nothing was
downloaded to get them. The llamafile hash is the GitHub release asset digest.

| Tier | File (in `models\<tier>\`) | Source repo | License | Size (bytes) | sha256 |
| --- | --- | --- | --- | --- | --- |
| low | `Qwen_Qwen3.5-2B-Q4_K_M.gguf` | [bartowski/Qwen_Qwen3.5-2B-GGUF](https://huggingface.co/bartowski/Qwen_Qwen3.5-2B-GGUF) | [Apache-2.0](https://huggingface.co/Qwen/Qwen3.5-2B) | 1,396,198,496 | `57a1085840f497d764a7fc5d346922dbde961efb54cc792ea81d694fd846a1d8` |
| mid | `Qwen_Qwen3.5-4B-Q4_K_M.gguf` | [bartowski/Qwen_Qwen3.5-4B-GGUF](https://huggingface.co/bartowski/Qwen_Qwen3.5-4B-GGUF) | [Apache-2.0](https://huggingface.co/Qwen/Qwen3.5-4B) | 3,013,027,808 | `13c16f426047e2de38cd075bdade4a7bcbc8c774384876f677740cda65f8a983` |
| high | `Qwen_Qwen3.5-9B-Q5_K_M.gguf` | [bartowski/Qwen_Qwen3.5-9B-GGUF](https://huggingface.co/bartowski/Qwen_Qwen3.5-9B-GGUF) | [Apache-2.0](https://huggingface.co/Qwen/Qwen3.5-9B) | 7,111,487,520 | `a686d88ec1e6881f9bf161526826cd6d6874b7f0e80e0f79acf6144a132c5d7e` |
| runtime (`apps\llamafile.exe`; `apps/llamafile` on Linux) | `llamafile-0.10.7` release asset, saved under that name | [mozilla-ai/llamafile 0.10.7](https://github.com/mozilla-ai/llamafile/releases/tag/0.10.7) | [Apache-2.0](https://github.com/mozilla-ai/llamafile/blob/main/LICENSE) | 367,091,253 | `fc6c53ebb362257d3a87df0c20e424381b16bf0d790e4e25aa64e32adfe3e9a5` |

Total about 11.9 GB (1.40 + 3.01 + 7.11 GB models, 0.37 GB runtime). Prompt size is about 4-6k
tokens (5 excerpts plus 6 turns of history); all three models support far more context.

Qwen3.5 answers can contain reasoning (`<think>...</think>`). The chat server asks the model not
to think (`enable_thinking: false`) and removes any reasoning from answers and from the history.

## Download and verify

```powershell
torch models fetch              # all tiers + the runtime, into this drive; each file hash-checked
torch models fetch -Tier low    # one tier + the runtime
torch models verify             # Get-FileHash every pinned file that is present
```

`scripts\verify-models.ps1` (Get-FileHash) and `scripts/verify-models.sh` (sha256sum) re-check the
files at any time and exit 1 on a size or hash mismatch. `torch clone` also checks each model it
copies against the manifest and warns when it does not match.
