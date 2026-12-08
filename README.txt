PROMETHEUS drive - quick guide (Windows)
=======================================

Double-click these files in this folder:

  Start Library.bat   Start the library (Kiwix). Then open http://127.0.0.1:8080/ in a browser.
  Stop Library.bat    Stop the library.
  Start AI.bat        Start the AI chat and open the library chat page
                      http://127.0.0.1:8082/ in the browser.
  Stop AI.bat         Stop the AI chat and the AI model (the library keeps running).
  Search.bat          Search the library from a window. Type what you want and press Enter.

If a window shows an error and an exit code, it waits for a key so you can read it.
A window that closes by itself finished without errors.

More tools (indexes, copying between drives, updates, schedules) are in the scripts folder.
Copying to another drive with the clone also copies these launchers, this README.txt,
the scripts folder and the drive's portable tools, so the other drive works on its own.
Saved chats and the AI chat Memory list stay on this drive (data folder). Copying to
another drive does not copy them unless clone.conf says chat_data=copy-missing.
The full manual is README.md.
