//! Zero-dependency stdio MCP launcher with manifest caching and idle shutdown.

mod json;

use std::env;
use std::fs;
use std::io::{self, BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, ChildStdout, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use json::{write_escaped_str, Json};

const SHIM_NAME: &str = "kairo-shim";
const SERVER_NAME: &str = "kairo";
const DEFAULT_IDLE_TIMEOUT_S: u64 = 600;
const SHUTDOWN_WAIT: Duration = Duration::from_secs(2);
const WATCHDOG_SLEEP_STEP: Duration = Duration::from_millis(50);

#[derive(Debug, Clone, PartialEq, Eq)]
struct CliConfig {
    show_version: bool,
    manifest_path: Option<PathBuf>,
    idle_timeout_override: Option<u64>,
    tier: String,
    cli_lazy_tools: bool,
    caller_passed_bundle_dir: bool,
    forward_args: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct TierManifest {
    instructions: String,
    lazy_instructions: String,
    tools_json: String,
    lazy_tools_json: String,
    prompts_json: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct Manifest {
    version: String,
    protocol_version: String,
    lazy_tools: bool,
    idle_timeout_s: Option<u64>,
    backend_command: String,
    backend_args: Vec<String>,
    backend_cwd: Option<String>,
    tiers: Vec<(String, TierManifest)>,
}

impl Manifest {
    fn from_json(doc: &Json) -> Result<Self, String> {
        let version = req_str(doc, "version")?.to_string();
        let protocol_version = req_str(doc, "protocol_version")?.to_string();
        let lazy_tools = doc
            .get("lazy_tools")
            .and_then(Json::as_bool)
            .unwrap_or(false);
        let idle_timeout_s = doc.get("idle_timeout_s").and_then(Json::as_u64);

        let backend = doc
            .get("backend")
            .ok_or_else(|| "manifest missing 'backend'".to_string())?;
        let backend_command = req_str(backend, "command")?.to_string();
        let backend_args = backend
            .get("args")
            .and_then(Json::as_array)
            .map(|items| {
                items
                    .iter()
                    .map(|v| {
                        v.as_str()
                            .map(ToString::to_string)
                            .ok_or_else(|| "backend.args must contain strings".to_string())
                    })
                    .collect::<Result<Vec<_>, _>>()
            })
            .transpose()?
            .unwrap_or_default();
        let backend_cwd = backend
            .get("cwd")
            .and_then(Json::as_str)
            .map(ToString::to_string)
            .filter(|s| !s.is_empty());

        let raw_tiers = doc
            .get("tiers")
            .and_then(Json::as_object)
            .ok_or_else(|| "manifest missing 'tiers' object".to_string())?;
        let mut tiers = Vec::with_capacity(raw_tiers.len());
        for (name, tier_val) in raw_tiers {
            let instructions = req_str(tier_val, "instructions")?.to_string();
            let lazy_instructions = req_str(tier_val, "lazy_instructions")?.to_string();
            let tools = tier_val
                .get("tools")
                .ok_or_else(|| format!("tier '{name}' missing 'tools'"))?;
            let lazy_tools_val = tier_val
                .get("lazy_tools")
                .ok_or_else(|| format!("tier '{name}' missing 'lazy_tools'"))?;
            let prompts = tier_val
                .get("prompts")
                .ok_or_else(|| format!("tier '{name}' missing 'prompts'"))?;
            if tools.as_array().is_none()
                || lazy_tools_val.as_array().is_none()
                || prompts.as_array().is_none()
            {
                return Err(format!("tier '{name}' tools and prompts must be arrays"));
            }
            tiers.push((
                name.clone(),
                TierManifest {
                    instructions,
                    lazy_instructions,
                    tools_json: tools.to_compact_string(),
                    lazy_tools_json: lazy_tools_val.to_compact_string(),
                    prompts_json: prompts.to_compact_string(),
                },
            ));
        }
        Ok(Self {
            version,
            protocol_version,
            lazy_tools,
            idle_timeout_s,
            backend_command,
            backend_args,
            backend_cwd,
            tiers,
        })
    }

    fn tier(&self, name: &str) -> Option<&TierManifest> {
        self.tiers
            .iter()
            .find(|(tier_name, _)| tier_name == name)
            .map(|(_, data)| data)
    }
}

fn req_str<'a>(obj: &'a Json, key: &str) -> Result<&'a str, String> {
    obj.get(key)
        .and_then(Json::as_str)
        .ok_or_else(|| format!("manifest missing string field '{key}'"))
}

fn parse_cli(args: &[String]) -> Result<CliConfig, String> {
    let mut cfg = CliConfig {
        show_version: false,
        manifest_path: None,
        idle_timeout_override: None,
        tier: "read".to_string(),
        cli_lazy_tools: false,
        caller_passed_bundle_dir: false,
        forward_args: Vec::new(),
    };

    let mut i = 0;
    while i < args.len() {
        let arg = &args[i];
        if arg == "--version" {
            cfg.show_version = true;
            return Ok(cfg);
        }
        if arg == "--lazy-tools" {
            cfg.cli_lazy_tools = true;
            i += 1;
            continue;
        }
        if let Some(val) = arg.strip_prefix("--manifest=") {
            cfg.manifest_path = Some(PathBuf::from(val));
            i += 1;
            continue;
        }
        if arg == "--manifest" {
            let val = args
                .get(i + 1)
                .ok_or_else(|| "--manifest requires a value".to_string())?;
            cfg.manifest_path = Some(PathBuf::from(val));
            i += 2;
            continue;
        }
        if let Some(val) = arg.strip_prefix("--idle-timeout=") {
            cfg.idle_timeout_override = Some(parse_u64(val, "--idle-timeout")?);
            i += 1;
            continue;
        }
        if arg == "--idle-timeout" {
            let val = args
                .get(i + 1)
                .ok_or_else(|| "--idle-timeout requires a value".to_string())?;
            cfg.idle_timeout_override = Some(parse_u64(val, "--idle-timeout")?);
            i += 2;
            continue;
        }
        if let Some(val) = arg.strip_prefix("--tier=") {
            cfg.tier = val.to_string();
            cfg.forward_args.push(arg.clone());
            i += 1;
            continue;
        }
        if arg == "--tier" {
            let val = args
                .get(i + 1)
                .ok_or_else(|| "--tier requires a value".to_string())?;
            cfg.tier = val.clone();
            cfg.forward_args.push(arg.clone());
            cfg.forward_args.push(val.clone());
            i += 2;
            continue;
        }
        if let Some(_val) = arg.strip_prefix("--bundle-dir=") {
            cfg.caller_passed_bundle_dir = true;
            cfg.forward_args.push(arg.clone());
            i += 1;
            continue;
        }
        if arg == "--bundle-dir" {
            let val = args
                .get(i + 1)
                .ok_or_else(|| "--bundle-dir requires a value".to_string())?;
            cfg.caller_passed_bundle_dir = true;
            cfg.forward_args.push(arg.clone());
            cfg.forward_args.push(val.clone());
            i += 2;
            continue;
        }
        cfg.forward_args.push(arg.clone());
        i += 1;
    }
    Ok(cfg)
}

fn parse_u64(raw: &str, source: &str) -> Result<u64, String> {
    raw.parse::<u64>()
        .map_err(|_| format!("invalid integer for {source}: {raw:?}"))
}

fn resolve_idle_timeout(
    cli_override: Option<u64>,
    env_override: Option<&str>,
    manifest_default: Option<u64>,
) -> Result<u64, String> {
    if let Some(secs) = cli_override {
        return Ok(secs);
    }
    if let Some(raw) = env_override {
        let trimmed = raw.trim();
        if !trimmed.is_empty() {
            return parse_u64(trimmed, "KAIRO_IDLE_TIMEOUT_S");
        }
    }
    Ok(manifest_default.unwrap_or(DEFAULT_IDLE_TIMEOUT_S))
}

fn default_manifest_path() -> Result<PathBuf, String> {
    let exe = env::current_exe().map_err(|e| format!("cannot find current executable: {e}"))?;
    let dir = exe
        .parent()
        .ok_or_else(|| "executable has no parent folder".to_string())?;
    Ok(dir.join("shim-manifest.json"))
}

fn build_spawn_args(
    manifest: &Manifest,
    cli: &CliConfig,
    manifest_dir: &Path,
    spawn_lazy: bool,
) -> Vec<String> {
    let mut args = manifest.backend_args.clone();
    args.extend(cli.forward_args.iter().cloned());
    if spawn_lazy {
        args.push("--lazy-tools".to_string());
    }
    if !cli.caller_passed_bundle_dir && manifest_dir.join("manifest.json").is_file() {
        args.push("--bundle-dir".to_string());
        args.push(manifest_dir.to_string_lossy().into_owned());
    }
    args
}

struct ActiveBackend {
    generation: u64,
    stdin: Option<ChildStdin>,
    child: Child,
    reader: Option<thread::JoinHandle<()>>,
    in_flight: Vec<String>,
    last_activity: Instant,
}

#[derive(Default)]
struct SharedState {
    next_generation: u64,
    active: Option<ActiveBackend>,
}

fn spawn_backend(
    manifest: &Manifest,
    cli: &CliConfig,
    manifest_dir: &Path,
    spawn_lazy: bool,
    init_params_json: &str,
    out_lock: &Arc<Mutex<io::Stdout>>,
    generation: u64,
) -> Result<(ActiveBackend, BufReader<ChildStdout>), String> {
    let spawn_args = build_spawn_args(manifest, cli, manifest_dir, spawn_lazy);
    let mut cmd = Command::new(&manifest.backend_command);
    cmd.args(&spawn_args)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::inherit());
    if let Some(cwd) = &manifest.backend_cwd {
        cmd.current_dir(cwd);
    }
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }

    let mut child = cmd
        .spawn()
        .map_err(|e| format!("failed to spawn {}: {e}", manifest.backend_command))?;
    let mut child_stdin = child
        .stdin
        .take()
        .ok_or_else(|| "backend stdin pipe unavailable".to_string())?;
    let child_stdout = child
        .stdout
        .take()
        .ok_or_else(|| "backend stdout pipe unavailable".to_string())?;
    let mut reader = BufReader::new(child_stdout);

    let init_msg = format!(
        "{{\"jsonrpc\":\"2.0\",\"id\":\"__kairo_shim_init__\",\"method\":\"initialize\",\"params\":{init_params_json}}}\n"
    );
    if let Err(e) = write_all_line(&mut child_stdin, &init_msg) {
        shutdown_child(child);
        return Err(format!("failed to write initialize to backend: {e}"));
    }

    let mut line = String::new();
    loop {
        line.clear();
        let n = match reader.read_line(&mut line) {
            Ok(n) => n,
            Err(e) => {
                shutdown_child(child);
                return Err(format!("error reading backend initialize reply: {e}"));
            }
        };
        if n == 0 {
            shutdown_child(child);
            return Err("backend exited before answering initialize".to_string());
        }
        let trimmed = line.trim_end_matches(&['\r', '\n'][..]);
        if trimmed.is_empty() {
            continue;
        }
        if let Ok(parsed) = Json::parse(trimmed) {
            if parsed.get("id").and_then(Json::as_str) == Some("__kairo_shim_init__") {
                if let Some(err) = parsed.get("error") {
                    shutdown_child(child);
                    return Err(format!(
                        "backend initialize failed: {}",
                        err.to_compact_string()
                    ));
                }
                break;
            }
            if let Ok(mut out) = out_lock.lock() {
                let _ = write_raw_line(&mut out, trimmed);
            }
        }
    }

    if let Err(e) = write_all_line(
        &mut child_stdin,
        "{\"jsonrpc\":\"2.0\",\"method\":\"notifications/initialized\"}\n",
    ) {
        shutdown_child(child);
        return Err(format!(
            "failed to send notifications/initialized to backend: {e}"
        ));
    }

    Ok((
        ActiveBackend {
            generation,
            stdin: Some(child_stdin),
            child,
            reader: None,
            in_flight: Vec::new(),
            last_activity: Instant::now(),
        },
        reader,
    ))
}

