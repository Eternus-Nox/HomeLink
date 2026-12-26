# HomeLink

HomeLink is experimental. Keep Nabu Casa until everything you need from it has worked for a few weeks, also away from home.

## First steps

1. Start the app and open **HomeLink** in the sidebar. Only administrators can open it.
2. Everything is off. Turn on one card, open its **Settings**, save, and press **Test**.
3. **How to undo this** on every card tells you the way back.

A good order: Backups, Voice, Phone apps, Cloudflare Tunnel.

## Cloudflare Tunnel

You need your own domain on a free Cloudflare account.

1. In Cloudflare, open Zero Trust → Networks → Tunnels and make a tunnel. Copy its token.
2. Add a public host name there, such as `ha.example.com`, that points to `http://homeassistant:8123`.
3. In Home Assistant, open Settings → System → Network. Allow reverse proxies and add `172.30.33.0/24` as a trusted proxy. Home Assistant restarts. **Confirm the change within five minutes, or it puts the old setting back.** Home Assistant versions that still read `http:` from configuration.yaml need this instead:

   ```yaml
   http:
     use_x_forwarded_for: true
     trusted_proxies:
       - 172.30.33.0/24
   ```
4. Enter the address and the token in HomeLink and turn it on.
5. Set the same address as the internet address of Home Assistant, turn off Wi-Fi on your phone and open the app.

Your sign-in page is then on the internet. Give everyone who can sign in from outside two-factor sign-in, and set a limit for failed sign-ins on the same Network page.

## Tailscale

Only if you use Tailscale. Install its app from the app store (Home Assistant Community Apps). HomeLink watches it, and can start, stop and restart it. For WireGuard you don't need an app, see **WireGuard** below.

## Failover

Give each route a name, a DNS target and an address that always tests that one route. With **Only tell me**, nothing is changed. With **Switch by itself**, HomeLink changes one Cloudflare DNS record, tests the new route, and puts the old one back if it fails. It never switches when your own internet is down.

## Backups

- The daily backup starts at the first time you chose that comes after you turned it on.
- Write the backup password down outside your home. Nobody can open the backups without it.
- **Check** reads the whole file and proves that it is complete, encrypted and unchanged. Only a real restore proves that the password opens it.
- **Remove old backups** only touches backups made by HomeLink, and always keeps the newest two that passed their check.
- Home Assistant can also send its own backups to several cloud services. HomeLink's WebDAV copy is an extra.

## Voice

Install the **Piper** and **Whisper** apps, or enter the addresses of other engines. Press **Add to Home Assistant**, then choose HomeLink under Settings → Voice assistants. With Kokoro or a second Piper as the backup engine, your assistants keep talking when one of them stops.

**Choosing a voice.** Press **Try a voice**, pick one from the list and listen. To keep it, choose it under **Settings** → **Voice** and save. All voice assistants that use HomeLink then speak with it. Piper downloads a new voice first (about 60 MB), and HomeLink lets it do that when you save.

## Webhooks

A message becomes the event `homelink_webhook`:

```yaml
triggers:
  - trigger: event
    event_type: homelink_webhook
    event_data:
      webhook: Front gate
```

For the HomeLink signature, send two headers with every message:

- `X-HomeLink-Timestamp`: the time in seconds since 1970
- `X-HomeLink-Signature`: `sha256=` and the hex HMAC-SHA256 of `timestamp + "." + body`, made with the secret

Messages older than five minutes, or sent twice, are refused. While Home Assistant restarts, messages wait. Port 8098 is closed to your network until you give it a number on the app's Configuration page.

## WireGuard

Reach your home from anywhere with the free WireGuard app. Nothing else has to be installed in Home Assistant.

1. On the **WireGuard** card, turn it on. Fill in your public address, such as `yourname.duckdns.org`. It must lead straight to your home. An address that goes through Cloudflare doesn't work for this. If the separate WireGuard app uses the usual port, HomeLink picks the next one.
2. Press **Open port**. HomeLink opens the port in Home Assistant and restarts itself.
3. In your router, forward that UDP port to Home Assistant. The card shows the exact numbers.
4. Press **Add device**, give it a name and choose what it may reach.
5. Install the WireGuard app on that device. Scan the QR code, or save the file there and open it with WireGuard.
6. Turn on the connection. The dot on the card turns green.

| It may reach | What that means |
|---|---|
| Your home network | Home Assistant and every device at home. Other traffic doesn't go through your home. |
| Only Home Assistant | The machine Home Assistant runs on, and nothing else. |
| Everything, internet too | All traffic goes through your home. Useful on public Wi-Fi. |

**Green and red.** Green means that the device was heard in the last minute. Red means that it isn't connected, which is normal when WireGuard is off on it. It takes about a minute to turn red.

**Profiles.** HomeLink never stores a device's private key, so you see a profile only once. Press **New profile** if you lose it. The old one then stops working at once. After you change the address, the port or the networks, the card tells you which devices need a new profile.

**A lost phone.** Press **Remove**. It is cut off at once.

**Test** connects a test device, first at home and then through your router. Some routers can't be tested from inside. Then turn off Wi-Fi on your phone and try it.

**The separate WireGuard app** isn't needed. Both can run side by side while you move your devices. When they're green in HomeLink, uninstall the app. Then you can also set HomeLink's port to 51820 if your router already forwards that one.

**Good to know.**

- In Home Assistant's records, a device on the VPN has HomeLink's address, not its own.
- If the Wi-Fi you're on uses the same addresses as your home, such as 192.168.1.x, some home devices can't be reached. Choose "Everything" for that device.
- Phones can't find devices by themselves over a VPN (casting, for example). Use their address.
- Home Assistant's internal network, the Supervisor and other VPN devices are never reachable.
- It runs as an ordinary program without network rights. The source and the build script are in the `wireguard` folder.

