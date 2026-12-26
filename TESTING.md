# What was tested

HomeLink runs in a real home, on Home Assistant OS, since 24 December 2026. It was also tested in a lab before every version. This page keeps the two apart.

## In a real home

Home Assistant 2026.12.3 on Home Assistant OS 18.4, in a virtual machine (amd64). This comes from the logs of HomeLink and Home Assistant, and where it says so, from the person who lives there.

| What | Seen working |
|---|---|
| Installing and updating | Built and started by the real Supervisor. Updated from 0.7.0 through 0.7.1, 0.9.0 and 0.10.0 to 0.11.1, and what was set up stayed on. |
| Cloudflare Tunnel | The real cloudflared connected to Cloudflare with 4 connections, and the outside address reached Home Assistant |
| Voice | The only voice assistant of the house, with the real Whisper and Piper, on voice devices in several rooms |
| Assistant | Qwen3 1.7B was downloaded, runs on the processor, answers questions and turned off lights when asked |
| Backups | A real, encrypted backup of 1.4 GB was made, and backups were opened and checked |
| Cameras | Signs in to a real Vigilume, lists its cameras and notices when one drops out |
| HomeKit | Sees the real HomeKit bridges running |
| WireGuard | The server runs with its port open, and a phone works through it (reported by the owner) |
| Cameras away from home | Live video plays on a public network (reported by the owner), with the TURN server running |

**What it showed:** the small AI also answers when a voice device wakes up by mistake, and it can miss what you meant when the speech was heard wrong.

## In the lab

HomeLink 0.12.0, 26 December 2026 (UTC). 0.12.0 changes only HomeKit. The rows that say 0.12.0 were run on its packaged files, the rows with an older version in them on that version, and everything else on the packaged files of 0.11.0.

| Test | Result | What it used |
|---|---|---|
| HomeKit bridges (0.12.0) | 21 of 21, five times | A real Home Assistant 2026.12.3 with 366 devices in 8 rooms: five bridges at once, a sixth by kind, a lock, new devices, deleting, and what the bridges answer on the network. No iPhone. |
| Finding the update (0.11.1) | 7 of 7 in New York, Los Angeles and UTC−12, 5 of 7 in UTC and Auckland | The Supervisor's own check of the apps folder, with the packages of 0.10.0 and 0.11.0 there before. 0.11.0 failed it in New York. The two misses are copying over the old folder, so delete the old folder first. |
| Unit and security tests (0.12.0) | 215 of 215 | Python 3.13 |
| TURN program | 29 of 29 | coturn's own client, a real browser and the real go2rtc 1.9.14 in network namespaces: UDP and TCP, wrong and expired passwords, every place it may not lead to, 60 streams, a flood and rubbish |
| TURN, whole | 17 of 17 | HomeLink's page in a browser that only has “mobile internet”, the container, and a camera server on another network. Without TURN the picture stayed black, with it the camera played, also with UDP blocked. A real Home Assistant accepted the lines for configuration.yaml. |
| WireGuard program | 41 of 41 | The official WireGuard client and tools in a small internet of network namespaces: speed, 12,000 connections, a changing network, wrong keys, and every place a device may not reach |
| WireGuard, whole | 28 of 28 | The container, a real Home Assistant, and two official WireGuard clients on other networks. HomeLink opened its port and restarted itself through the Supervisor stand-in, with the Supervisor's own rules. |
| WireGuard, page on a phone | 12 of 12 | Chromium. The QR code was read back with OpenCV and was the same as the downloaded profile. |
| Assistant, whole (0.9.0) | 21 of 21 | The container with the real llama.cpp, a real Home Assistant with a light, switches, a lock, a garage door, a siren and a script, and a stand-in for your Ollama server. The stand-in was told to give dangerous commands, and nothing moved that shouldn't. The engine was killed and came back. |
| Assistant, page on a phone | 9 of 9 | Chromium at phone size |
| What the AI engine touches | Only its model and a private socket | strace: it writes no files and opens no network connection |
| Vigilume cameras (0.7.1) | 4 of 4 | Vigilume's own nginx rules, the real go2rtc 1.9.14 and Chromium. Live video played. Vigilume's sign-in and camera list were a stand-in made from its documentation. |
| Random input (0.7.0) | No failure | 5,000 random requests to the page, 5,000 to the public port, 2,500 connections to the voice port, and 500 rounds of wrong answers from every service |
| Whole app, every module except Failover and Domains (0.12.0) | 31 of 31 | The container built from this Dockerfile, a real Home Assistant 2026.12.3, and the helpers below |
| The page in a browser (0.12.0) | 37 of 37 | Chromium, at desktop and phone size, light and dark |
| Restart, power cut, shutdown, permissions (0.12.0) | 10 of 10 | The same container |
| Breaking things in the middle of the work (0.9.0) | 11 of 11 | Home Assistant, the Supervisor stand-in and the storage server were killed during webhooks and backups, and HomeLink itself lost power. No webhook was lost. |
| Update from 0.11.1 (0.12.0) | Settings, passwords, webhook links and WireGuard devices stay | Both containers with the same data |
| Load (0.8.0) | No failure | 60 seconds with about 950 requests a second. Memory stayed at about 50 MB, without the small AI. |
| Security rating (0.12.0) | 8 of 8 | The Supervisor's own `rating_security` function, from its source of 24 December 2026 |
| Rights | Never refused | Every module, page and test ran with the Supervisor's own rules for the "backup" role |
| Trusted proxy setting (with 0.6.0) | Refused before, accepted after | Real Home Assistant 2026.12.3 |
| App configuration (0.12.0) | Accepted | The Supervisor's own validator, from its source of 24 December 2026 |
| Type check | 0 problems | pyright |
| Known security holes in the Python packages | None | pip-audit |
| Python packages for amd64 and aarch64 | All there | Downloaded with their checksums |
| AppArmor profile | Valid | apparmor_parser. Its rules weren't enforced on the test computer. |