fn spawn_and_install(
    state: &Arc<Mutex<SharedState>>,
    out_lock: &Arc<Mutex<io::Stdout>>,
    manifest: &Manifest,
    cli: &CliConfig,
    manifest_dir: &Path,
    spawn_lazy: bool,
    init_params_json: &str,
) -> Result<(), String> {
    let generation = {
        let mut guard = state
            .lock()
            .map_err(|_| "state lock poisoned".to_string())?;
        if guard.active.is_some() {
            return Ok(());
        }
        guard.next_generation += 1;
        guard.next_generation
    };

    let (active, reader) = spawn_backend(
        manifest,
        cli,
        manifest_dir,
        spawn_lazy,
        init_params_json,
        out_lock,
        generation,
    )?;

    {
        let mut guard = state
            .lock()
            .map_err(|_| "state lock poisoned".to_string())?;
        guard.active = Some(active);
    }

    let reader_state = Arc::clone(state);
    let reader_out = Arc::clone(out_lock);
    let handle = thread::spawn(move || reader_loop(reader, generation, reader_state, reader_out));
    if let Ok(mut guard) = state.lock() {
        if let Some(active) = guard.active.as_mut() {
            if active.generation == generation {
                active.reader = Some(handle);
            }
        }
    }
    Ok(())
}

