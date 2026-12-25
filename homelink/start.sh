#!/bin/sh
# Give the data folder to the unprivileged user, then drop root for good.
set -e
mkdir -p /data
chown -R homelink:homelink /data
chmod 700 /data
exec setpriv --reuid=homelink --regid=homelink --clear-groups --no-new-privs python -m hl.main
