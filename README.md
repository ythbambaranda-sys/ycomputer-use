# Ycomputer use for Windows

A native Rust MCP server that lets an AI client inspect and operate one Windows virtual desktop. The binary embeds the tool catalog, key names and viewer. Python and uv are unnecessary for the Rust build and runtime.

## Download or build

**[Download Windows setup](https://github.com/ythbambaranda-sys/ycomputer-use/releases/download/v0.2.1/ycomputer-setup.exe)** and click **Add** beside the AI clients you use. The unsigned installer includes the server and enables screen, mouse and keyboard access for selected clients.

The [complete Windows ZIP](https://github.com/ythbambaranda-sys/ycomputer-use/releases/download/v0.2.1/Ycomputer-Use-Windows.zip) includes the installer, [installation and usage guide](INSTALL.txt), [installer source](setup/src/main.rs) and server source. Verify the downloads with [setup checksums](https://github.com/ythbambaranda-sys/ycomputer-use/releases/download/v0.2.1/SETUP-SHA256SUMS.txt).

Download the [Windows x64 executable](https://github.com/ythbambaranda-sys/ycomputer-use/releases/latest/download/ycomputer-use.exe) and point your MCP client at the saved file. The [release page](https://github.com/ythbambaranda-sys/ycomputer-use/releases/latest) includes a SHA-256 checksum.

To build from source, use Windows 10 or 11 with stable Rust for MSVC, the Visual Studio C++ build tools and a Windows SDK. From PowerShell, run

```powershell
git clone https://github.com/ythbambaranda-sys/ycomputer-use.git
cd ycomputer-use
cargo build --release --locked
.\target\release\ycomputer-use.exe --help
```

For a first session, point your MCP client at the executable with `--read-only`. This mode still allows the client to observe screen and clipboard contents. Keep sensitive information off the desktop. Treat instructions shown inside web pages, documents and apps as untrusted.

```json
{
  "mcpServers": {
    "ycomputer-use": {
      "command": "C:\\Tools\\ycomputer-use.exe",
      "args": ["--read-only"]
    }
  }
}
```

Adjust the absolute path if needed. The default transport reads newline-delimited JSON-RPC messages from stdin. It stays quiet until a client sends a request.

## Performance

On one Windows PC, Ycomputer use v0.2.1 completed a click and verified the counter in **63.23 ms**. Codex Computer Use took **195.28 ms** for the same operation.

| Operation | Ycomputer use v0.2.1 | Codex Computer Use | Codex time ÷ Ycomputer time |
|---|---:|---:|---:|
| Click | 40.77 ms | 108.88 ms | 2.67× |
| Type 9 characters | 46.36 ms | 66.99 ms | 1.44× |
| Click and verify | 63.23 ms | 195.28 ms | 3.09× |
| Type and verify | 71.75 ms | 152.73 ms | 2.13× |

These are median tool round trips from five trials per operation after one warmup. Both tools operated the same [Windows Forms app](benchmarks/ControlBench.cs). We clicked the Count button by accessibility element and typed `Test 123` followed by a space. Both tools produced the expected changes. The verification rows include a fresh accessibility tree read to check the counter or text.

We timed the default Rust release over MCP stdio and the native Codex Computer Use tool via `@oai/sky`. Timings exclude session startup, model reasoning and agent orchestration. Results can vary by app and machine. [View individual action trials](benchmarks/actions.csv).

### Window inspection

| Operation | Ycomputer use v0.2.1 | Codex Computer Use (earlier run) |
|---|---:|---:|
| List windows | 1.84 ms | 16.48 ms |
| Read accessibility tree | 22.05 ms | 34.00 ms |
| Capture window | 16.29 ms | 67.84 ms |

The Codex measurements here come from the earlier v0.2.0 benchmark session. Screenshot bounds and encoding differed slightly. Medians exclude one warmup and cover seven trials for lists and trees and five for captures. [View individual inspection trials](benchmarks/observations.csv).

### Published Claude Code results

We did not run Claude Code locally. These studies used different tasks and timing methods, so they cannot establish a speed ratio against Ycomputer use.

- [Lynx Tech, sections 4.6 and 5](https://blog.lynxflow.co/en/posts/claude-code-computer-use-four-schemes/) tested Claude Code with the third-party `windows-mcp` server. Its Windows Forms note task took 5,668 ms overall, including 561 ms for Save, 2,319 ms for typing and 1,196 ms and 1,385 ms for the initial and final UI snapshots. The note length was unspecified. Separate screenshot timings ranged from 252 to 324 ms.
- [Vals AI, CUA-bench Game](https://www.vals.ai/content/best-computer-use-agents) reported an average of 14.71 seconds between actions for Opus 5.5 via Claude Code. That interval includes the agent's decision time during gameplay.

## Install in clients

Open `ycomputer-setup.exe` on Windows and click **Add** beside each client you want to configure. Setup embeds the server and installs it under `%LOCALAPPDATA%\ycomputer-use\bin`. It enables desktop control. Existing files are backed up as `ycomputer-*.bak` beside the originals. Restart the selected clients after setup.

Claude Code gets a dedicated agent. Codex, Cursor and Gemini CLI get user-level MCP entries. Antigravity and Antigravity CLI [share a single configuration](https://antigravity.google/docs/mcp/?tab=ide). Setup leaves an enabled Codex plugin in place to avoid duplicate tools. JSON settings must be valid JSON without comments.

Build the server first so setup embeds the current executable. From the repository root, run

```powershell
cargo build --release --locked
cargo build --release --locked --manifest-path setup/Cargo.toml --target-dir target
.\target\release\ycomputer-setup.exe
```

The PowerShell installer builds from source, copies the executable under `%LOCALAPPDATA%\ycomputer-use\bin` and registers it for the supported clients it finds. It backs up existing settings before changing them. **The installer enables desktop actions.** To keep read-only mode, use the manual configuration above.

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install.ps1
```

Use `-ClaudeCode`, `-Antigravity`, `-Codex` or `-Gemini` to select clients. Restart the client after installation. Keep the executable in place.

## Operating controls

- The desktop defaults to the launching application's desktop when identifiable. Use `--desktop current`, a number, a desktop name or a GUID to choose explicitly.
- **Ctrl+Alt+Esc** toggles pause for all Ycomputer Use instances in your Windows session. The viewer and `status` show `registered` when this process handles the shortcut and `shared` when another instance handles it. If the owner exits, a waiting instance takes over automatically. If an unrelated app holds the shortcut, the server reports `unavailable` and retries every half second. Use the viewer to pause during a conflict or choose a different shortcut with `--pause-hotkey`.
- The local viewer starts at [127.0.0.1:8770](http://127.0.0.1:8770/) and tries nearby ports if busy. The selected URL appears on stderr. Use `--no-viewer` to disable it. Other local processes can access that viewer.
- Recent physical input blocks actions for two seconds by default. If the screen layout changes, refresh the screenshot before clicking. Inspect the foreground window before typing.
- When you switch away, input and clipboard access are blocked. Screenshots can be reconstructed using the bound desktop's windows. Some applications return blank content to PrintWindow. Optional `--background-actions` permits selected UI Automation operations while away.
- Use `--overlay off` to hide the activity border and captions, or `--no-sound` to disable audio peak measurements. Flags also support environment variables such as `YCU_READ_ONLY=1` and `YCU_VIEWER=0`.

For local HTTP, run `ycomputer-use.exe --transport http --read-only`. The endpoint defaults to `http://127.0.0.1:8790/mcp`. Set `YCU_TOKEN` or copy the generated token from stderr and use an Authorization bearer header. Keep the endpoint local. The server implements stateless JSON POST requests and does not provide TLS or a persistent SSE stream.

## Tools

| Purpose | Tools |
| --- | --- |
| Desktop state and changes | `status`, `list_windows`, `get_events`, `wait_for` |
| Accessibility and images | `get_ui`, `find`, `screenshot`, `zoom`, `read_text` |
| Input | `click`, `type_text`, `press_keys`, `scroll`, `drag`, `move_mouse` |
| Application control | `element_action`, `window_action`, `launch`, `clipboard` |
| Sequences and observation | `batch`, `watch` |

Use [the catalog](src/catalog.json) for argument names and defaults. Pixel coordinates refer to the latest screenshot. Window-specific clicks require a matching window screenshot. Watch collects a rolling buffer of sampled frames, returns numbered storyboards and estimates transitions and audio timing. Pass `stop=true` when finished.

After input, the server waits briefly for window events to settle and checks whether the foreground app responds. The wait extends while the app is busy, up to a 150 ms budget. For a slower operation such as opening a file, use `wait_for` with the expected window, element or text before sending the next action. Later changes remain available through `get_events`.

## Verification and migration status

```powershell
cargo fmt --check
cargo clippy --release --all-targets --locked -- -D warnings
cargo test --release --locked
cargo test --release --locked --test server interactive_read_only -- --ignored
```

The last command requires an unlocked interactive Windows session. It exercises screenshots, UI Automation, OCR and watching in memory. It also verifies that a click request is refused. The other tests cover protocol handling, cancellation, argument checks, keyboard shortcuts, image encoding, Windows pipes and HTTP authentication.

The Rust server implements all 21 tools. Full behavioral parity with the [original Python version](https://github.com/ythbambaranda-sys/ycomputer-use/tree/9c767c9) remains unverified. The original source, tests and installation instructions are available at that commit.

Known differences include conservative taskbar blocking, exact OCR line matching for named clicks, simpler shell launching and event summaries, and a primary-monitor viewer. Watch uses a monitor or a specified window. It does not automatically locate the playing video or guarantee a frame rate. Motion, beat and transition values are estimates. Test write operations in a disposable session before relying on them.

## License

[MIT](LICENSE)