fn reader_loop(
    mut reader: BufReader<ChildStdout>,
    my_generation: u64,
    state: Arc<Mutex<SharedState>>,
    out_lock: Arc<Mutex<io::Stdout>>,
) {
    let mut line = String::new();
    loop {
        line.clear();
        let read = reader.read_line(&mut line);
        match read {
            Ok(0) | Err(_) => break,
            Ok(_) => {
                let trimmed = line.trim_end_matches(&['\r', '\n'][..]);
                if trimmed.is_empty() {
                    continue;
                }
                let mut completed_id: Option<String> = None;
                let mut parsed_ok = false;
                if let Ok(parsed) = Json::parse(trimmed) {
                    parsed_ok = true;
                    let is_response = parsed.get("method").is_none()
                        && parsed.get("id").is_some_and(|v| !matches!(v, Json::Null));
                    if is_response {
                        completed_id = parsed.get("id").map(Json::to_compact_string);
                    }
                }
                if let Ok(mut out) = out_lock.lock() {
                    let _ = write_raw_line(&mut out, trimmed);
                }
                if parsed_ok {
                    if let Ok(mut guard) = state.lock() {
                        if let Some(active) = guard.active.as_mut() {
                            if active.generation == my_generation {
                                if let Some(id_json) = completed_id {
                                    if let Some(idx) =
                                        active.in_flight.iter().position(|id| id == &id_json)
                                    {
                                        active.in_flight.remove(idx);
                                    }
                                }
                                active.last_activity = Instant::now();
                            }
                        }
                    }
                }
            }
        }
    }

    let crashed = state.lock().ok().and_then(|mut guard| {
        if guard
            .active
            .as_ref()
            .is_some_and(|a| a.generation == my_generation)
        {
            guard.active.take()
        } else {
            None
        }
    });

    if let Some(mut dead) = crashed {
        let pending = std::mem::take(&mut dead.in_flight);
        drop(dead.stdin);
        let _ = dead.child.wait();
        if let Ok(mut out) = out_lock.lock() {
            for id_json in pending {
                let _ = write_error(
                    &mut out,
                    &id_json,
                    -32603,
                    "Kairo backend exited unexpectedly",
                );
            }
        }
    }
}

