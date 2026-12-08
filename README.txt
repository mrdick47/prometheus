PROMETHEUS drive - quick guide (Windows)
=======================================

Double-click these files in this folder:

  Start Library.bat   Start the library (Kiwix). Then open http://127.0.0.1:8080/ in a browser.
  Stop Library.bat    Stop the library.
  Start AI.bat        Start the AI chat and open the library chat page
                      http://127.0.0.1:8082/ in the browser.
  Search.bat          Search the library from a window. Type what you want and press Enter.

Stop Library.bat stops only the library, not the AI. To stop the AI (chat server
and AI model), run:  powershell -ExecutionPolicy Bypass -File scripts\torch.ps1 ai stop

If a window shows an error and an exit code, it waits for a key so you can read it.
A window that closes by itself finished without errors.

More tools (indexes, copying between drives, updates, schedules) are in the scripts folder.
Copying to another drive with the clone also copies these launchers, this README.txt,
the scripts folder and the drive's portable tools, so the other drive works on its own.
The full manual is README.md.