## Real, and not real, in the lab

**Real in the whole-app test:** Home Assistant and its Wyoming, Ollama and HomeKit Bridge integrations, an automation, the official Wyoming and MCP libraries, a WebDAV server, encrypted backup files made with Home Assistant's own library, WebRTC video, and the cloudflared program.

**The small AI:** the engine is real. The model files had the right size and shape but random numbers in them, because Hugging Face couldn't be reached from the test computer. So speed and memory are real, and the quality of the answers is unknown.

**Stand-ins:** the Supervisor (with the permission rules and request checks from its real source), Ollama, go2rtc's web interface, the speech engines, the WireGuard app, and Home Assistant's actions to start and stop apps. The Cloudflare DNS API, Globalping, DNS over HTTPS, Kokoro, Frigate and the TURN server were only imitated in unit tests.

## Not confirmed yet

These may work, but there is no proof on this page yet.

- WireGuard over IPv6
- Restoring a real backup. In the lab the request was accepted, but nothing was restored.
- Pairing with an iPhone through HomeKit, a home with several of HomeLink's bridges, and notifications from HomeLink on a phone
- Changing real DNS records, real failover, and a real Tailscale connection
- Kokoro, Ollama on a server of your own, a graphics card, Frigate and coturn
- Running on aarch64
- Weeks of use without trouble

## Where the requirements stand

"Home" means that it works in a real home, "Lab" that it worked in the tests above. Version 1.0.0 comes when the list above is done.

| ID | Module | State |
|---|---|---|
| HL-01 | Dashboard | Home |
| HL-02 | Cloudflare | Home |
| HL-03 | Tailscale | Lab, with a stand-in app |
| HL-04 | Domains, DNS, TLS | Unit tests. Certificates are renewed by Cloudflare or your own server, not by HomeLink. |
| HL-05 | Failover | Unit tests |
| HL-06 | Backups | Home, without a real restore |
| HL-07 | Webhooks | Lab |
| HL-08 | Voice | Home, with Whisper and Piper |
| HL-09 | Graphics card | Lab, with made-up numbers |
| HL-10 | Ollama | Lab, with a stand-in server |
| (new) | TURN server | Home |
| (new) | WireGuard | Home, with a phone |
| (new) | Assistant | Home, with Qwen3 1.7B |
| HL-11 | MCP | Lab |
| HL-12 | HomeKit | Home for watching bridges, Lab for making them, without pairing |
| HL-13 | Phone apps | Home, the outside address |
| HL-14 | Cameras | Home, also on a public network |
| HL-15 | Security, record, alerts | Home, without alerts on a phone |
| HL-16 | Settings, moving, undo | Home for settings, Lab for the rest |

The requirements also ask for a mode for Home Assistant Container, without the Supervisor. That isn't built.
