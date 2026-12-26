from .ai import Gpu, Mcp, Ollama
from .assistant import Assistant
from .backups import Backups
from .cameras import Cameras
from .home import Companion
from .homekit import HomeKit
from .network import Domains, Tailscale
from .remote import Failover, Tunnel
from .system import Administration, Diagnostics, Security
from .turn import Turn
from .voice import Voice
from .webhooks import Webhooks
from .wireguard import WireGuard

ALL = (Tunnel, Failover, WireGuard, Tailscale, Domains, Backups, Assistant, Ollama, Gpu, Mcp, Voice, HomeKit, Companion, Cameras, Turn, Webhooks, Security, Diagnostics, Administration)
TABS = (("overview", "Overview"), ("remote", "Remote access"), ("networking", "Networking"), ("backups", "Backups"), ("ai", "AI"), ("voice", "Voice"),
        ("homekit", "HomeKit and phones"), ("cameras", "Cameras"), ("webhooks", "Webhooks"), ("security", "Security"), ("diagnostics", "Diagnostics"), ("administration", "Administration"))
