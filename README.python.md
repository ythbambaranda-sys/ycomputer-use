# Ycomputer use

Type `@`, pick **Ycomputer use**, and your AI uses your Windows PC *live*: it sees the screen, clicks and types in any
app, and can watch along while you play or edit. It works with **Claude Code, Antigravity, Codex, Gemini CLI and
ChatGPT** (it is an MCP server), and it **never touches a virtual desktop you open for yourself**.

```powershell
git clone https://github.com/ythbambaranda-sys/ycomputer-use C:\ycomputer-use
cd C:\ycomputer-use
uv sync
powershell -ExecutionPolicy Bypass -File scripts\install.ps1
```

That sets it up in the AI apps it finds on your PC. More under [Install](#install) and [Type @](#type-).

> **Before you use it:** the AI really moves your mouse and types on your PC. Stay with it, and keep anything that matters
> (banking, passwords, work you haven't saved) off the desktop it works on. A web page or message on the screen can try to
> give the AI orders; the tool can't filter that out. **Ctrl+Alt+Esc** pauses the AI at any time, and so does moving your
> mouse.

## What "live" means here

Most computer-use setups work like a slideshow: screenshot → think → click → screenshot. This server gives the model a
live connection to the desktop instead:

| | |
|---|---|
| **Live structure, not just pixels** | `get_ui` / `find` read the real Windows accessibility tree (UI Automation): every button, field, menu item, link and list row with its current value and state (checked, expanded, focused, disabled) and a stable id. The model clicks `element=42`, not a guessed pixel. |
| **Every action reports what changed** | After a click or keystroke the server gives the app a moment to react (0.15 s, longer while it is still working) and returns what happened: windows or dialogs that opened or closed, what came to the front, where keyboard focus is now. Usually no follow-up screenshot is needed. Anything that happens later is told with the next step. |
| **Event feed and waiting** | A background monitor records window, focus, title, menu and dialog events as they happen. `get_events` returns everything since the model last looked; `wait_for` returns the moment a window, element or text appears or the screen stops changing, instead of polling with screenshots. |
| **Batching** | `batch` runs a whole sequence (click → type → Enter → wait for dialog) in one call. |
| **You watch it live** | A local live viewer (`http://127.0.0.1:8770/`) streams the agent desktop with click markers, shows every action as it happens, and has **Pause** and **Stop now** buttons. While the AI works, a click-through orange glow lights up the edges of the screen, also while it thinks about its next step. It is invisible to screenshots, so the model never sees it. |
| **Works without vision too** | Built-in Windows OCR (`read_text`) and the accessibility tree let text-only clients operate the PC. Screenshots can number every clickable element (`marks=true`). |
| **Text an app draws is clickable too** | Games, canvases and custom-drawn apps have no accessibility tree to search. `click(name="Play")` then finds the words on the screen with OCR and clicks their middle, and `find` says where they are. It refuses to guess when the words show in more than one place, and it allows for letters OCR mixes up ("0K" for "OK"). |
| **It can watch with you** | `watch` follows a video, a game or anything else on screen continuously, like someone in a screen share. The PC looks 30 times a second, and each call gives the AI everything since its last one, so nothing is missed while it writes. See [Watching live](#watching-live). |

## Your desktops stay yours

The server binds to **one virtual desktop**: the one your AI app's window is on (or the terminal's it runs in), or one
you choose with `--desktop`. That holds even if the AI app starts or restarts the server while you're on another
desktop. Open a new desktop with **Win+Ctrl+D**, or switch to any other, and:

- The agent's mouse and keyboard input stops, including in the middle of typing or dragging. Windows only delivers input
  to the desktop on screen, so the agent would otherwise be controlling *your* desktop. The server therefore re-checks
  which desktop is showing, and which window is in front, before every click and every 8 characters it types.
- The agent can't see that desktop: windows on other desktops are never listed or reported in events, and screenshots
  never capture your screen. While you're away, screenshots are rebuilt from the agent desktop's own windows instead.
- It can't launch apps (they would open on your desktop) or read or set the clipboard (it's shared across desktops).
- The shortcuts that would reveal or jump to other desktops (Win+Tab, Win+Ctrl+←/→/D/F4) are blocked for the agent.
- Task View shows all your desktops and can switch, add and close them, so the agent can't use its taskbar button. While
  you have Task View open, the agent can't see it and stands still.
- If you've set the taskbar or Alt+Tab to show the windows of *all* desktops (Settings > System > Multitasking >
  Desktops), the agent leaves that list alone. With Windows' default setting it can use both.
