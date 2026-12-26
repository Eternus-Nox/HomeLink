# HomeLink

A Home Assistant app that brings remote access, networking, backups, AI, voice, HomeKit, cameras and webhooks to one admin page. Version 0.12.0, still experimental. It runs in a real home on Home Assistant OS.

- [Install](INSTALL.md)
- [Guide](homelink/DOCS.md)
- [What was tested, and what wasn't](TESTING.md)
- [Changes](homelink/CHANGELOG.md)

## Install from GitHub

1. In Home Assistant: **Settings → Apps → App store → ⋮ → Repositories**.
2. Add `https://github.com/Eternus-Nox/HomeLink`.
3. Open **HomeLink** in the store and install it. New versions then show up as updates.

Have you copied it to the `addons` folder before? Home Assistant sees the one from GitHub as a separate app, with settings of its own. Don't run both at once.

## For developers

`homelink/hl/modules/base.py` explains how a module works. Settings forms and buttons are built from each module's `fields` and `actions`, so a new module needs no web code.

Run the tests with Python 3.13:

```
cd homelink
pip install -r requirements.txt
python -m unittest discover -v
```

`devtools/lab` has the scripts that ran HomeLink against a real Home Assistant. They need their paths changed to run elsewhere.
