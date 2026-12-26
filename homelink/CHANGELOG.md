# Changelog

## 0.16.0

- **Notifications are now on HomeLink's own page**, behind the bell at the top. They no longer fill up Home Assistant's notifications, and what earlier versions left there is taken away once.
- **A restart brings no new messages.** HomeLink remembers which problems you know already.
- A problem that comes and goes stays one line, with how often it happened, and it says when it works again. "Take a look" opens the right section. You can remove one message or all of them.
- The Cloudflare Tunnel card now says so when Home Assistant has banned your own home's address after wrong passwords, and how to undo that. Before, it only said "error 403".
- Alerts to your phone still work as you set them under Security. If you want them in Home Assistant's notifications too, there is a switch for that. It's off.

## 0.15.0

- **One voice everywhere.** After you chose another voice, short answers such as "Done" could go on in the old one, while longer sentences used the new one. Home Assistant keeps the sound of every sentence and plays it again, and it can't tell that the voice has changed. HomeLink now has it forget those sounds when you choose another voice, and after the backup voice has spoken.
- **Leftovers of the wake word are taken off.** "Hey Jarvis, turn on the light" was sometimes heard as "Service, turn on the light", and then nothing understood it. HomeLink takes such a word off when a command follows. You can turn this off under Voice: "Tidy up what was heard".

## 0.14.0

- **Less to look at.** The Phones section and the Graphics card are gone. Your phones work as before, because HomeLink only looked at them.
- The Cloudflare Tunnel card already checked that your address reaches Home Assistant. Now it also tells you when the phone apps use another address than the tunnel's.
- Whether an AI model runs on a graphics card is still on the Ollama card. To try a notification, use "Send a test alert" under Security.

## 0.13.0

- **HomeKit is out of HomeLink.** The section with the phone apps is now called "Phones".
- Your HomeKit bridges stay as they are, also the ones that HomeLink made, and Apple Home keeps working. You manage them in Home Assistant: Settings → Devices & services → HomeKit Bridge.

## 0.12.0

- **Up to 6 HomeKit bridges.** Press "Add bridges", choose how many, and HomeLink shares your devices out between them by room or by kind. You see what goes where before anything is made.
- Devices that are in Apple Home already are left out, so nothing shows up twice. No bridge gets more than the 149 devices that Apple allows.
- The card lists every bridge with how many devices it holds and whether it's paired. You can restart and delete a bridge there. Deleting asks first.
- **Add new devices** puts things you got later on the bridge of their room.
- TVs, cameras and locks with a connection of their own are in a separate list, and don't count as bridges.
- HomeLink warns when a bridge is full, because Home Assistant then leaves devices out without telling you.
- HomeLink waits until a bridge has started before it changes it, and checks afterwards that it holds the right devices. Otherwise Home Assistant can keep running the old one.

## 0.11.1

- Fixed: after you copied HomeLink to your apps folder, "Check for updates" could find nothing. The files in the package had a date in the future for everybody west of Greenwich, so Home Assistant saw no change. Nothing else is different from 0.11.0.

## 0.11.0

- **A TURN server of your own.** Live cameras now also work when you're away from home, without WireGuard and without anybody else's server. Turn it on under Cameras, press "Open port", and forward the port in your router.
- HomeLink's cameras use it by themselves. "Use in Home Assistant" gives you the lines for the cameras on Home Assistant's own dashboards.
- It works on networks that block UDP too.
- It leads only to your camera servers and Home Assistant, never to anything else at home, and only for someone with a password from HomeLink. For cameras in HomeLink, that password runs out after an hour.
- "Test" makes a real connection, and checks that a wrong password is refused.
- It needs no extra rights, so the security rating stays 8.

## 0.10.0

- **Sections instead of modules.** The overview lists sections, such as Backups and Voice, and counts those. A section counts as on when one thing in it is on, so "8 of 8" doesn't need every kind of AI or backup.
- **Choose a voice from a list.** Voice has a drop-down with every voice that Piper (or Kokoro) offers, your own language first. "Try a voice" lets you hear any of them before you choose.
- A new Piper voice is downloaded when you save, not when somebody is waiting for an answer.
- **One WireGuard.** The card that watched the separate WireGuard app is gone. Below WireGuard there is only Tailscale now.
- The WireGuard card tells you when the separate WireGuard app can go.
- Fixed: HomeLink said that it copies your public address from the WireGuard app. Home Assistant doesn't let it read that, so you fill in the address yourself.

## 0.9.0