## Assistant

A small AI inside HomeLink, your own Ollama server, or both.

1. For your own server, fill in its address on the **Ollama** card, such as `http://192.168.1.60:11434`, and save.
2. On the **Assistant** card, choose who answers, turn it on and save.
3. For the small AI, press **Download small AI** once. It is checked before it's used, and a broken download goes on where it stopped.
4. Press **Ask** to try it.
5. Press **Add to Home Assistant**. Then open Settings → Voice assistants, choose your assistant, and pick **HomeLink assistant** as the conversation agent.

| Small AI | Download | Memory |
|---|---|---|
| Tiny (Qwen3 0.6B) | 0.6 GB | 1.3 GB |
| Small (Qwen3 1.7B) | 1.1 GB | 2 GB |
| Better (Qwen3 4B) | 2.5 GB | 4 GB |

**What the small AI may do.** Lights, switches, fans, media, thermostats and scenes that you exposed to Assist, at most 12 at a time. HomeLink asks Home Assistant what a command would change before it runs. Locks, doors, garages, alarms, heaters, ovens and scripts are refused, and so is anything with such a word in its name. Everything it does is in HomeLink's record.

**What your own server may do.** In Home Assistant, your server gets Home Assistant's own tools, the same as any AI there. It can use everything you exposed to Assist, so don't expose what an AI shouldn't touch. When the small AI steps in, its stricter rules apply.

**If your server doesn't answer** within 20 to 25 seconds, the small AI answers, and your server is left alone for a minute.

A small AI is good at short facts and simple requests. It makes mistakes, knows no news, and forgets what you said earlier in a long talk. If answers are slow in a virtual machine, set the machine's processor type to "host". The **Test** button tells you whether that's needed.

## AI assistants (MCP)

A key can read the status, or also ask for a backup or a tunnel restart. Those wait until you approve them in HomeLink.

## Apple HomeKit

HomeLink sets up Home Assistant's own HomeKit bridges. You can have up to 6. More than one is useful when you have more than 149 devices, because that is the most a bridge can hold.

1. Turn on **Apple HomeKit** and press **Add bridges**.
2. Choose how many, and the kinds of devices.
3. Choose how to split them:
   - **Room** keeps each room together on one bridge. For devices you get later, press **Add new devices**.
   - **Kind of device** puts, for example, all lights on one bridge. New devices come along by themselves.
4. Check the list of what goes where, and confirm.
5. Open **Notifications** in Home Assistant. Every bridge has its own code there. Scan them one by one with the Apple Home app.

**Leave out devices that are in Apple Home already** is on. Turn it off only if you want something on two bridges, because Apple Home then shows it twice.

**Starting over:** delete the old bridge first, then add new ones. Apple Home forgets the rooms, names and automations of the devices on a bridge you delete.

**TVs, cameras and locks** get a connection of their own, because Apple wants that. They are in a separate list and don't count.

## Cameras

**Vigilume:** fill in the address of its web page, such as `http://192.168.1.60:8080`, and a user name and password. Make a separate user with the role *viewer* in Vigilume for this. Leave the go2rtc address empty: Vigilume keeps its own go2rtc private.

**go2rtc on its own:** use the port of its web page, usually 1984. Port 8555 only carries the video and doesn't work here.

HomeLink shows only the cameras you list, or all of them if you write `all`. Away from home, video needs the TURN server or WireGuard, because a Cloudflare tunnel can't carry it.

### TURN server

It passes camera video on to your phone when there is no direct way home.

1. On the **TURN server** card, turn it on. It uses the public address from the WireGuard card. If you don't use WireGuard, fill in your own, such as `yourname.duckdns.org`. An address that goes through Cloudflare doesn't work.
2. Press **Open port**. HomeLink opens port 3478 and restarts itself.
3. In your router, forward port 3478 to Home Assistant, for **both UDP and TCP**. The card shows the address.
4. Turn off Wi-Fi on your phone and watch a camera in HomeLink.

**Home Assistant's own dashboards.** Press **Use in Home Assistant**, add the lines to `configuration.yaml` and restart Home Assistant. The card then says "Use it".

**What it can reach.** Only your Vigilume or go2rtc server, Home Assistant itself, and addresses you add under Settings. Nothing else at home, and not Home Assistant's internal network. Nobody can use it without a password from HomeLink. The one in `configuration.yaml` doesn't run out, and everyone who can sign in to Home Assistant can see it. Press **New password** if you want to replace it.

**Good to know.** Video that passes through it uses your home's upload speed. It runs as an ordinary program without network rights. The source and the build script are in the `turn` folder.

## What HomeLink can't replace

- Alexa and Google Home are not part of it.
- Phone notifications always go through Apple and Google.
- Apple Home away from home needs a HomePod or Apple TV.
- Home Assistant OS has no NVIDIA driver for apps. Run AI models on another computer and enter its address.

## What HomeLink may do

Home Assistant gives HomeLink a security rating of 8 of 8. It has its own AppArmor profile, runs without root or extra Linux privileges, and uses the "backup" role: it may make, read and restore backups, but not install apps or change the system.

The rating doesn't count one thing. HomeLink also has access to Home Assistant's own API, which every app with that access has in full. It uses it for events, notifications, integrations, and starting or stopping the VPN apps. That's why only administrators can open HomeLink.

## Alerts

A problem has to last two and a half minutes before you get a message, so a short hiccup stays quiet.

## Where things are kept

Passwords and keys are in `/data/secrets.json`, readable only by HomeLink but not encrypted. They are part of this app's Home Assistant backup, so keep those backups encrypted. They are never shown again, logged, or put in a report or settings file.
