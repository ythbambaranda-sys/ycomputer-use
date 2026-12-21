#![windows_subsystem = "windows"]
use anyhow::{Context, Result, ensure};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    env, fs,
    io::Write,
    path::{Path, PathBuf},
};
use tempfile::NamedTempFile;
use toml_edit::{DocumentMut, Table, value};

const SERVER: &[u8] = include_bytes!("../../target/release/ycomputer-use.exe");
const NAME: &str = "ycomputer-use";
const CLIENTS: [(&str, &str); 5] = [
    (
        "Claude Code",
        "Start a new session and select @Ycomputer use.",
    ),
    ("Codex", "Restart Codex and check MCP servers in Settings."),
    (
        "Cursor",
        "Restart Cursor and enable the server in Tools & MCP.",
    ),
    (
        "Antigravity + Antigravity CLI",
        "Restart Antigravity or run /mcp in the CLI. Both share this setting.",
    ),
    ("Gemini CLI", "Restart Gemini CLI and run /mcp."),
];

fn install_binary(base: &Path) -> Result<PathBuf> {
    let digest = format!("{:x}", Sha256::digest(SERVER));
    let dir = base
        .join(NAME)
        .join("bin")
        .join(digest[..16].to_uppercase());
    fs::create_dir_all(&dir)?;
    let exe = dir.join("ycomputer-use.exe");
    if !exe.exists() {
        let mut tmp = NamedTempFile::new_in(&dir)?;
        tmp.write_all(SERVER)?;
        tmp.persist_noclobber(&exe)?;
    }
    ensure!(
        fs::read(&exe)? == SERVER,
        "Installed server failed verification"
    );
    Ok(exe)
}

fn updated(index: usize, old: &str, exe: &str) -> Result<String> {
    let text = old.trim_start_matches('\u{feff}');
    if index == 0 {
        return Ok(include_str!("../../apps/claude/ycomputer-use.md")
            .replace("{{COMMAND}}", &exe.replace('\'', "''")));
    }
    if index == 1 {
        let mut config = text.parse::<DocumentMut>()?;
        if let Some(plugins) = config.get("plugins").and_then(|v| v.as_table_like()) {
            ensure!(
                !plugins.iter().any(|(k, v)| k.starts_with("ycomputer-use@")
                    && v.get("enabled").and_then(|e| e.as_bool()) != Some(false)),
                "Ycomputer use is already installed as a Codex plugin. Use @Ycomputer use in a new chat."
            );
        }
        let servers = config
            .entry("mcp_servers")
            .or_insert(toml_edit::Item::Table(Table::new()))
            .as_table_mut()
            .context("Expected an MCP server table")?;
        let entry = servers
            .entry(NAME)
            .or_insert(toml_edit::Item::Table(Table::new()))
            .as_table_mut()
            .context("Expected a local server table")?;
        ensure!(!entry.contains_key("url"), "A remote server has this name");
        entry["command"] = value(exe);
        return Ok(config.to_string());
    }
    let mut config: Value = if text.trim().is_empty() {
        json!({})
    } else {
        serde_json::from_str(text)?
    };
    let servers = config
        .as_object_mut()
        .context("Expected a JSON object")?
        .entry("mcpServers")
        .or_insert(json!({}))
        .as_object_mut()
        .context("Invalid mcpServers")?;
    let entry = servers
        .entry(NAME)
        .or_insert(json!({"args":[]}))
        .as_object_mut()
        .context("Invalid server entry")?;
    ensure!(
        !entry.contains_key("url") && !entry.contains_key("httpUrl"),
        "A remote server has this name"
    );
    entry.insert("command".into(), json!(exe));
    Ok(serde_json::to_string_pretty(&config)? + "\n")
}

fn configure(index: usize, path: &Path, exe: &Path) -> Result<()> {
    let dir = path.parent().context("Missing settings folder")?;
    fs::create_dir_all(dir)?;
    let original = if path.try_exists()? {
        Some(fs::read_to_string(path)?)
    } else {
        None
    };
    let new = updated(
        index,
        original.as_deref().unwrap_or_default(),
        exe.to_str().context("Invalid installation path")?,
    )?;
    if original.as_ref() == Some(&new) {
        return Ok(());
    }
    let mut tmp = NamedTempFile::new_in(dir)?;
    tmp.write_all(new.as_bytes())?;
    tmp.as_file().sync_all()?;
    if let Some(old) = original {
        let mut backup = tempfile::Builder::new()
            .prefix("ycomputer-")
            .suffix(".bak")
            .tempfile_in(dir)?;
        backup.write_all(old.as_bytes())?;
        backup.keep()?;
        ensure!(
            fs::read_to_string(path)? == old,
            "Settings changed during setup. Try again."
        );
        tmp.persist(path)?;
    } else {
        tmp.persist_noclobber(path)?;
    }
    Ok(())
}

fn add(index: usize) -> Result<()> {
    let home = PathBuf::from(env::var_os("USERPROFILE").context("Missing Windows profile")?);
    let base = PathBuf::from(env::var_os("LOCALAPPDATA").context("Missing local app data")?);
    let folder = |key: &str, default: &str| {
        env::var_os(key)
            .filter(|v| !v.is_empty())
            .map(PathBuf::from)
            .unwrap_or_else(|| home.join(default))
    };
    let path = match index {
        0 => folder("CLAUDE_CONFIG_DIR", ".claude").join("agents/ycomputer-use.md"),
        1 => folder("CODEX_HOME", ".codex").join("config.toml"),
        2 => home.join(".cursor/mcp.json"),
        3 => home.join(".gemini/config/mcp_config.json"),
        _ => home.join(".gemini/settings.json"),
    };
    configure(index, &path, &install_binary(&base)?)
        .with_context(|| format!("Settings file: {}", path.display()))
}

