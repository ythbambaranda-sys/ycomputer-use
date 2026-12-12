"""Command-line / environment configuration.

Every option can be given as a flag or as an environment variable named
YCU_<OPTION> (for example YCU_BACKGROUND_ACTIONS=1), which is handy in MCP
client config files that only let you set env vars.
"""

from __future__ import annotations

import argparse
import os
from dataclasses import dataclass


def _env(name: str, default):
    return os.environ.get("YCU_" + name.upper(), default)


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get("YCU_" + name.upper())
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Config:
    transport: str = "stdio"
    host: str = "127.0.0.1"
    port: int = 8790
    token: str = ""
    desktop: str = "auto"
    background_actions: bool = False
    viewer: bool = True
    viewer_port: int = 8770
    overlay: str = "active"
    overlay_seconds: float = 60.0
    max_width: int = 1280
    max_height: int = 800
    image_format: str = "png"
    takeover_seconds: float = 2.0
    pause_hotkey: str = "ctrl+alt+esc"
    read_only: bool = False
    sound: bool = True
    log_level: str = "INFO"


def default_log_path() -> str:
    base = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "ycomputer-use", "logs")
    os.makedirs(base, exist_ok=True)
    return os.path.join(base, f"server-{os.getpid()}.log")


def load(argv: list[str] | None = None) -> Config:
    p = argparse.ArgumentParser(
        prog="ycomputer-use",
        description="Ycomputer use: lets an AI use this Windows PC live, over MCP (Claude Code, Antigravity, Codex, "
                    "Gemini CLI, ChatGPT).",
    )
    p.add_argument("--transport", choices=["stdio", "http"], default=_env("transport", "stdio"),
                   help="stdio for local clients (Claude Code, Gemini CLI, Codex); http for ChatGPT / remote clients")
    p.add_argument("--host", default=_env("host", "127.0.0.1"), help="HTTP bind address (default 127.0.0.1)")
    p.add_argument("--port", type=int, default=int(_env("port", 8790)), help="HTTP port (default 8790)")
    p.add_argument("--token", default=_env("token", ""),
                   help="Secret for HTTP mode. Clients send it as 'Authorization: Bearer <token>' or use the URL /mcp/<token>. "
                        "Generated and printed if omitted.")
    p.add_argument("--desktop", default=_env("desktop", "auto"),
                   help="Virtual desktop the agent is bound to: 'auto' (the one the window of the AI app or terminal that "
                        "started the server is on; else the one on screen), 'current' (the one on screen at startup), a number "
                        "(1 = first), a desktop name, or a GUID. The agent never controls any other desktop.")
    p.add_argument("--background-actions", action=argparse.BooleanOptionalAction,
                   default=_env_bool("background_actions", False),
                   help="Allow UI Automation actions (invoke/set_value/toggle...) on the agent desktop's windows while the user "
                        "is on another desktop. Mouse/keyboard input is never sent to another desktop either way.")
    p.add_argument("--viewer", action=argparse.BooleanOptionalAction, default=_env_bool("viewer", True),
                   help="Serve the live viewer (screen stream + action log + pause/stop) on 127.0.0.1")
    p.add_argument("--viewer-port", type=int, default=int(_env("viewer_port", 8770)), help="First port to try for the viewer")
    p.add_argument("--overlay", choices=["active", "always", "off"], default=_env("overlay", "active"),
                   help="On-screen glow along the screen's edges while the AI controls the desktop or watches it "
                        "(never appears in screenshots)")
    p.add_argument("--overlay-seconds", type=float, default=float(_env("overlay_seconds", 60.0)),
                   help="How long the glow stays on after the AI's last step: it may only be thinking about the next one, "
                        "and nothing tells the server when it is finished")
    p.add_argument("--max-width", type=int, default=int(_env("max_width", 1280)), help="Max screenshot width sent to the model")
    p.add_argument("--max-height", type=int, default=int(_env("max_height", 800)), help="Max screenshot height sent to the model")
    p.add_argument("--image-format", choices=["png", "jpeg"], default=_env("image_format", "png"))
    p.add_argument("--takeover-seconds", type=float, default=float(_env("takeover_seconds", 2.0)),
                   help="After you physically touch the mouse/keyboard, the agent waits this long before acting again")
    p.add_argument("--pause-hotkey", default=_env("pause_hotkey", "ctrl+alt+esc"),
                   help="Global hotkey that pauses/resumes the agent ('' to disable)")
    p.add_argument("--read-only", action=argparse.BooleanOptionalAction, default=_env_bool("read_only", False),
                   help="Observe-only mode: the AI can see the agent desktop but every action is refused")
    p.add_argument("--sound", action=argparse.BooleanOptionalAction, default=_env_bool("sound", True),
                   help="While the AI watches live, also measure what the PC plays (loudness, beats, whether cuts are on them). "
                        "The sound itself is never recorded or sent.")
    p.add_argument("--log-level", default=_env("log_level", "INFO"), choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    a = p.parse_args(argv)
    return Config(**vars(a))
