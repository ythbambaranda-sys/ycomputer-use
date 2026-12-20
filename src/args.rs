use crate::{Value, json};
use anyhow::{Context, Result, bail, ensure};
use std::sync::LazyLock;
pub static CATALOG: LazyLock<Value> =
    LazyLock::new(|| serde_json::from_str(include_str!("catalog.json")).unwrap());
pub trait Args {
    fn s(&self, key: &str) -> &str;
    fn i(&self, key: &str) -> i32;
    fn b(&self, key: &str) -> bool;
    fn n(&self, key: &str) -> f64;
}
impl Args for Value {
    fn s(&self, k: &str) -> &str {
        self[k].as_str().unwrap_or("")
    }
    fn i(&self, k: &str) -> i32 {
        self[k].as_i64().unwrap_or(0) as _
    }
    fn b(&self, k: &str) -> bool {
        self[k].as_bool().unwrap_or(false)
    }
    fn n(&self, k: &str) -> f64 {
        self[k].as_f64().unwrap_or(0.)
    }
}
pub fn validate(name: &str, args: &Value) -> Result<Value> {
    let tool = CATALOG["tools"]
        .as_array()
        .unwrap()
        .iter()
        .find(|t| t["name"] == name)
        .context("Unknown tool")?;
    let props = tool["inputSchema"]["properties"].as_object().unwrap();
    if let Some(map) = args.as_object() {
        for key in map.keys() {
            ensure!(props.contains_key(key), "Unknown argument {key} for {name}")
        }
    }
    let mut out = json!({});
    for (k, p) in props {
        let v = &args[k];
        if v.is_null() {
            out[k] = p
                .get("default")
                .with_context(|| format!("{name} needs {k}"))?
                .clone();
            continue;
        }
        let number = || {
            v.as_f64()
                .or_else(|| v.as_str()?.trim().parse::<f64>().ok())
                .filter(|n| n.is_finite())
                .with_context(|| format!("Invalid number for {k}"))
        };
        let value = match p.s("type") {
            "integer" => {
                let n = number()?;
                ensure!(
                    (i32::MIN as f64..=i32::MAX as f64).contains(&n),
                    "Out of range {k}"
                );
                json!(if v.is_string() {
                    n.trunc()
                } else {
                    n.round_ties_even()
                } as i32)
            }
            "number" => json!(number()?),
            "boolean" => match v
                .as_str()
                .unwrap_or_default()
                .trim()
                .to_lowercase()
                .as_str()
            {
                "yes" | "true" | "1" => json!(true),
                "no" | "false" | "0" => json!(false),
                _ if v.is_boolean() => v.clone(),
                _ if v.is_number() => json!(number()? != 0.),
                _ => bail!("Invalid boolean {k}"),
            },
            "array" if v.is_array() => v.clone(),
            "string" if v.is_string() => v.clone(),
            "string" if v.is_number() || v.is_boolean() => json!(v.to_string()),
            _ => bail!("Invalid {k}"),
        };
        if let Some(options) = p["enum"].as_array() {
            ensure!(
                options.contains(&value),
                "Invalid {k}, expected one of {}",
                p["enum"]
            )
        }
        out[k] = value;
    }
    Ok(out)
}
pub fn steps(args: &Value) -> Result<Vec<(String, Value)>> {
    let list = args["steps"].as_array().context("Expected steps")?;
    ensure!(
        !list.is_empty() && list.len() <= 100,
        "Expected 1 to 100 steps"
    );
    let mut shots = 0;
    list.iter()
        .map(|v| {
            let mut args = v.clone();
            let mut name = args.s("tool").to_owned();
            args.as_object_mut()
                .context("Expected step object")?
                .remove("tool");
            if name == "wait" {
                name = "wait_for".into();
                args = json!({"condition":"seconds","timeout":args["seconds"]})
            }
            ensure!(
                matches!(
                    name.as_str(),
                    "click"
                        | "type_text"
                        | "press_keys"
                        | "scroll"
                        | "drag"
                        | "move_mouse"
                        | "element_action"
                        | "window_action"
                        | "launch"
                        | "wait_for"
                        | "clipboard"
                        | "screenshot"
                        | "read_text"
                ),
                "Invalid batch tool {name}"
            );
            let args = validate(&name, &args)?;
            if name == "screenshot" || args.b("screenshot") {
                shots += 1;
                ensure!(shots <= 3, "At most three screenshots per batch")
            }
            Ok((name, args))
        })
        .collect()
}