- When you switch back, the agent continues, and the event feed tells it you returned.

Optional: `--background-actions` lets the agent keep working on its own desktop while you're away, using UI Automation
only (press buttons, fill fields, toggle, select). Your desktop still never receives agent input.

## Watching live

Ask, for example, *"watch my edit and rate it out of 10"*, then press play. The AI calls `watch` again and again and
reacts as the video goes on. Each call returns everything that happened since the previous one:

- **A storyboard**: up to 12 pictures of the moments that matter, each labelled with its time in the video, on one image.
- **The edit, measured**: hard cuts to the hundredth of a second, fades (also to and from black or white), flashes and
  quick transitions, and how lively each shot is.
- **The sound, measured**: loudness, hits, a steady beat and its tempo, and which cuts land on the beat.
- **At the end**, `watch(stop=true)` gives the numbers of the whole video: length, cuts, shot lengths, cuts per 10 s,
  and how many cuts are on the beat compared with how many would be by chance.

It finds what is playing by itself: a video on a web page, in a player, in full screen, or in the preview of a video
editor, even while the editor's timeline scrolls along. It stays with the video it is watching. When you pause and work
on the timeline, it is shown your window instead, and when you play on, the video's clock continues where it stopped.
The times are the video's own: the clock stands still in a pause and starts again when you replay from the start. To
watch something particular, the AI can pin a window (`window="..."`) or a part of the screen.

The AI runs a few seconds behind, because it has to write its reactions, but without gaps. Its short reactions (`say`)
can appear as captions at the bottom of the screen, so you don't have to look at the chat. While it watches, a faint red
glow and "AI is watching" show along the monitor's edges; like the orange glow, they never show up in its pictures.
`replay_from` / `replay_to` let it look at a moment again, picture by picture, for about the last minute.

What it can't do:

- **It measures the sound but doesn't hear it**, so it can't judge the choice of music or understand speech.
- **Protected video** (Netflix and the like) and games in **exclusive full screen** are black for every screen recorder.
  Switch games to borderless windowed.
- A very subtle jump cut in shaky footage can be missed.
- It watches one monitor at a time (`monitor=N` picks another).

Privacy: nothing is written to disk. The pictures stay in memory (about the last minute) and are dropped when watching
stops, and the sound itself is never recorded or sent, only its levels. The usual rules apply: nothing is watched while
you are on another desktop, in Task View or on a secure screen, or while you have paused the agent. Watching also ends by
itself when the AI hasn't asked for 60 seconds. `--no-sound` turns off the sound measurement.

On the test PC (one 1680x1050 monitor), watching took 28-30 looks a second, about 40% of one CPU core while something
moved and about 60 MB of memory, and each report took 0.1-0.3 s to put together. On a test edit with 31 known cuts it
found 29, 95% of them within about 0.02 s, and no wrong ones.

Tip: when your client first asks whether to allow `watch`, allow it for the session (or always). Otherwise it asks before
every look. In Claude Code you can also add `"mcp__ycomputer-use__watch"` to `permissions.allow` in your settings.

## Install

