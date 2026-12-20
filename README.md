# Ycomputer use for Windows

A native Rust MCP server that lets an AI client inspect and operate one Windows virtual desktop. The binary embeds the tool catalog, key names and viewer. Python and uv are unnecessary for the Rust build and runtime.

## Download or build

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

## Install in clients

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

## Verification and migration status

```powershell
cargo fmt --check
cargo clippy --release --all-targets --locked -- -D warnings
cargo test --release --locked
cargo test --release --locked --test server interactive_read_only -- --ignored
```

The last command requires an unlocked interactive Windows session. It exercises screenshots, UI Automation, OCR and watching in memory. It also verifies that a click request is refused. The other tests cover protocol handling, cancellation, argument checks, keyboard shortcuts, image encoding, Windows pipes and HTTP authentication.

The Rust port implements the 21 tool names. It has not been verified against every behavior of the [original Python server](README.python.md). The Python source, tests and development files remain available for comparison. The installer now targets Rust. The original Python installation instructions describe the older release.

Known differences include conservative taskbar blocking, exact OCR line matching for named clicks, simpler shell launching and event summaries, and a primary-monitor viewer. Watch uses a monitor or a specified window. It does not automatically locate the playing video or guarantee a frame rate. Motion, beat and transition values are estimates. Test write operations in a disposable session before relying on them.

## License

[MIT](LICENSE)