- **WireGuard, built in.** Turn it on, press "Open port" and add a device. HomeLink makes the keys and gives you a QR code to scan and a profile to download.
- **Who is connected.** Every device has a green or red dot, with where it is, when it was last seen and how much it used.
- **What a device may reach.** Your home network, only Home Assistant, or everything including the internet. Home Assistant's internal network and the Supervisor are never reachable.
- "Test" makes a real connection from a test device, at home and through your router.
- It needs no extra rights, so the security rating stays 8. The separate WireGuard app isn't needed, and HomeLink leaves it as it is.

## 0.8.0

- **Assistant.** A small AI that runs inside HomeLink, for short answers and simple tasks. It needs no other computer, and nothing you ask leaves your home.
- **Your own Ollama server.** Use only the small AI, only your server, or your server with the small AI as backup. If the server doesn't answer, the small AI takes over.
- **In Home Assistant.** One button adds it as "HomeLink assistant", which you can choose for your voice assistants.
- The small AI can use lights, switches, fans, media, thermostats and scenes that Assist may already use. HomeLink checks every command with Home Assistant first. Locks, doors, garages, alarms, heaters and scripts are refused, whatever the AI says.
- Answers from an AI stay on the screen until you close them.
- Allowed cameras: "All" with a capital letter works now, and phones no longer add that capital.
- Installing takes a little longer, because the AI engine (llama.cpp, 25 MB) is added.

## 0.7.1

- **Vigilume cameras.** Fill in Vigilume's address, a user name and a password, and HomeLink shows its cameras. Privacy mode in Vigilume is respected.
- Port 8555 and 8554 are now explained. They only carry the video, so HomeLink can't use them as an address. Before, you only saw "failed (ClientOSError)".
- You can write `all` to allow every camera, instead of typing every name.
- HomeLink only passes on names of cameras that exist right now.

## 0.7.0

Security

- The security rating in Home Assistant is now 8 of 8. HomeLink uses the small "backup" role instead of the manager role.
- Because of that, HomeLink no longer installs other apps or changes WireGuard's settings itself. It checks a new WireGuard device for mistakes and gives you the text to paste. Starting, stopping and restarting Tailscale and WireGuard still works.
- Home Assistant is always asked whether you are an administrator. The header that comes with a request isn't enough on its own any more.
- Sound formats are checked before anything is stored, slow senders are cut off, and refused webhooks can't fill up the record.

Fixed

- The first scheduled backup never ran.
- Scheduled backups could run at the wrong hour when Home Assistant was away while HomeLink looked up the time zone.
- Checking a large damaged backup could take hours.
- A failed copy to a WebDAV server could leave half a file behind.
- Saving settings during a backup cut off the rest of the work.
- One module that crashed could stop its checks for good, or stop HomeLink from starting. Now it is shown, logged and started again.
- Failover counted a busy checking service as a broken route, and could move your address for no reason.
- Failover and domain changes could turn on Cloudflare's proxy for records that had it off, and removed your notes from them.
- Webhooks used up their tries while Home Assistant was restarting. One odd message could hold up all the ones after it.
- Long spoken answers were cut off, or counted as "too slow".
- A module that was waiting for something another module supplies only started after a restart.
- Error messages were hidden behind open pop-ups, and turning on one module erased unsaved text in the others.

Better

- Speech starts as soon as the engine sends its first sound, instead of after the whole answer.
- Short hiccups don't send an alert any more. A problem has to last two and a half minutes.
- Pages open at once, also when a service doesn't answer. Times are shown in your own time zone.
- HomeLink stops within seconds, writes less to the disk, and looks at the tunnel's public address every five minutes instead of every 30 seconds.

## 0.6.0 (experimental)

A new start, written from the HomeLink requirements of 24 December 2026. The 0.5.0-dev.4 code wasn't available, so none of it is in here, and its settings don't carry over.

- 16 modules on one admin page, each with its own switch, settings, test, status and way back.
- Remote access: Cloudflare Tunnel with restart and plain error messages, and failover between routes with limits and undo.
- Networking: managing the Tailscale and WireGuard apps, DNS checks, certificate checks, and Cloudflare DNS changes with undo.
- Backups: daily schedule, encryption, a full check of every backup, a compared copy on WebDAV, careful clean-up, and restore (off by default).
- AI: Ollama, where models really run, and MCP in both directions with your approval for changes.
- Voice: Whisper, Piper and Kokoro behind one address, with a backup engine.
- HomeKit Bridge, phone apps, cameras over WebRTC, and signed webhooks.
- Settings can be saved, moved and undone. Every action is recorded without passwords.
