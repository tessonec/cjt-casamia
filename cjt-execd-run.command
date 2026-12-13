#!/bin/sh
# Opened by Terminal (a Login Item, or a double click): starts the cjt-exec bridge's tmux session, as Terminal's own,
# so the bridge may use the home network. Does nothing if the session runs already. The window may be closed after.
exec "$(cd "$(dirname "$0")" && pwd -P)/cjt-execd-run" start