fn watchdog_loop(
    state: Arc<Mutex<SharedState>>,
    stop: Arc<AtomicBool>,
    idle_timeout: Duration,
    poll_interval: Duration,
) {
    while !stop.load(Ordering::Acquire) {
        let mut waited = Duration::ZERO;
        while waited < poll_interval {
            if stop.load(Ordering::Acquire) {
                return;
            }
            let step = (poll_interval - waited).min(WATCHDOG_SLEEP_STEP);
            thread::sleep(step);
            waited += step;
        }

        let timed_out = state.lock().ok().and_then(|mut guard| {
            let is_idle = guard.active.as_ref().is_some_and(|active| {
                active.in_flight.is_empty() && active.last_activity.elapsed() >= idle_timeout
            });
            if is_idle {
                guard.active.take()
            } else {
                None
            }
        });

        if let Some(idle) = timed_out {
            drop(idle.stdin);
            shutdown_child(idle.child);
        }
    }
}

fn shutdown_child(mut child: Child) {
    let start = Instant::now();
    while start.elapsed() < SHUTDOWN_WAIT {
        match child.try_wait() {
            Ok(Some(_)) => return,
            Ok(None) => thread::sleep(Duration::from_millis(25)),
            Err(_) => break,
        }
    }
    let _ = child.kill();
    let _ = child.wait();
}

