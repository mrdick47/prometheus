Prometheus: offline library and AI chat on a portable drive

Double-click one of the launchers in this folder:

  Start Library.bat   Start the offline library (kiwix-serve).
  Stop Library.bat    Stop the library.
  Start AI.bat        Start the AI chat (llamafile and the chat server).
                      Start the library first.
  Stop AI.bat         Stop the AI chat.
  Search.bat          Open the library's search page in your browser.

If a window says a script is blocked, right-click the .bat file, choose
Properties, tick Unblock, and click OK.

The chat page is http://127.0.0.1:8082/ once the AI is running.
The library is http://127.0.0.1:8080/ once the library is running.

A window that closes by itself finished without errors.

More tools (indexes, copying between drives, updates, schedules) are in the scripts folder.
Copying to another drive with the clone also copies these launchers, this README.txt,
the scripts folder and the drive's portable tools, so the other drive works on its own.
Saved chats and the AI chat Memory list stay on this drive (data folder). Copying to
another drive does not copy them unless clone.conf says chat_data=copy-missing.
If a config file in the config folder is missing, the start scripts and the deploy
create it from the default in scripts\defaults and say so. When copying to another
drive, the clone uses this drive's own config file first if it has one. Your own
config files are never overwritten.
On a computer with a GPU, the AI model is started with full GPU offload (-ngl 999).
Computers without a GPU are not given that option. LLAMAFILE_GPU_OFFLOAD in
config\prometheus.conf sets this (auto, always, never).
The full manual is README.md.
