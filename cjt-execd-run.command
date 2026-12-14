#!/bin/sh
# Opened by Terminal (a Login Item, or a double click): starts the cjt-exec bridge's tmux session and the job watchdog's,
# as Terminal's own, so they may use the home network and the files Terminal may read. Does nothing for a session that
# runs already. The window may be closed after.
d=$(cd "$(dirname "$0")" && pwd -P)
[ -x "$d/cjt-watchdog" ] && "$d/cjt-watchdog" start
exec "$d/cjt-execd-run" start