fn write_all_line(w: &mut ChildStdin, line: &str) -> io::Result<()> {
    w.write_all(line.as_bytes())?;
    w.flush()
}

fn write_raw_line(out: &mut io::Stdout, trimmed_line: &str) -> io::Result<()> {
    out.write_all(trimmed_line.as_bytes())?;
    out.write_all(b"\n")?;
    out.flush()
}

fn write_result(out: &Arc<Mutex<io::Stdout>>, id_json: &str, result_json: &str) -> io::Result<()> {
    let msg = format!("{{\"jsonrpc\":\"2.0\",\"id\":{id_json},\"result\":{result_json}}}");
    let mut guard = out
        .lock()
        .map_err(|_| io::Error::other("stdout lock poisoned"))?;
    write_raw_line(&mut guard, &msg)
}

fn write_error(out: &mut io::Stdout, id_json: &str, code: i64, message: &str) -> io::Result<()> {
    let mut escaped = String::new();
    write_escaped_str(message, &mut escaped);
    let msg = format!(
        "{{\"jsonrpc\":\"2.0\",\"id\":{id_json},\"error\":{{\"code\":{code},\"message\":{escaped}}}}}"
    );
    write_raw_line(out, &msg)
}

fn forward_to_running(
    state: &Arc<Mutex<SharedState>>,
    raw_line: &str,
    req_id_json: Option<&str>,
) -> Result<bool, String> {
    let mut guard = state
        .lock()
        .map_err(|_| "state lock poisoned".to_string())?;
    let Some(active) = guard.active.as_mut() else {
        return Ok(false);
    };
    let Some(stdin) = active.stdin.as_mut() else {
        return Ok(false);
    };
    let mut with_nl = String::with_capacity(raw_line.len() + 1);
    with_nl.push_str(raw_line);
    with_nl.push('\n');
    match write_all_line(stdin, &with_nl) {
        Ok(()) => {
            if let Some(id_json) = req_id_json {
                active.in_flight.push(id_json.to_string());
            }
            active.last_activity = Instant::now();
            Ok(true)
        }
        Err(_) => {
            let dead = guard.active.take();
            drop(guard);
            if let Some(dead_backend) = dead {
                drop(dead_backend.stdin);
                shutdown_child(dead_backend.child);
            }
            Ok(false)
        }
    }
}

#[allow(clippy::too_many_arguments)]
fn forward_or_spawn(
    state: &Arc<Mutex<SharedState>>,
    out_lock: &Arc<Mutex<io::Stdout>>,
    manifest: &Manifest,
    cli: &CliConfig,
    manifest_dir: &Path,
    spawn_lazy: bool,
    init_params_json: &str,
    raw_line: &str,
    req_id_json: Option<&str>,
) -> Result<(), String> {
    if forward_to_running(state, raw_line, req_id_json)? {
        return Ok(());
    }
    spawn_and_install(
        state,
        out_lock,
        manifest,
        cli,
        manifest_dir,
        spawn_lazy,
        init_params_json,
    )?;
    if forward_to_running(state, raw_line, req_id_json)? {
        return Ok(());
    }
    Err("backend exited immediately after spawn".to_string())
}

