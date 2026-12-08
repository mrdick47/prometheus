# data/

Per-drive user data, created at runtime and never tracked in git.

- `data/chat/history/<chat id>.json`: saved library chat conversations (one file per chat).
- `data/chat/memory.json`: the chat page's Memory list (facts the user saved).

The folder is `CHAT_DATA_DIR` in `config/prometheus.conf` (default `data/chat`). Deploys never
copy `data/`, and the drive clone skips it unless `config/clone.conf` sets
`chat_data=copy-missing`, which copies only files the target does not have yet. See README.md,
"Chat history and memory".