You need Windows 10 or 11, [git](https://git-scm.com/) and [uv](https://docs.astral.sh/uv/) (`winget install
astral-sh.uv`; it fetches Python 3.10+ by itself).

```powershell
git clone https://github.com/ythbambaranda-sys/ycomputer-use C:\ycomputer-use
cd C:\ycomputer-use
uv sync
powershell -ExecutionPolicy Bypass -File scripts\install.ps1
```

Any folder will do. The examples below use `C:\ycomputer-use`. The last line sets it up in every one of these apps it
finds: Claude Code, Antigravity, Codex and Gemini CLI. To choose, add `-ClaudeCode`, `-Antigravity`, `-Codex` or
`-Gemini`. It copies a file that is already there to `*.bak` before it changes it. What it does for each app, and how to
do that by hand, is under [Connect your AI](#connect-your-ai).

Self-test without moving your mouse:

```powershell
uv run python scripts\selftest.py
```

Full tests with real typing, clicking and desktop switching (about two minutes with your hands off the PC):

```powershell
uv run python scripts\selftest.py --interactive --desktop-test --wait-idle 25
```

With `--wait-idle 25` the test starts by itself once you haven't touched the mouse or keyboard for 25 seconds. It only
ever types into its own throwaway windows (and adds 7 + 5 in Calculator), never into your apps or files. The desktop test
opens a temporary virtual desktop with a "trap" window on it that records any keystroke or click that reaches it, opens
Task View twice, and closes that desktop again at the end. Start it from your last desktop.

## Type @

Open the AI app **on the virtual desktop you want the AI to control**, then:

| App | How you call it |
|---|---|
| **Claude app** (Code tab) | Start a new local session, type `@` and pick **Ycomputer use** before your first message. The whole session then works with it. |
| **Claude Code** in a terminal | Type `@` and pick **Ycomputer use (agent)**: it does that task and reports back. Or start with `claude --agent "Ycomputer use"`, and the whole session works with it. |
| **Antigravity** | Type `@ycom` and pick **Ycomputer use**, or type `/ycomputer-use`. |
| **Gemini CLI** | Type `@ycom` and pick `ycomputer-use:ycomputer://desktop`. |
| **Codex** in the ChatGPT app | Type `@` in a new chat and pick **Ycomputer use** under Plugins. |
| **Codex in a terminal, ChatGPT on the web** and others | Just ask: "use Ycomputer use to ...". |

## Connect your AI

`scripts\install.ps1` does all of this for you, except ChatGPT and the apps at the end. The command is the same in every
app:

```
C:\ycomputer-use\.venv\Scripts\ycomputer-use.exe
```

### Claude Code

The script copies [`apps/claude/ycomputer-use.md`](apps/claude/ycomputer-use.md) to `%USERPROFILE%\.claude\agents`, with
the command above in place of `{{COMMAND}}`. That is an agent that brings its own tool, so the tool only runs in sessions
where you pick it with `@`. To remove it, delete the file.

To have it in every session instead, without `@`:

```powershell
claude mcp add ycomputer-use --scope user -- C:\ycomputer-use\.venv\Scripts\ycomputer-use.exe
```

### Gemini CLI

Add to `%USERPROFILE%\.gemini\settings.json`:

```json
{
  "mcpServers": {
    "ycomputer-use": {
      "command": "C:\\ycomputer-use\\.venv\\Scripts\\ycomputer-use.exe",
      "timeout": 600000
    }
  }
}
```

Check with `/mcp` inside Gemini CLI.

### Antigravity (Google)

Add to `%USERPROFILE%\.gemini\config\mcp_config.json`. The **Copy Config File Path** button under **Plugins →
Installed → MCP Servers** shows this path:

```json
{
  "mcpServers": {
    "ycomputer-use": {
      "command": "C:\\ycomputer-use\\.venv\\Scripts\\ycomputer-use.exe",
      "args": []
    }
  }
}
```

For `@`, copy the folder [`apps/antigravity/ycomputer-use`](apps/antigravity/ycomputer-use) to
`%USERPROFILE%\.gemini\config\plugins`.

Antigravity reads both only when it starts. Quit it completely (close its window) and open it again; ycomputer-use
then shows under **MCP Servers**. Antigravity asks before every tool call. For the read-only tools (`status`,
`list_windows`, `get_ui`, `find`, `read_text`), "Yes, and always allow in this conversation" saves a lot of clicks.

### Codex, also in the ChatGPT app (OpenAI)

The script adds a plugin, which brings the tool with it. By hand:

1. Copy the folder [`apps/codex/ycomputer-use`](apps/codex/ycomputer-use) to `%USERPROFILE%\.codex\plugins`. In the
   copy's `.mcp.json`, put the command above in place of `{{COMMAND}}`, with every `\` doubled.
2. Put it on your personal plugin list, `%USERPROFILE%\.agents\plugins\marketplace.json`:
   ```json
   {
     "name": "personal",
     "interface": { "displayName": "Personal" },
     "plugins": [
       {
         "name": "ycomputer-use",
         "source": { "source": "local", "path": "./.codex/plugins/ycomputer-use" },
         "policy": { "installation": "AVAILABLE", "authentication": "ON_INSTALL" },
         "category": "Productivity"
       }
     ]
   }
   ```
3. Install it. Without the `codex` command, open **Plugins** in the ChatGPT app, look for your personal plugins and press
   **+** at **Ycomputer use** instead.
   ```powershell
   codex plugin add ycomputer-use@personal
   ```

Then close the ChatGPT app completely and open it again. `codex plugin remove ycomputer-use@personal` takes it out again.

The Codex extension for VS Code has no plugins. There, add just the tool, and allow long waits with `tool_timeout_sec = 600`
under `[mcp_servers.ycomputer-use]` in `%USERPROFILE%\.codex\config.toml`:

```powershell
codex mcp add ycomputer-use -- C:\ycomputer-use\.venv\Scripts\ycomputer-use.exe
```

### ChatGPT (developer mode)

ChatGPT only connects to **remote HTTPS** MCP servers, so you run the server in HTTP mode and expose it with a tunnel.

1. Start the server. It prints a secret token and the URL to use:
   ```powershell
   C:\ycomputer-use\.venv\Scripts\ycomputer-use.exe --transport http --port 8790
   ```
2. Expose it over HTTPS. For example, with Cloudflare's free quick tunnel (`winget install Cloudflare.cloudflared`):
   ```powershell
   cloudflared tunnel --url http://localhost:8790
   ```
3. In ChatGPT: **Settings → Apps & Connectors → Advanced → Developer mode**, then **Create connector** with the URL
   `https://<your-tunnel-host>/mcp/<token>` and authentication set to *No authentication*. The secret token in the URL is
   the authentication.

> The token is the key to your desktop: anyone who has it can control the agent desktop. Don't share the URL. Stop the
> tunnel when you're done, and restart the server to get a new token (or pin one with `--token`). The live viewer is
> never exposed through the tunnel; it only listens on 127.0.0.1.

Any other client that speaks Streamable HTTP can use `http://127.0.0.1:8790/mcp` with the header
`Authorization: Bearer <token>`.

### Claude Desktop, Cursor, VS Code and others

Use the same stdio command in their MCP config, for example `claude_desktop_config.json`:

```json
{ "mcpServers": { "ycomputer-use": { "command": "C:\\ycomputer-use\\.venv\\Scripts\\ycomputer-use.exe" } } }
```

## Tools

| Tool | What it does |
|---|---|
| `status` | Bound desktop and whether it's on screen, pause state, monitors, viewer URL, safety settings |
| `list_windows` | Windows on the agent desktop, front to back |
| `get_ui` | Live accessibility tree of a window: controls and drawing surfaces (a canvas, picture or game view) with ids, values, states, positions |
| `find` | Search all agent windows (and the taskbar) for elements by text and/or role; if none matches, where that text is drawn on screen (OCR) |
| `screenshot` | Image of the agent desktop; `marks=true` numbers clickable elements and drawing surfaces, but not a window's own buttons or scrollbar parts (each number sits where it hides no label, the rows of a list in one column), `grid=true` adds a grid; `window=` shows just one window at up to its real size, even where other windows cover it or while you're on another desktop |
| `zoom` | Full-resolution close-up of a region |
| `read_text` | Windows OCR of the screen, a region or a window (a window is read even where other windows cover it) |
| `get_events` | Live event feed: windows opened/closed, focus, titles, menus, dialogs, desktop switches |
| `wait_for` | Wait for: screen stable or changed, window open/closed, element present/gone, text on screen, title, any event, user idle, desktop back, resumed |
| `click` | By element id, by visible name (or text the app draws, read by OCR), or at x,y; with `window=`, x,y are pixels of that window's own picture (from `screenshot(window=...)`); any button, double/triple click, modifier keys |
| `type_text` | Real keyboard typing (any Unicode), optionally into an element, clear first, press Enter |
| `press_keys` | Shortcuts and sequences: `ctrl+s`, `alt+f4`, `win+r`, `ctrl+a, delete` |
| `scroll`, `drag`, `move_mouse` | Wheel scrolling, drag-and-drop (each end by element id or x,y: `drag(element=12, to_element=30)`), hover |
| `element_action` | UI Automation without the mouse: invoke, toggle, select, expand/collapse, focus, set_value, scroll, read |
| `window_action` | Focus, minimize, maximize, restore, close, move, resize |
| `launch` | Open apps (including Start-menu names), files, folders or URLs, and wait until the window has its controls (a Store app's too, which moves into its window a moment later) |
| `clipboard` | Get or set clipboard text |
| `batch` | Run many actions in one call. Each step names its tool, for example `{"tool": "element_action", "action": "toggle", "element": 4}`, and every step is checked before the first one runs. To check the result, end with `{"tool": "read_text", "window": "..."}` for just the words in that window (cheapest), or `{"tool": "screenshot", "window": "..."}` for a picture of just that window (up to 3 screenshot steps) |
| `watch` | Watch live: each call returns a storyboard, cut times, fades, flashes, shot pace and sound measurements since the last call; captions (`say`), replay, and the numbers of the whole video at the end |

Coordinates are pixels of the latest full screenshot, which is downscaled to at most 1280×800 by default. The server
converts them to real screen pixels, including on high-DPI and multi-monitor setups. `click(window=..., x, y)` takes the
pixels of that window's own picture instead, even if the window has moved since; if it has changed size, it asks for a new
picture.

## Safety controls

- **Pause hotkey, Ctrl+Alt+Esc:** pauses or resumes the agent from anywhere. If several AI clients are connected (say
  Claude Code and Codex), one press stops all of them. Change it with `--pause-hotkey`.
- **Take over by touching the mouse or keyboard:** physical input stops the current action, and the agent waits until
  you've been idle for 2 seconds. Only the *time* of your input is recorded, never which keys.
- **Never types into a window it hasn't looked at:** if you (or a popup) changed what's in front since the agent last
  looked, its next keystrokes or pixel click are refused and it is told what is there now. So a chat you opened while it
  was thinking doesn't receive its text.
- **Live viewer:** Pause, Resume and **Stop now** buttons, plus a timeline of every action, including refused ones.
- **AI client protected:** the agent refuses to type or click into the terminal or chat window it's being driven from.
- **Admin windows:** Windows blocks input into elevated windows; the agent is told so instead of failing silently.
- **Secure screens:** UAC prompts and the lock screen are never touched.
- **One driver at a time:** a system-wide lock stops two AI clients from moving the mouse at once.
- **Read-only mode:** with `--read-only` the AI can look but not act. `watch` only looks, so it works in this mode too.
- **Watching stops with you:** the pause hotkey, another desktop, Task View and secure screens stop `watch` as well, and
  nothing from that time is kept.

## Options

Every option can also be set as an environment variable `YCU_<NAME>`, for example `YCU_BACKGROUND_ACTIONS=1`.

| Flag | Default | |
|---|---|---|
| `--desktop` | `auto` | Desktop to bind to: `auto` (the one your AI app or terminal is on), `current` (the one on screen at startup), a number (`2`), a name, or a GUID |
| `--background-actions` | off | Allow UI Automation actions on the agent desktop while you're on another desktop |
| `--transport` | `stdio` | `http` for ChatGPT and remote clients |
| `--port` / `--host` / `--token` | 8790 / 127.0.0.1 / random | HTTP mode settings |
| `--viewer` / `--viewer-port` | on / 8770 | Live viewer (127.0.0.1 only); the next free port is used if 8770 is taken |
| `--overlay` | `active` | On-screen glow along the screen's edges: `active` (orange while the AI works, a faint red while it watches), `always`, `off` |
| `--overlay-seconds` | 60 | How long the orange glow stays on after the AI's last step. It may only be thinking about the next one, and nothing tells the server when it is finished. If you press stop in the AI app during a step, the glow goes off at once |
| `--sound` / `--no-sound` | on | Measure the sound while watching (levels, hits, beat). The sound itself is never recorded or sent |
| `--max-width` / `--max-height` | 1280 / 800 | Screenshot size sent to the model |
| `--image-format` | `png` | `png` or `jpeg` |
| `--takeover-seconds` | 2.0 | How long the agent waits after your last physical input |
| `--pause-hotkey` | `ctrl+alt+esc` | Global pause/resume hotkey (`""` to disable) |
| `--read-only` | off | Observe-only mode |

Logs are in `%LOCALAPPDATA%\ycomputer-use\logs`.

## Troubleshooting

- **"BLOCKED: the user is on another virtual desktop"**: switch back to the desktop where you started your AI client,
  or ask it to `wait_for(condition='desktop_active')`.
- **"BLOCKED: Task View is open"**: close it (Esc); the agent then continues.
- **"BLOCKED: the user is using the mouse/keyboard"**: take your hands off the mouse and keyboard for a moment.
- **"BLOCKED: The window in front changed since your last look"** or **"The screen changed..."**: working as intended.
  The AI looks again and repeats the action if the new window is really where it belongs.
- **An app the AI started opened on your desktop**: that happens if you switch desktops in the seconds while the app is
  still loading, because Windows opens new windows on the desktop you're looking at. The agent can't see or touch that
  window; move it back with Task View (Win+Tab) if you want the agent to use it.
- **An app shows no elements in `get_ui`**: some apps (games, some Electron or WinUI apps) expose little or no
  accessibility information, or stop responding to it. Use `screenshot` with coordinates, or `read_text`. Text an app
  draws itself (a canvas, a game, a video) is never in that tree, so `read_text(window="...")` is the way to read it,
  and `click(name="...")` clicks it (by OCR). The server skips windows that hang for a while, so one stuck app doesn't
  slow everything down.
- **Clicks do nothing in an admin app**: run your AI client as administrator, or do that step yourself.
- **Games with anti-cheat** may ignore synthetic input.
- **Port 8790 or 8770 is busy**: pick another with `--port` or `--viewer-port`.
- **While watching, the AI sees a black picture**: the video is protected or the game runs in exclusive full screen.
  Use the game's borderless windowed mode; protected video can't be watched.
- **It watches the wrong thing**: tell it which window, and it calls `watch(window="...")`.

## Development

```powershell
uv run pytest                                  # unit tests: schemas, key parsing, typing, safety rules
uv run python scripts\selftest.py              # end-to-end over stdio with a real MCP client (read-only)
```

After changing the code, reconnect the server in your AI client (or restart the client): a running server keeps using
the version it started with.

Layout: `tools.py` (tool registry and schemas), `stdio_server.py` (dependency-free stdio transport with an instant
handshake), `server.py` (transports, HTTP via the MCP SDK), `engine.py` (tool behaviour), `guard.py` (safety rules),
`vdesktop.py` (virtual desktops), `uia.py` (UI Automation), `events.py` (live events, takeover, hotkey),
`inputs.py` (SendInput), `capture.py` (screenshots), `ocr.py` (Windows OCR, word by word, and finding text in it),
`viewer.py` (live viewer), `overlay.py` (on-screen glow and
captions), `watch.py` (the `watch` tool), `recorder.py` (looks at the screen 30 times a second while watching),
`footage.py` (finds the video and its exact frame, its cuts and fades, and picks the storyboard), `sound.py` (loudness,
hits and tempo). `apps/` holds what makes it come up on `@` in Claude Code, Antigravity and Codex, and `scripts/install.ps1` puts
it in place.

## License

[MIT](LICENSE)