fn run() -> Result<(), String> {
    let raw_args: Vec<String> = env::args().skip(1).collect();
    let cli = parse_cli(&raw_args)?;
    if cli.show_version {
        println!("{SHIM_NAME} {}", env!("CARGO_PKG_VERSION"));
        return Ok(());
    }

    let manifest_path = match &cli.manifest_path {
        Some(path) => path.clone(),
        None => default_manifest_path()?,
    };
    let manifest_dir = match manifest_path.parent() {
        Some(p) if !p.as_os_str().is_empty() => p.to_path_buf(),
        _ => PathBuf::from("."),
    };
    let raw_manifest = fs::read_to_string(&manifest_path)
        .map_err(|e| format!("failed to read {}: {e}", manifest_path.display()))?;
    let manifest_json = Json::parse(&raw_manifest)
        .map_err(|e| format!("invalid {}: {e}", manifest_path.display()))?;
    let manifest = Manifest::from_json(&manifest_json)?;
    let tier = manifest
        .tier(&cli.tier)
        .ok_or_else(|| format!("unknown tier {:?} in manifest", cli.tier))?;

    let env_idle = env::var("KAIRO_IDLE_TIMEOUT_S").ok();
    let idle_secs = resolve_idle_timeout(
        cli.idle_timeout_override,
        env_idle.as_deref(),
        manifest.idle_timeout_s,
    )?;
    let lazy_mode = cli.cli_lazy_tools || manifest.lazy_tools;

    let mut default_client_info = String::new();
    write_escaped_str(SHIM_NAME, &mut default_client_info);
    let mut default_shim_ver = String::new();
    write_escaped_str(env!("CARGO_PKG_VERSION"), &mut default_shim_ver);
    let mut default_proto = String::new();
    write_escaped_str(&manifest.protocol_version, &mut default_proto);
    let mut init_params_json = format!(
        "{{\"protocolVersion\":{default_proto},\"capabilities\":{{}},\"clientInfo\":{{\"name\":{default_client_info},\"version\":{default_shim_ver}}}}}"
    );

    let state = Arc::new(Mutex::new(SharedState::default()));
    let out_lock = Arc::new(Mutex::new(io::stdout()));
    let stop_watchdog = Arc::new(AtomicBool::new(false));
    let watchdog_handle = if idle_secs > 0 {
        let poll_ms = idle_secs.saturating_mul(250).clamp(50, 1000);
        let wd_state = Arc::clone(&state);
        let wd_stop = Arc::clone(&stop_watchdog);
        Some(thread::spawn(move || {
            watchdog_loop(
                wd_state,
                wd_stop,
                Duration::from_secs(idle_secs),
                Duration::from_millis(poll_ms),
            );
        }))
    } else {
        None
    };

    let mut tools_expanded = false;
    let stdin = io::stdin();
    let mut stdin_reader = BufReader::new(stdin.lock());
    let mut line = String::new();

    loop {
        line.clear();
        let n = stdin_reader
            .read_line(&mut line)
            .map_err(|e| format!("stdin read failed: {e}"))?;
        if n == 0 {
            break;
        }
        let trimmed = line.trim_end_matches(&['\r', '\n'][..]);
        if trimmed.trim().is_empty() {
            continue;
        }
        let msg = match Json::parse(trimmed) {
            Ok(parsed) => parsed,
            Err(err) => {
                if let Ok(mut out) = out_lock.lock() {
                    let _ = write_error(&mut out, "null", -32700, &format!("Parse error: {err}"));
                }
                continue;
            }
        };

        let method = msg.get("method").and_then(Json::as_str);
        let req_id_json = msg
            .get("id")
            .filter(|v| !matches!(v, Json::Null))
            .map(Json::to_compact_string);

        if req_id_json.is_none() {
            if method == Some("notifications/initialized") {
                continue;
            }
            let _ = forward_to_running(&state, trimmed, None);
            continue;
        }
        let Some(id_json) = req_id_json else {
            continue;
        };

        match method {
            Some("initialize") => {
                if let Some(params) = msg.get("params") {
                    init_params_json = params.to_compact_string();
                }
                let protocol = msg
                    .get("params")
                    .and_then(|p| p.get("protocolVersion"))
                    .and_then(Json::as_str)
                    .unwrap_or(&manifest.protocol_version);
                let instructions = if lazy_mode {
                    &tier.lazy_instructions
                } else {
                    &tier.instructions
                };
                let mut proto_q = String::new();
                write_escaped_str(protocol, &mut proto_q);
                let mut name_q = String::new();
                write_escaped_str(SERVER_NAME, &mut name_q);
                let mut ver_q = String::new();
                write_escaped_str(&manifest.version, &mut ver_q);
                let mut instr_q = String::new();
                write_escaped_str(instructions, &mut instr_q);
                let result = format!(
                    "{{\"protocolVersion\":{proto_q},\"capabilities\":{{\"prompts\":{{\"listChanged\":false}},\"tools\":{{\"listChanged\":true}}}},\"serverInfo\":{{\"name\":{name_q},\"version\":{ver_q}}},\"instructions\":{instr_q}}}"
                );
                let _ = write_result(&out_lock, &id_json, &result);
            }
            Some("ping") => {
                let _ = write_result(&out_lock, &id_json, "{}");
            }
            Some("tools/list") => {
                if forward_to_running(&state, trimmed, Some(&id_json))? {
                    continue;
                }
                let list_json = if lazy_mode && !tools_expanded {
                    &tier.lazy_tools_json
                } else {
                    &tier.tools_json
                };
                let result = format!("{{\"tools\":{list_json}}}");
                let _ = write_result(&out_lock, &id_json, &result);
            }
            Some("prompts/list") => {
                let result = format!("{{\"prompts\":{}}}", tier.prompts_json);
                let _ = write_result(&out_lock, &id_json, &result);
            }
            Some("resources/list") => {
                if forward_to_running(&state, trimmed, Some(&id_json))? {
                    continue;
                }
                let _ = write_result(&out_lock, &id_json, "{\"resources\":[]}");
            }
            Some("resources/templates/list") => {
                if forward_to_running(&state, trimmed, Some(&id_json))? {
                    continue;
                }
                let _ = write_result(&out_lock, &id_json, "{\"resourceTemplates\":[]}");
            }
            _ => {
                let is_kairo_start = method == Some("tools/call")
                    && msg
                        .get("params")
                        .and_then(|p| p.get("name"))
                        .and_then(Json::as_str)
                        == Some("kairo_start");
                let spawn_lazy = lazy_mode && is_kairo_start;
                if method == Some("tools/call") {
                    tools_expanded = true;
                }
                if let Err(err) = forward_or_spawn(
                    &state,
                    &out_lock,
                    &manifest,
                    &cli,
                    &manifest_dir,
                    spawn_lazy,
                    &init_params_json,
                    trimmed,
                    Some(&id_json),
                ) {
                    if let Ok(mut out) = out_lock.lock() {
                        let _ = write_error(&mut out, &id_json, -32603, &err);
                    }
                }
            }
        }
    }

    stop_watchdog.store(true, Ordering::Release);
    if let Ok(mut guard) = state.lock() {
        if let Some(active) = guard.active.as_mut() {
            // Closing stdin lets the backend finish queued requests before exiting.
            drop(active.stdin.take());
        }
    }
    let drain_start = Instant::now();
    while drain_start.elapsed() < SHUTDOWN_WAIT {
        let drained = state.lock().ok().is_none_or(|guard| {
            guard
                .active
                .as_ref()
                .is_none_or(|active| active.in_flight.is_empty())
        });
        if drained {
            break;
        }
        thread::sleep(Duration::from_millis(10));
    }
    let remaining = state.lock().ok().and_then(|mut guard| guard.active.take());
    if let Some(mut active) = remaining {
        drop(active.stdin.take());
        let reader = active.reader.take();
        shutdown_child(active.child);
        if let Some(handle) = reader {
            let _ = handle.join();
        }
    }
    if let Some(handle) = watchdog_handle {
        let _ = handle.join();
    }
    Ok(())
}

