# Install

1. Make a Home Assistant backup first.
2. Copy the `homelink` folder (the one with `config.yaml` in it) into the `addons` folder, for example with the Samba share app. You then have `addons/homelink/config.yaml`.
3. Open Settings → Apps → the app store, and choose **Check for updates** from the menu.
4. Open **HomeLink** under Local apps and install it. The first build takes a few minutes and needs the internet.
5. Start it, and turn on **Show in sidebar**.

## Update

1. Delete the old `homelink` folder from `addons`. Your settings aren't in it, so they stay.
2. Copy the new `homelink` folder there, and wait until the copy is completely done.
3. Choose **Check for updates**, and press **Update**.

No update to see? Then the check probably ran during the copy. Make an empty folder in `addons`, check again, and delete the empty folder.

## Go back

Restore the HomeLink app from the backup you made before the update. To remove HomeLink, uninstall it. The Tailscale, WireGuard, Piper and Whisper apps, your HomeKit bridges and your backups stay.