fn main() {
    if let Err(err) = run() {
        nwg::simple_message("Setup error", &format!("{err:#}"));
    }
}
fn run() -> Result<()> {
    nwg::init()?;
    nwg::Font::set_global_family("Segoe UI")?;
    let mut window = nwg::Window::default();
    nwg::Window::builder()
        .size((486, 443))
        .center(true)
        .flags(nwg::WindowFlags::WINDOW | nwg::WindowFlags::VISIBLE)
        .title("Ycomputer use   •   Windows setup")
        .build(&mut window)?;
    let mut heading = nwg::Font::default();
    nwg::Font::builder()
        .family("Segoe UI")
        .size(23)
        .weight(650)
        .build(&mut heading)?;
    let mut title = nwg::Label::default();
    nwg::Label::builder()
        .parent(&window)
        .position((24, 20))
        .size((435, 36))
        .font(Some(&heading))
        .text("Connect your AI")
        .build(&mut title)?;
    let mut intro = nwg::Label::default();
    nwg::Label::builder().parent(&window).position((25,61)).size((438,45)).text("Click Add to give a client access to your screen, mouse and keyboard. Existing settings are backed up before changes.").build(&mut intro)?;
    let mut rows = Vec::new();
    for (i, (name, _)) in CLIENTS.iter().enumerate() {
        let y = 112 + i as i32 * 51;
        let mut label = nwg::Label::default();
        nwg::Label::builder()
            .parent(&window)
            .position((25, y + 8))
            .size((310, 28))
            .text(name)
            .build(&mut label)?;
        let mut button = nwg::Button::default();
        nwg::Button::builder()
            .parent(&window)
            .position((350, y))
            .size((110, 34))
            .text("Add")
            .build(&mut button)?;
        rows.push((label, button));
    }
    let mut footer = nwg::Label::default();
    nwg::Label::builder().parent(&window).position((25,376)).size((436,55)).text("Open your AI on the desktop you want it to control.\r\nPress Ctrl + Alt + Esc to pause control.").build(&mut footer)?;
    let handler =
        nwg::full_bind_event_handler(&window.handle, move |event, _, handle| match event {
            nwg::Event::OnWindowClose => nwg::stop_thread_dispatch(),
            nwg::Event::OnButtonClick => {
                for (i, (_, button)) in rows.iter().enumerate() {
                    if handle == button.handle {
                        match add(i) {
                            Ok(()) => {
                                button.set_text("Added");
                                button.set_enabled(false);
                                nwg::simple_message(CLIENTS[i].0, CLIENTS[i].1);
                            }
                            Err(e) => {
                                nwg::simple_message("Setup message", &format!("{e:#}"));
                            }
                        }
                    }
                }
            }
            _ => {}
        });
    nwg::dispatch_thread_events();
    nwg::unbind_event_handler(&handler);
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn all_clients() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let exe = install_binary(dir.path())?;
        assert_eq!(exe, install_binary(dir.path())?);
        let output = std::process::Command::new(&exe).arg("--version").output()?;
        assert!(output.status.success());
        for i in 0..CLIENTS.len() {
            let path = dir.path().join(i.to_string()).join("settings");
            fs::create_dir_all(path.parent().unwrap())?;
            let old = match i {
                0 => "original",
                1 => "# keep\n[other]\nx=42\n",
                _ => r#"{"mcpServers":{"other":{}}}"#,
            };
            fs::write(&path, old)?;
            configure(i, &path, &exe)?;
            let first = fs::read_to_string(&path)?;
            configure(i, &path, &exe)?;
            assert_eq!(first, fs::read_to_string(&path)?);
            assert!(
                fs::read_dir(path.parent().unwrap())?.flatten().any(|e| e
                    .path()
                    .extension()
                    .is_some_and(|s| s == "bak")
                    && fs::read_to_string(e.path()).unwrap() == old)
            );
            match i {
                0 => assert!(first.contains(exe.to_str().unwrap())),
                1 => {
                    let doc = first.parse::<DocumentMut>()?;
                    assert_eq!(doc["mcp_servers"][NAME]["command"].as_str(), exe.to_str());
                    assert!(first.contains("# keep"));
                }
                _ => {
                    let doc: Value = serde_json::from_str(&first)?;
                    assert!(doc["mcpServers"]["other"].is_object());
                    assert_eq!(doc["mcpServers"][NAME]["command"].as_str(), exe.to_str());
                }
            }
        }
        Ok(())
    }
    #[test]
    fn invalid_settings() {
        assert!(updated(1, "[", "test").is_err());
        assert!(updated(2, "{", "test").is_err());
        assert!(
            updated(
                1,
                "[plugins.'ycomputer-use@personal']\nenabled=true",
                "test"
            )
            .is_err()
        );
        for index in 0..CLIENTS.len() {
            assert!(updated(index, "", "test").is_ok());
        }
    }
}