fn main() {
    if let Err(err) = run() {
        eprintln!("{SHIM_NAME}: {err}");
        std::process::exit(1);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sample_manifest() -> Manifest {
        Manifest {
            version: "0.1.0".to_string(),
            protocol_version: "2025-11-25".to_string(),
            lazy_tools: false,
            idle_timeout_s: Some(600),
            backend_command: "python.exe".to_string(),
            backend_args: vec!["-m".to_string(), "kairo".to_string()],
            backend_cwd: None,
            tiers: vec![(
                "read".to_string(),
                TierManifest {
                    instructions: "full".to_string(),
                    lazy_instructions: "lazy".to_string(),
                    tools_json: "[]".to_string(),
                    lazy_tools_json: "[]".to_string(),
                    prompts_json: "[]".to_string(),
                },
            )],
        }
    }

    #[test]
    fn parses_cli_flags_and_preserves_backend_args() {
        let raw: Vec<String> = [
            "--allowed-root",
            "C:/projects",
            "--tier",
            "write",
            "--manifest",
            "C:/tmp/shim-manifest.json",
            "--idle-timeout=45",
            "--lazy-tools",
        ]
        .iter()
        .map(ToString::to_string)
        .collect();

        let cli = parse_cli(&raw).unwrap();
        assert!(!cli.show_version);
        assert_eq!(cli.tier, "write");
        assert_eq!(cli.idle_timeout_override, Some(45));
        assert!(cli.cli_lazy_tools);
        assert!(!cli.caller_passed_bundle_dir);
        assert_eq!(
            cli.manifest_path,
            Some(PathBuf::from("C:/tmp/shim-manifest.json"))
        );
        assert_eq!(
            cli.forward_args,
            vec!["--allowed-root", "C:/projects", "--tier", "write"]
        );
    }

    #[test]
    fn resolves_idle_timeout_by_precedence() {
        assert_eq!(
            resolve_idle_timeout(Some(10), Some("20"), Some(30)).unwrap(),
            10
        );
        assert_eq!(
            resolve_idle_timeout(None, Some("20"), Some(30)).unwrap(),
            20
        );
        assert_eq!(resolve_idle_timeout(None, None, Some(30)).unwrap(), 30);
        assert_eq!(resolve_idle_timeout(None, Some("  "), None).unwrap(), 600);
        assert_eq!(
            resolve_idle_timeout(Some(0), Some("20"), Some(30)).unwrap(),
            0
        );
    }

    #[test]
    fn builds_spawn_args_with_optional_lazy_and_bundle_dir() {
        let dir = env::temp_dir().join(format!("kairo-shim-test-{}", std::process::id()));
        let _ = fs::create_dir_all(&dir);
        fs::write(dir.join("manifest.json"), "{}").unwrap();

        let manifest = sample_manifest();
        let cli = parse_cli(&[
            "--allowed-root".to_string(),
            "C:/projects".to_string(),
            "--tier=propose".to_string(),
            "--lazy-tools".to_string(),
        ])
        .unwrap();

        let with_lazy = build_spawn_args(&manifest, &cli, &dir, true);
        assert_eq!(
            with_lazy,
            vec![
                "-m",
                "kairo",
                "--allowed-root",
                "C:/projects",
                "--tier=propose",
                "--lazy-tools",
                "--bundle-dir",
                dir.to_str().unwrap(),
            ]
        );

        let without_lazy = build_spawn_args(&manifest, &cli, &dir, false);
        assert!(!without_lazy.contains(&"--lazy-tools".to_string()));

        let mut explicit_bundle = cli.clone();
        explicit_bundle.caller_passed_bundle_dir = true;
        explicit_bundle
            .forward_args
            .push("--bundle-dir".to_string());
        explicit_bundle.forward_args.push("X:/custom".to_string());
        let no_auto = build_spawn_args(&manifest, &explicit_bundle, &dir, false);
        assert_eq!(
            no_auto
                .iter()
                .filter(|a| a.as_str() == "--bundle-dir")
                .count(),
            1
        );

        let _ = fs::remove_dir_all(&dir);
    }
}
