"""PyInstaller entry point for the packaged app.

On Linux the GTK / WebKitGTK / GStreamer desktop stack is deliberately NOT
bundled (see corbula.spec): the frozen app uses the host's, so no environment
wiring is needed here.
"""

from corbula.__main__ import main

if __name__ == "__main__":
    main()
