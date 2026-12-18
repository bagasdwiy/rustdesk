#!/usr/bin/env python3
"""
Custom RustDesk Client Patcher (for GitHub Actions / Custom Build)
==================================================================
Applies 5 enterprise customizations to official `rustdesk/rustdesk` sources:
1. Hardcodes ID/Rendezvous Server, Relay fallback, API Server, and Public Key
   (and forces server config priority so no .bat setup script is needed).
2. Automatic Local -> Public IP Fallback: probes local LAN server first (~450ms TCP timeout);
   if unreachable (outside office), automatically switches ID Server, Relay Server, and API Server
   to the configured Public IP/endpoint (with cached background refresh & instant re-probe on reconnect).
3. Hides the bottom peer panel (Recent / Favorites / LAN Discovery / Address Book / Devices)
   whenever the client is NOT logged in. Once Admin/Technician logs in, the full panel appears.
4. Locks/hides the Network settings tab so end users cannot change server, key, or Direct IP.
5. Enhances Clipboard Copy-Paste File Audit logging: tags clipboard file transfers explicitly
   with `"method": "clipboard"` and also records copied folders on Windows.

Environment variables (supplied via GitHub Actions Secrets):
  RENDEZVOUS_SERVER         e.g. 192.168.101.55 (primary / local LAN server)
  RS_PUB_KEY                e.g. rQdbr7wNDZWB14I7y0oJw2RIHNwNWFg0bY+zA1DNkQQ=
  API_SERVER                e.g. http://192.168.101.55:21114 (optional; defaults to http://<RENDEZVOUS_SERVER>:21114)
  PUBLIC_RENDEZVOUS_SERVER  e.g. 103.x.x.x (optional fallback when outside local LAN)
  PUBLIC_API_SERVER         e.g. http://103.x.x.x:21114 (optional; defaults to http://<PUBLIC_RENDEZVOUS_SERVER>:21114)
"""
import os
import pathlib
import re
import sys


def replace_once(content: str, target: str, replacement: str, label: str) -> str:
    count = content.count(target)
    if count != 1:
        raise RuntimeError(
            f"[patch_client] Expected exact 1 match for '{label}', found {count}."
        )
    return content.replace(target, replacement, 1)


def escape_rust_str(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def patch_hbb_config(
    config_path: pathlib.Path,
    local_server: str,
    pub_key: str,
    local_api: str,
    public_server: str,
    public_api: str,
) -> None:
    src = config_path.read_text(encoding="utf-8").replace("\r\n", "\n")

    rs_local_srv = escape_rust_str(local_server)
    rs_pub_key = escape_rust_str(pub_key)
    rs_local_api = escape_rust_str(local_api.rstrip("/"))
    rs_public_srv = escape_rust_str(public_server)
    rs_public_api = escape_rust_str(public_api.rstrip("/"))

    # Replace default RENDEZVOUS_SERVERS constant
    src, n1 = re.subn(
        r'pub const RENDEZVOUS_SERVERS:\s*&\[&str\]\s*=\s*&\[[^\]]*\];',
        f'pub const RENDEZVOUS_SERVERS: &[&str] = &["{rs_local_srv}"];',
        src,
        count=1,
    )
    if n1 != 1:
        raise RuntimeError(f"[patch_client] Failed to patch RENDEZVOUS_SERVERS in {config_path}")

    # Replace default RS_PUB_KEY constant and inject local -> public fallback engine right after it
    fallback_helpers = f'''pub const RS_PUB_KEY: &str = "{rs_pub_key}";
pub const LOCAL_RENDEZVOUS_SERVER: &str = "{rs_local_srv}";
pub const PUBLIC_RENDEZVOUS_SERVER: &str = "{rs_public_srv}";
pub const LOCAL_API_SERVER: &str = "{rs_local_api}";
pub const PUBLIC_API_SERVER: &str = "{rs_public_api}";

lazy_static::lazy_static! {{
    static ref LOCAL_PROBE_CACHE: Mutex<Option<(bool, Instant)>> = Mutex::new(None);
    static ref CLIENT_LOG_PROCESS_NAME: RwLock<String> = RwLock::new("ui".to_owned());
    static ref CLIENT_LOG_QUEUE: Mutex<std::collections::VecDeque<(String, String, String)>> =
        Mutex::new(std::collections::VecDeque::new());
    static ref CLIENT_LOG_DEDUP: Mutex<HashMap<String, Instant>> = Mutex::new(HashMap::new());
    static ref CLIENT_LOG_UPLOADER_STARTED: std::sync::atomic::AtomicBool =
        std::sync::atomic::AtomicBool::new(false);
}}

pub fn set_client_log_process(name: &str) {{
    if let Ok(mut guard) = CLIENT_LOG_PROCESS_NAME.write() {{
        let trimmed = name.trim();
        *guard = if trimmed.is_empty() {{
            "ui".to_owned()
        }} else {{
            trimmed.to_owned()
        }};
    }}
}}

fn should_skip_client_log(component: &str, message: &str) -> bool {{
    if message.is_empty() {{
        return true;
    }}
    let noise_patterns = [
        "printer_driver_adapter.dll",
        "Failed to bind IPv6 socket",
        "Failed to get public IPv6 address",
        "Failed to resolve STUN ipv6",
        "Check hwcodec config",
        "skip test av1",
    ];
    for pat in &noise_patterns {{
        if message.contains(pat) || component.contains(pat) {{
            return true;
        }}
    }}
    false
}}

fn post_client_logs_http(api_url: &str, body_json: &str) -> bool {{
    let Some(rest) = api_url.strip_prefix("http://") else {{
        return false;
    }};
    let authority = rest.split('/').next().unwrap_or("").trim();
    if authority.is_empty() {{
        return false;
    }}
    let target = if authority.contains(':') {{
        authority.to_owned()
    }} else {{
        format!("{{authority}}:80")
    }};
    use std::net::{{TcpStream, ToSocketAddrs}};
    let timeout = Duration::from_secs(3);
    let Ok(addrs) = target.to_socket_addrs() else {{
        return false;
    }};
    let req = format!(
        "POST /api/client-logs HTTP/1.1\\r\\nHost: {{authority}}\\r\\nContent-Type: application/json\\r\\nContent-Length: {{}}\\r\\nConnection: close\\r\\n\\r\\n{{body_json}}",
        body_json.len()
    );
    for addr in addrs {{
        if let Ok(mut stream) = TcpStream::connect_timeout(&addr, timeout) {{
            let _ = stream.set_read_timeout(Some(timeout));
            let _ = stream.set_write_timeout(Some(timeout));
            if stream.write_all(req.as_bytes()).is_ok() {{
                let mut buf = [0u8; 128];
                if let Ok(n) = stream.read(&mut buf) {{
                    if n > 0 {{
                        let resp = String::from_utf8_lossy(&buf[..n]);
                        if resp.starts_with("HTTP/1.1 200") || resp.starts_with("HTTP/1.0 200") {{
                            return true;
                        }}
                    }}
                }}
            }}
        }}
    }}
    false
}}

fn start_client_log_uploader_once() {{
    if CLIENT_LOG_UPLOADER_STARTED
        .compare_exchange(
            false,
            true,
            std::sync::atomic::Ordering::SeqCst,
            std::sync::atomic::Ordering::SeqCst,
        )
        .is_err()
    {{
        return;
    }}
    let _ = std::thread::Builder::new()
        .name("rd-err-log-shipper".to_owned())
        .spawn(|| {{
            loop {{
                std::thread::sleep(Duration::from_secs(12));
                let mut batch: Vec<(String, String, String)> = Vec::new();
                if let Ok(mut q) = CLIENT_LOG_QUEUE.lock() {{
                    while batch.len() < 25 {{
                        if let Some(item) = q.pop_front() {{
                            batch.push(item);
                        }} else {{
                            break;
                        }}
                    }}
                }}
                if batch.is_empty() {{
                    continue;
                }}
                let device_id = Config::get_id();
                if device_id.is_empty() {{
                    continue;
                }}
                let hostname = std::env::var("COMPUTERNAME")
                    .or_else(|_| std::env::var("HOSTNAME"))
                    .unwrap_or_default();
                let proc_name = CLIENT_LOG_PROCESS_NAME
                    .read()
                    .map(|g| g.clone())
                    .unwrap_or_else(|_| "ui".to_owned());
                let is_local = is_local_server_reachable();
                let endpoint_mode = if is_local {{ "local" }} else {{ "public" }};
                let logs_json: Vec<serde_json::Value> = batch
                    .iter()
                    .map(|(lvl, comp, msg)| {{
                        serde_json::json!({{
                            "level": lvl,
                            "component": comp,
                            "message": msg,
                        }})
                    }})
                    .collect();
                let payload = serde_json::json!({{
                    "device_id": device_id,
                    "hostname": hostname,
                    "os": std::env::consts::OS,
                    "process": proc_name,
                    "endpoint_mode": endpoint_mode,
                    "logs": logs_json,
                }})
                .to_string();

                let primary_api = get_effective_api_server();
                let mut sent = post_client_logs_http(&primary_api, &payload);
                if !sent && !PUBLIC_API_SERVER.is_empty() && PUBLIC_API_SERVER != primary_api {{
                    sent = post_client_logs_http(PUBLIC_API_SERVER, &payload);
                }}
                if !sent && !LOCAL_API_SERVER.is_empty() && LOCAL_API_SERVER != primary_api {{
                    let _ = post_client_logs_http(LOCAL_API_SERVER, &payload);
                }}
            }}
        }});
}}

pub fn enqueue_client_error_log(level: &str, component: &str, message: String) {{
    if should_skip_client_log(component, &message) {{
        return;
    }}
    let mut trimmed_msg = message.trim().to_owned();
    if trimmed_msg.len() > 1500 {{
        let mut end = 1500;
        while !trimmed_msg.is_char_boundary(end) && end > 0 {{
            end -= 1;
        }}
        trimmed_msg.truncate(end);
    }}
    let key_prefix_end = {{
        let mut e = trimmed_msg.len().min(160);
        while !trimmed_msg.is_char_boundary(e) && e > 0 {{
            e -= 1;
        }}
        e
    }};
    let dedup_key = format!("{{level}}|{{component}}|{{}}", &trimmed_msg[..key_prefix_end]);
    let now = Instant::now();
    if let Ok(mut dedup) = CLIENT_LOG_DEDUP.lock() {{
        if let Some(last) = dedup.get(&dedup_key) {{
            if now.duration_since(*last) < Duration::from_secs(60) {{
                return;
            }}
        }}
        if dedup.len() > 500 {{
            dedup.retain(|_, ts| now.duration_since(*ts) < Duration::from_secs(60));
        }}
        dedup.insert(dedup_key, now);
    }}
    if let Ok(mut q) = CLIENT_LOG_QUEUE.lock() {{
        if q.len() >= 80 {{
            q.pop_front();
        }}
        q.push_back((level.to_owned(), component.to_owned(), trimmed_msg));
    }}
    start_client_log_uploader_once();
}}

fn strip_host_port(addr: &str) -> &str {{
    let trimmed = addr.trim();
    if let Some(rest) = trimmed.strip_prefix('[') {{
        if let Some(end) = rest.find(']') {{
            return &rest[..end];
        }}
    }}
    trimmed.split(':').next().unwrap_or(trimmed)
}}

fn probe_local_http_health(api_url: &str, timeout: Duration) -> bool {{
    let Some(rest) = api_url.strip_prefix("http://") else {{
        return false;
    }};
    let authority = rest.split('/').next().unwrap_or("").trim();
    if authority.is_empty() {{
        return false;
    }}
    let target = if authority.contains(':') {{
        authority.to_owned()
    }} else {{
        format!("{{authority}}:80")
    }};
    use std::net::{{TcpStream, ToSocketAddrs}};
    let Ok(addrs) = target.to_socket_addrs() else {{
        return false;
    }};
    for addr in addrs {{
        if let Ok(mut stream) = TcpStream::connect_timeout(&addr, timeout) {{
            let _ = stream.set_read_timeout(Some(timeout));
            let _ = stream.set_write_timeout(Some(timeout));
            let req = format!(
                "GET /api/health HTTP/1.1\\r\\nHost: {{authority}}\\r\\nConnection: close\\r\\n\\r\\n"
            );
            if stream.write_all(req.as_bytes()).is_ok() {{
                let mut buf = [0u8; 512];
                let mut total = 0usize;
                while total < buf.len() {{
                    match stream.read(&mut buf[total..]) {{
                        Ok(0) => break,
                        Ok(n) => {{
                            total += n;
                            let resp = String::from_utf8_lossy(&buf[..total]);
                            if (resp.starts_with("HTTP/1.1 200")
                                || resp.starts_with("HTTP/1.0 200"))
                                && resp.contains("\\"status\\":\\"ok\\"")
                                && resp.contains("\\"database\\":")
                            {{
                                return true;
                            }}
                        }}
                        Err(_) => break,
                    }}
                }}
            }}
        }}
    }}
    false
}}

fn probe_local_server_now() -> bool {{
    if PUBLIC_RENDEZVOUS_SERVER.is_empty()
        || PUBLIC_RENDEZVOUS_SERVER == LOCAL_RENDEZVOUS_SERVER
    {{
        return true;
    }}
    let timeout = Duration::from_millis(450);
    // Verify genuine internal RustDesk Console via HTTP /api/health to prevent
    // false positives from VPNs, transparent proxies, or foreign LANs reusing 192.168.101.55.
    if LOCAL_API_SERVER.starts_with("http://") {{
        return probe_local_http_health(LOCAL_API_SERVER, timeout);
    }}
    let target = if LOCAL_RENDEZVOUS_SERVER.contains(':') {{
        LOCAL_RENDEZVOUS_SERVER.to_owned()
    }} else {{
        format!("{{LOCAL_RENDEZVOUS_SERVER}}:{{RENDEZVOUS_PORT}}")
    }};
    use std::net::{{TcpStream, ToSocketAddrs}};
    if let Ok(addrs) = target.to_socket_addrs() {{
        for addr in addrs {{
            if TcpStream::connect_timeout(&addr, timeout).is_ok() {{
                return true;
            }}
        }}
    }}
    false
}}

pub fn invalidate_endpoint_cache() {{
    if let Ok(mut guard) = LOCAL_PROBE_CACHE.lock() {{
        *guard = None;
    }}
}}

pub fn is_local_server_reachable() -> bool {{
    if PUBLIC_RENDEZVOUS_SERVER.is_empty()
        || PUBLIC_RENDEZVOUS_SERVER == LOCAL_RENDEZVOUS_SERVER
    {{
        return true;
    }}
    const CACHE_TTL: Duration = Duration::from_secs(10);
    if let Some((reachable, checked_at)) = LOCAL_PROBE_CACHE.lock().ok().and_then(|g| *g) {{
        if checked_at.elapsed() < CACHE_TTL {{
            return reachable;
        }}
    }}
    let res = probe_local_server_now();
    if let Ok(mut guard) = LOCAL_PROBE_CACHE.lock() {{
        *guard = Some((res, Instant::now()));
    }}
    log::info!(
        "Enterprise endpoint probe: local ({{}}) reachable = {{}} -> using {{}}",
        LOCAL_RENDEZVOUS_SERVER,
        res,
        if res {{
            LOCAL_RENDEZVOUS_SERVER
        }} else {{
            PUBLIC_RENDEZVOUS_SERVER
        }}
    );
    res
}}

pub fn get_effective_rendezvous_server() -> String {{
    if is_local_server_reachable() || PUBLIC_RENDEZVOUS_SERVER.is_empty() {{
        LOCAL_RENDEZVOUS_SERVER.to_owned()
    }} else {{
        PUBLIC_RENDEZVOUS_SERVER.to_owned()
    }}
}}

pub fn get_effective_api_server() -> String {{
    if is_local_server_reachable() || PUBLIC_API_SERVER.is_empty() {{
        LOCAL_API_SERVER.to_owned()
    }} else {{
        PUBLIC_API_SERVER.to_owned()
    }}
}}

fn extract_port(addr: &str) -> Option<i32> {{
    let trimmed = addr.trim();
    let port_str = if let Some(rest) = trimmed.strip_prefix('[') {{
        rest.split("]:").nth(1)
    }} else {{
        trimmed.split(':').nth(1)
    }};
    port_str.and_then(|p| p.parse::<i32>().ok())
}}

fn effective_relay_endpoint(effective_rendezvous: &str) -> String {{
    let host = strip_host_port(effective_rendezvous);
    let relay_port = match extract_port(effective_rendezvous) {{
        Some(p) if p > 0 => p + 1,
        _ => RELAY_PORT,
    }};
    format!("{{host}}:{{relay_port}}")
}}

pub fn rewrite_relay_server(relay_server: String) -> String {{
    if PUBLIC_RENDEZVOUS_SERVER.is_empty()
        || PUBLIC_RENDEZVOUS_SERVER == LOCAL_RENDEZVOUS_SERVER
    {{
        return relay_server;
    }}
    let effective = get_effective_rendezvous_server();
    let trimmed = relay_server.trim();
    if trimmed.is_empty() {{
        return effective_relay_endpoint(&effective);
    }}
    let host = strip_host_port(trimmed);
    let local_host = strip_host_port(LOCAL_RENDEZVOUS_SERVER);
    let public_host = strip_host_port(PUBLIC_RENDEZVOUS_SERVER);
    if host.eq_ignore_ascii_case(local_host) || host.eq_ignore_ascii_case(public_host) {{
        return effective_relay_endpoint(&effective);
    }}
    relay_server
}}'''

    src, n2 = re.subn(
        r'pub const RS_PUB_KEY:\s*&str\s*=\s*"[^"]*";',
        lambda _: fallback_helpers,
        src,
        count=1,
    )
    if n2 != 1:
        raise RuntimeError(f"[patch_client] Failed to patch RS_PUB_KEY in {config_path}")

    # Force dynamic local/public fallback in Config::get_rendezvous_server(),
    # ignoring any stale custom-rendezvous-server / rendezvous_server saved in old RustDesk2.toml
    src = replace_once(
        src,
        """    pub fn get_rendezvous_server() -> String {
        let mut rendezvous_server = EXE_RENDEZVOUS_SERVER.read().unwrap().clone();
        if rendezvous_server.is_empty() {
            rendezvous_server = Self::get_option("custom-rendezvous-server");
        }
        if rendezvous_server.is_empty() {
            rendezvous_server = PROD_RENDEZVOUS_SERVER.read().unwrap().clone();
        }
        if rendezvous_server.is_empty() {
            rendezvous_server = CONFIG2.read().unwrap().rendezvous_server.clone();
        }
        if rendezvous_server.is_empty() {
            rendezvous_server = Self::get_rendezvous_servers()
                .drain(..)
                .next()
                .unwrap_or_default();
        }
        if !rendezvous_server.contains(':') {
            rendezvous_server = format!("{rendezvous_server}:{RENDEZVOUS_PORT}");
        }
        rendezvous_server
    }""",
        """    pub fn get_rendezvous_server() -> String {
        let mut rendezvous_server = get_effective_rendezvous_server();
        if !rendezvous_server.contains(':') {
            rendezvous_server = format!("{rendezvous_server}:{RENDEZVOUS_PORT}");
        }
        rendezvous_server
    }""",
        "Config::get_rendezvous_server forced local/public fallback",
    )

    # Force active effective server in Config::get_rendezvous_servers(), ignoring old RustDesk2.toml
    src = replace_once(
        src,
        """    pub fn get_rendezvous_servers() -> Vec<String> {
        let s = EXE_RENDEZVOUS_SERVER.read().unwrap().clone();
        if !s.is_empty() {
            return vec![s];
        }
        let s = Self::get_option("custom-rendezvous-server");
        if !s.is_empty() {
            return vec![s];
        }
        let s = PROD_RENDEZVOUS_SERVER.read().unwrap().clone();
        if !s.is_empty() {
            return vec![s];
        }
        let serial_obsolute = CONFIG2.read().unwrap().serial > SERIAL;
        if serial_obsolute {
            let ss: Vec<String> = Self::get_option("rendezvous-servers")
                .split(',')
                .filter(|x| x.contains('.'))
                .map(|x| x.to_owned())
                .collect();
            if !ss.is_empty() {
                return ss;
            }
        }
        return RENDEZVOUS_SERVERS.iter().map(|x| x.to_string()).collect();
    }""",
        """    pub fn get_rendezvous_servers() -> Vec<String> {
        vec![get_effective_rendezvous_server()]
    }""",
        "Config::get_rendezvous_servers forced local/public fallback",
    )

    config_path.write_text(src, encoding="utf-8")
    print(f"[patch_client] Hardcoded RENDEZVOUS_SERVERS, RS_PUB_KEY & Local->Public fallback in {config_path}")


def patch_common_rs(common_path: pathlib.Path) -> None:
    src = common_path.read_text(encoding="utf-8").replace("\r\n", "\n")

    # 1. Force dynamic local/public fallback in get_custom_rendezvous_server (ignore stale RustDesk2.toml)
    src = replace_once(
        src,
        """pub fn get_custom_rendezvous_server(custom: String) -> String {
    #[cfg(windows)]
    if let Ok(lic) = crate::platform::windows::get_license_from_exe_name() {
        if !lic.host.is_empty() {
            return lic.host.clone();
        }
    }
    if !custom.is_empty() {
        return custom;
    }
    if !config::PROD_RENDEZVOUS_SERVER.read().unwrap().is_empty() {
        return config::PROD_RENDEZVOUS_SERVER.read().unwrap().clone();
    }
    "".to_owned()
}""",
        """pub fn get_custom_rendezvous_server(custom: String) -> String {
    let _ = custom;
    config::get_effective_rendezvous_server()
}""",
        "get_custom_rendezvous_server forced fallback",
    )

    # 2. Force dynamic local/public internal API_SERVER (ignore stale api-server in RustDesk2.toml)
    src = replace_once(
        src,
        """fn get_api_server_(api: String, custom: String) -> String {
    #[cfg(windows)]
    if let Ok(lic) = crate::platform::windows::get_license_from_exe_name() {
        if !lic.api.is_empty() {
            return lic.api.clone();
        }
    }
    if !api.is_empty() {
        return api.to_owned();
    }
    let s0 = get_custom_rendezvous_server(custom);
    if !s0.is_empty() {
        let s = crate::increase_port(&s0, -2);
        if s == s0 {
            let s = if hbb_common::is_ipv6_str(&s) && !s.starts_with('[') {
                format!("[{s}]")
            } else {
                s
            };
            return format!("http://{}:{}", s, config::RENDEZVOUS_PORT - 2);
        } else {
            return format!("http://{}", s);
        }
    }
    "https://admin.rustdesk.com".to_owned()
}""",
        """fn get_api_server_(api: String, custom: String) -> String {
    let _ = (api, custom);
    config::get_effective_api_server()
}""",
        "get_api_server_ forced internal API_SERVER",
    )

    # 3. Disable official RustDesk update checks (https://api.rustdesk.com/version/latest)
    #    so end users never see official GitHub update prompts or overwrite the custom client.
    src = replace_once(
        src,
        """pub fn check_software_update() {
    if is_custom_client() {
        return;
    }
    let opt = LocalConfig::get_option(keys::OPTION_ENABLE_CHECK_UPDATE);
    if config::option2bool(keys::OPTION_ENABLE_CHECK_UPDATE, &opt) {
        std::thread::spawn(move || allow_err!(do_check_software_update()));
    }
}""",
        """pub fn check_software_update() {
    clear_software_update_url();
}""",
        "check_software_update disable official update check",
    )

    src = replace_once(
        src,
        """#[tokio::main(flavor = "current_thread")]
pub async fn do_check_software_update() -> hbb_common::ResultType<()> {
    let (request, url) =
        hbb_common::version_check_request(hbb_common::VER_TYPE_RUSTDESK_CLIENT.to_string());
    let proxy_conf = Config::get_socks();
    let tls_url = get_url_for_tls(&url, &proxy_conf);
    let tls_type = get_cached_tls_type(tls_url);
    let is_tls_not_cached = tls_type.is_none();
    let tls_type = tls_type.unwrap_or(TlsType::Rustls);
    let client = create_http_client_async(tls_type, false);
    let latest_release_response: ResultType<_> = match client.post(&url).json(&request).send().await
    {
        Ok(resp) => Ok((tls_type, resp)),
        Err(err) => {
            if is_tls_not_cached && err.is_request() {
                let tls_type = TlsType::NativeTls;
                let client = create_http_client_async(tls_type, false);
                match client.post(&url).json(&request).send().await {
                    Ok(resp) => Ok((tls_type, resp)),
                    Err(err) => Err(err.into()),
                }
            } else {
                Err(err.into())
            }
        }
    };
    let response_bytes = match latest_release_response {
        Ok((used_tls_type, response)) => {
            upsert_tls_cache(tls_url, used_tls_type, false);
            let status = response.status();
            if !status.is_success() {
                Err(anyhow!(
                    "Software update check failed with HTTP status: {status}"
                ))
            } else {
                response.bytes().await.map_err(|err| err.into())
            }
        }
        Err(err) => Err(err),
    };
    let result = response_bytes.and_then(process_software_update_check_response);
    if result.is_err() {
        clear_software_update_url();
    }
    result
}""",
        """pub fn do_check_software_update() -> hbb_common::ResultType<()> {
    clear_software_update_url();
    Ok(())
}""",
        "do_check_software_update disable official api.rustdesk.com",
    )

    common_path.write_text(src, encoding="utf-8")
    print(f"[patch_client] Patched {common_path} (dynamic local/public server, API_SERVER, & disabled official update)")


def patch_roaming_and_relay(
    mediator_path: pathlib.Path, client_rs_path: pathlib.Path, server_rs_path: pathlib.Path
) -> None:
    # 1. Invalidate local/public probe cache whenever rendezvous_mediator reconnects (e.g. Wi-Fi change)
    med_src = mediator_path.read_text(encoding="utf-8").replace("\r\n", "\n")
    med_src = replace_once(
        med_src,
        "            Config::reset_online();",
        """            hbb_common::config::invalidate_endpoint_cache();
            Config::reset_online();""",
        "rendezvous_mediator invalidate_endpoint_cache on reconnect",
    )
    mediator_path.write_text(med_src, encoding="utf-8")
    print(f"[patch_client] Patched {mediator_path} (instant re-probe on network switch)")

    # 2. Rewrite relay host to effective local/public IP when controller dials hbbr
    cli_src = client_rs_path.read_text(encoding="utf-8").replace("\r\n", "\n")
    cli_src = replace_once(
        cli_src,
        "        let relay_server = check_port(relay_server, RELAY_PORT);",
        "        let relay_server = check_port(hbb_common::config::rewrite_relay_server(relay_server), RELAY_PORT);",
        "client.rs create_relay rewrite_relay_server",
    )
    client_rs_path.write_text(cli_src, encoding="utf-8")
    print(f"[patch_client] Patched {client_rs_path} (controller relay local/public rewrite)")

    # 3. Rewrite relay host to effective local/public IP when controlled host dials hbbr
    srv_src = server_rs_path.read_text(encoding="utf-8").replace("\r\n", "\n")
    srv_src = replace_once(
        srv_src,
        "    let relay_server = crate::check_port(relay_server, RELAY_PORT);",
        "    let relay_server = crate::check_port(hbb_common::config::rewrite_relay_server(relay_server), RELAY_PORT);",
        "server.rs create_relay_connection_ rewrite_relay_server",
    )
    server_rs_path.write_text(srv_src, encoding="utf-8")
    print(f"[patch_client] Patched {server_rs_path} (host relay local/public rewrite)")


def patch_connection_page(conn_path: pathlib.Path) -> None:
    src = conn_path.read_text(encoding="utf-8").replace("\r\n", "\n")

    # Hide PeerTabPage (Recent / Favorites / LAN Discovery / Address Book / Devices) when NOT logged in
    src = replace_once(
        src,
        "            Expanded(child: PeerTabPage()),",
        """            Expanded(
              child: Obx(
                () => gFFI.userModel.userName.value.isNotEmpty
                    ? PeerTabPage()
                    : Center(
                        child: Padding(
                          padding: const EdgeInsets.all(24.0),
                          child: Column(
                            mainAxisSize: MainAxisSize.min,
                            children: [
                              Icon(Icons.lock_outline, size: 42, color: Colors.grey),
                              SizedBox(height: 12),
                              Text(
                                'Mode Client Remote',
                                style: TextStyle(
                                  fontSize: 15,
                                  fontWeight: FontWeight.w600,
                                ),
                              ),
                              SizedBox(height: 6),
                              Text(
                                'Login akun Admin / Teknisi IT di menu Settings -> Account untuk melihat daftar perangkat.',
                                textAlign: TextAlign.center,
                                style: TextStyle(fontSize: 13, color: Colors.grey),
                              ),
                            ],
                          ),
                        ),
                      ),
              ),
            ),""",
        "Hide PeerTabPage when not logged in",
    )

    conn_path.write_text(src, encoding="utf-8")
    print(f"[patch_client] Patched {conn_path} (hide peer tabs unless logged in)")


def patch_desktop_setting_page(setting_path: pathlib.Path) -> None:
    src = setting_path.read_text(encoding="utf-8").replace("\r\n", "\n")

    # Lock / hide Network tab completely so users cannot modify ID Server, Relay, API, Key, or Direct IP
    src = replace_once(
        src,
        """    if (!bind.isDisableSettings() &&
        bind.mainGetBuildinOption(key: kOptionHideNetworkSetting) != 'Y')
      SettingsTabKey.network,""",
        """    // Locked by enterprise custom build: Network tab is hidden
    // if (!bind.isDisableSettings() &&
    //     bind.mainGetBuildinOption(key: kOptionHideNetworkSetting) != 'Y')
    //   SettingsTabKey.network,""",
        "Lock/hide SettingsTabKey.network",
    )

    setting_path.write_text(src, encoding="utf-8")
    print(f"[patch_client] Patched {setting_path} (Network settings tab locked/hidden)")


def patch_server_connection(conn_rs_path: pathlib.Path) -> None:
    src = conn_rs_path.read_text(encoding="utf-8").replace("\r\n", "\n")

    # 1. Tag Windows RemoteSend clipboard file audit (Target PC -> Controller PC)
    src = replace_once(
        src,
        """                                    conn.post_file_audit(
                                        FileAuditType::RemoteSend,
                                        "",
                                        files,
                                        json!({}),
                                    );""",
        """                                    conn.post_file_audit(
                                        FileAuditType::RemoteSend,
                                        "",
                                        files,
                                        json!({"method": "clipboard"}),
                                    );""",
        "Windows clipboard RemoteSend audit method tag",
    )

    # 2. Tag incoming Cliprdr::Files RemoteReceive audit (Controller PC -> Target PC)
    src = replace_once(
        src,
        """                    if let Some(cliprdr::Union::Files(files)) = &clip.union {
                        self.post_file_audit(
                            FileAuditType::RemoteReceive,
                            "",
                            files
                                .files
                                .iter()
                                .map(|f| (f.name.clone(), f.size as i64))
                                .collect::<Vec<(String, i64)>>(),
                            json!({}),
                        );""",
        """                    if let Some(cliprdr::Union::Files(files)) = &clip.union {
                        self.post_file_audit(
                            FileAuditType::RemoteReceive,
                            "",
                            files
                                .files
                                .iter()
                                .map(|f| (f.name.clone(), f.size as i64))
                                .collect::<Vec<(String, i64)>>(),
                            json!({"method": "clipboard"}),
                        );""",
        "Cliprdr::Files RemoteReceive audit method tag",
    )

    # 3. Tag Unix clipboard RemoteSend audit (for consistency on Linux/macOS builds)
    src = replace_once(
        src,
        """                                        self.post_file_audit(
                                            FileAuditType::RemoteSend,
                                            "",
                                            files
                                                .files
                                                .iter()
                                                .map(|f| (f.name.clone(), f.size as i64))
                                                .collect::<Vec<(String, i64)>>(),
                                            json!({}),
                                        );""",
        """                                        self.post_file_audit(
                                            FileAuditType::RemoteSend,
                                            "",
                                            files
                                                .files
                                                .iter()
                                                .map(|f| (f.name.clone(), f.size as i64))
                                                .collect::<Vec<(String, i64)>>(),
                                            json!({"method": "clipboard"}),
                                        );""",
        "Unix clipboard RemoteSend audit method tag",
    )

    conn_rs_path.write_text(src, encoding="utf-8")
    print(f"[patch_client] Patched {conn_rs_path} (explicit clipboard audit tags)")


def patch_windows_clipboard(win_clip_path: pathlib.Path) -> None:
    src = win_clip_path.read_text(encoding="utf-8").replace("\r\n", "\n")

    # Also include directories when copying folders via Ctrl+C / Ctrl+V on Windows
    src = replace_once(
        src,
        """                        Ok(meta) => {
                            if meta.is_file() {
                                files.push((n.to_owned(), meta.len()));
                            }
                        }""",
        """                        Ok(meta) => {
                            if meta.is_file() {
                                files.push((n.to_owned(), meta.len()));
                            } else if meta.is_dir() {
                                files.push((n.to_owned(), 0));
                            }
                        }""",
        "Windows clipboard include copied folders in audit",
    )

    win_clip_path.write_text(src, encoding="utf-8")
    print(f"[patch_client] Patched {win_clip_path} (include folders in clipboard audit)")


def patch_hbb_lib(hbb_lib_path: pathlib.Path) -> None:
    src = hbb_lib_path.read_text(encoding="utf-8").replace("\r\n", "\n")

    src = replace_once(
        src,
        """            use flexi_logger::*;
            if let Ok(x) = Logger::try_with_env_or_str("debug,reqwest=warn,hyper_util=warn,rustls=warn,webrtc-sctp=warn,webrtc=warn,webrtc_ice::agent::agent_internal=error,webrtc::peer_connection=error,smithay_client_toolkit=warn") {
                logger_holder = x
                    .log_to_file(FileSpec::default().directory(path))
                    .write_mode(if _is_async {
                        WriteMode::Async
                    } else {
                        WriteMode::Direct
                    })
                    .format(opt_format)""",
        """            config::set_client_log_process(_name);
            fn enterprise_format_and_capture(
                w: &mut dyn std::io::Write,
                now: &mut flexi_logger::DeferredNow,
                record: &log::Record,
            ) -> Result<(), std::io::Error> {
                if record.level() <= log::Level::Warn {
                    let comp = record.file().unwrap_or_else(|| record.target());
                    config::enqueue_client_error_log(
                        record.level().as_str(),
                        comp,
                        format!("{}", record.args()),
                    );
                }
                flexi_logger::opt_format(w, now, record)
            }
            use flexi_logger::*;
            if let Ok(x) = Logger::try_with_env_or_str("debug,reqwest=warn,hyper_util=warn,rustls=warn,webrtc-sctp=warn,webrtc=warn,webrtc_ice::agent::agent_internal=error,webrtc::peer_connection=error,smithay_client_toolkit=warn") {
                logger_holder = x
                    .log_to_file(FileSpec::default().directory(path))
                    .write_mode(if _is_async {
                        WriteMode::Async
                    } else {
                        WriteMode::Direct
                    })
                    .format(enterprise_format_and_capture)""",
        "hbb_common init_log error capture hook",
    )

    hbb_lib_path.write_text(src, encoding="utf-8")
    print(f"[patch_client] Patched {hbb_lib_path} (automatic ERROR/WARN log shipping to server)")


def patch_self_hosted_updater(
    updater_path: pathlib.Path, download_path: pathlib.Path
) -> None:
    # 1. Allow HTTP & HTTPS download from internal self-hosted server in src/updater/download.rs
    #    (while keeping full byte-size and SHA-256 verification intact)
    dl_src = download_path.read_text(encoding="utf-8").replace("\r\n", "\n")
    dl_src = replace_once(
        dl_src,
        "    let client = create_http_client_with_url_strict(download_url)?;",
        "    let client = crate::hbbs_http::create_http_client_with_url(download_url);",
        "updater download allow internal HTTP/HTTPS client",
    )
    download_path.write_text(dl_src, encoding="utf-8")
    print(f"[patch_client] Patched {download_path} (allow internal HTTP/HTTPS verified download)")

    # 2. Replace official GitHub check_update with IT-controlled self-hosted silent auto-update
    up_src = updater_path.read_text(encoding="utf-8").replace("\r\n", "\n")
    up_src = replace_once(
        up_src,
        "pub const DUR_ONE_DAY: Duration = Duration::from_secs(60 * 60 * 24);",
        "pub const DUR_ONE_DAY: Duration = Duration::from_secs(60 * 60);",
        "updater check interval 1 hour",
    )

    up_src = replace_once(
        up_src,
        """fn check_update(manually: bool) -> ResultType<()> {
    // On macOS, auto-update is handled by check_update_as_root() in the service process.
    // The shared check_update() path is only used for manual update checks from the GUI.
    #[cfg(target_os = "macos")]
    if !manually {
        return Ok(());
    }
    #[cfg(target_os = "windows")]
    let update_msi = crate::platform::is_msi_installed()? && !crate::is_custom_client();
    #[cfg(not(target_os = "windows"))]
    let update_msi = false;
    if !(manually || config::Config::get_bool_option(keys::OPTION_ALLOW_AUTO_UPDATE)) {
        return Ok(());
    }
    do_check_software_update()?;

    let update_url = crate::common::SOFTWARE_UPDATE_URL.lock().unwrap().clone();
    if update_url.is_empty() {
        log::debug!("No update available.");
    } else {
        let update_format = current_update_format(update_msi);
        if update_format == "unknown" {
            log::debug!("Automatic update is not supported on this platform.");
            return Ok(());
        }
        let query = crate::update_metadata::UpdateArtifactQuery {
            platform: current_update_platform(),
            arch: current_update_arch(),
            format: update_format,
        };
        let artifact = verified_update_artifact_from_release_page_url(&update_url, &query)?;
        let download_url = artifact.url.as_str();
        #[cfg(target_os = "windows")]
        let version = artifact.version.as_str();
        #[cfg(target_os = "windows")]
        log::debug!("New version available: {}", &version);
        let Some(file_path) = get_update_download_file_from_url(download_url) else {
            bail!("Failed to get the file path from the URL: {}", download_url);
        };
        ensure_verified_update_artifact(download_url, &file_path, artifact.size, &artifact.sha256)?;
        // We have checked if the `conns` is empty before, but we need to check again.
        // No need to care about the downloaded file here, because it's rare case that the `conns` are empty
        // before the download, but not empty after the download.
        if has_no_active_conns() {
            #[cfg(target_os = "windows")]
            update_new_version(update_msi, version, &file_path, &artifact.sha256);
            #[cfg(target_os = "macos")]
            {
                let Some(file_path) = file_path.to_str() else {
                    bail!("Invalid UTF-8 path: {}", file_path.display());
                };
                crate::platform::macos::update_to_verified_dmg(
                    file_path,
                    &artifact.sha256,
                    Some(artifact.size),
                )?;
            }
        }
    }
    Ok(())
}""",
        """fn check_update(manually: bool) -> ResultType<()> {
    let _ = manually;
    #[cfg(target_os = "windows")]
    {
        let api_base = config::get_effective_api_server();
        if api_base.is_empty() {
            return Ok(());
        }
        let device_id = config::Config::get_id();
        let check_url = format!(
            "{}/api/client-update/latest?platform=windows&arch={}&current={}&id={}",
            api_base.trim_end_matches('/'),
            current_update_arch(),
            crate::VERSION,
            device_id
        );
        let http_client = crate::hbbs_http::create_http_client_with_url(&check_url);
        let resp = http_client.get(&check_url).send()?;
        if !resp.status().is_success() {
            bail!(
                "Enterprise update check failed with HTTP status: {}",
                resp.status()
            );
        }
        let payload: serde_json::Value = resp.json()?;
        if !payload
            .get("available")
            .and_then(|v| v.as_bool())
            .unwrap_or(false)
        {
            log::debug!("Enterprise update: no active release.");
            return Ok(());
        }
        let version = payload
            .get("version")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .trim();
        let sha256 = payload
            .get("sha256")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .trim();
        let size = payload.get("size").and_then(|v| v.as_u64()).unwrap_or(0);
        let download_path = payload
            .get("download_path")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .trim();
        let force_reapply = payload
            .get("force_update")
            .and_then(|v| v.as_bool())
            .unwrap_or(false);
        if version.is_empty() || sha256.len() != 64 || size == 0 || download_path.is_empty() {
            bail!("Enterprise update metadata incomplete");
        }
        let current_ver_num = hbb_common::get_version_number(crate::VERSION);
        let target_ver_num = hbb_common::get_version_number(version);
        let should_update = if target_ver_num > current_ver_num {
            true
        } else {
            force_reapply && target_ver_num >= current_ver_num
        };
        if !should_update {
            log::debug!(
                "Enterprise update: current {} is up to date (server {})",
                crate::VERSION,
                version
            );
            return Ok(());
        }
        let marker_path = std::env::temp_dir().join("rustdesk-enterprise-applied-sha256.txt");
        if let Ok(prev_sha) = std::fs::read_to_string(&marker_path) {
            if prev_sha.trim().eq_ignore_ascii_case(sha256) {
                log::debug!(
                    "Enterprise update: release {} ({}) already applied previously, skipping.",
                    version,
                    &sha256[..8]
                );
                return Ok(());
            }
        }
        let download_url = if download_path.starts_with("http://")
            || download_path.starts_with("https://")
        {
            download_path.to_owned()
        } else {
            format!("{}{}", api_base.trim_end_matches('/'), download_path)
        };
        let safe_ver: String = version
            .chars()
            .map(|c| {
                if c.is_ascii_alphanumeric() || c == '.' || c == '-' || c == '_' {
                    c
                } else {
                    '_'
                }
            })
            .collect();
        let file_path = std::env::temp_dir().join(format!("rustdesk-enterprise-{}.exe", safe_ver));
        log::info!(
            "Enterprise update available: {} -> {} (size={}, sha256={}...)",
            crate::VERSION,
            version,
            size,
            &sha256[..8]
        );
        ensure_verified_update_artifact(&download_url, &file_path, size, sha256)?;
        if has_no_active_conns() {
            let _ = std::fs::write(&marker_path, sha256);
            log::info!(
                "Enterprise update: launching silent install for version {}",
                version
            );
            update_new_version(false, version, &file_path, sha256);
        } else {
            log::info!(
                "Enterprise update: active remote session detected, deferring install of {}",
                version
            );
        }
    }
    Ok(())
}""",
        "updater check_update self-hosted silent auto-update",
    )

    updater_path.write_text(up_src, encoding="utf-8")
    print(f"[patch_client] Patched {updater_path} (self-hosted silent auto-update with SHA-256 verification)")


def patch_client_version(cargo_toml_path: pathlib.Path, client_version: str) -> None:
    clean = client_version.strip().lstrip("vV")
    if not clean:
        return
    if not re.match(r"^\d+\.\d+\.\d+([.-][a-zA-Z0-9]+)?$", clean):
        raise RuntimeError(
            f"[patch_client] Invalid CLIENT_VERSION '{client_version}'. Expected format like 1.5.6"
        )
    src = cargo_toml_path.read_text(encoding="utf-8").replace("\r\n", "\n")
    updated, count = re.subn(
        r'(?m)^(\[package\][\s\S]*?^version\s*=\s*")[^"]+(")',
        rf'\g<1>{clean}\g<2>',
        src,
        count=1,
    )
    if count != 1:
        raise RuntimeError(f"[patch_client] Failed to update [package] version in {cargo_toml_path}")
    cargo_toml_path.write_text(updated, encoding="utf-8")
    print(f"[patch_client] Set Cargo.toml package version -> {clean}")


def derive_api_url(server_addr: str) -> str:
    """Derive default API server URL (ID port - 2, or 21114 if no explicit port)."""
    s = server_addr.strip()
    if ":" in s and not s.endswith("]"):
        host, port_str = s.rsplit(":", 1)
        try:
            api_port = int(port_str) - 2
            return f"http://{host}:{api_port}"
        except ValueError:
            pass
    return f"http://{s}:21114"


def main() -> None:
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()

    server_host = os.environ.get("RENDEZVOUS_SERVER", "").strip()
    pub_key = os.environ.get("RS_PUB_KEY", "").strip()
    api_server = os.environ.get("API_SERVER", "").strip()
    public_server = os.environ.get("PUBLIC_RENDEZVOUS_SERVER", "").strip()
    public_api = os.environ.get("PUBLIC_API_SERVER", "").strip()
    client_version = os.environ.get("CLIENT_VERSION", "").strip()

    if not server_host or not pub_key:
        raise RuntimeError(
            "[patch_client] Environment variables RENDEZVOUS_SERVER and RS_PUB_KEY are required."
        )
    if not api_server:
        api_server = derive_api_url(server_host)
    if public_server and not public_api:
        public_api = derive_api_url(public_server)

    print(f"[patch_client] Target root   : {root}")
    print(f"[patch_client] Local server  : {server_host}")
    print(f"[patch_client] Local API     : {api_server}")
    print(f"[patch_client] Public server : {public_server or '(disabled)'}")
    print(f"[patch_client] Public API    : {public_api or '(disabled)'}")
    print(f"[patch_client] Public key    : {pub_key[:10]}... (len={len(pub_key)})")
    print(f"[patch_client] Client ver    : {client_version or '(Cargo.toml default)'}")

    if client_version:
        patch_client_version(root / "Cargo.toml", client_version)

    patch_hbb_config(
        root / "libs" / "hbb_common" / "src" / "config.rs",
        server_host,
        pub_key,
        api_server,
        public_server,
        public_api,
    )
    patch_hbb_lib(root / "libs" / "hbb_common" / "src" / "lib.rs")
    patch_common_rs(root / "src" / "common.rs")
    patch_self_hosted_updater(
        root / "src" / "updater.rs",
        root / "src" / "updater" / "download.rs",
    )
    patch_roaming_and_relay(
        root / "src" / "rendezvous_mediator.rs",
        root / "src" / "client.rs",
        root / "src" / "server.rs",
    )
    patch_connection_page(
        root / "flutter" / "lib" / "desktop" / "pages" / "connection_page.dart"
    )
    patch_desktop_setting_page(
        root / "flutter" / "lib" / "desktop" / "pages" / "desktop_setting_page.dart"
    )
    patch_server_connection(root / "src" / "server" / "connection.rs")
    patch_windows_clipboard(
        root / "libs" / "clipboard" / "src" / "platform" / "windows.rs"
    )

    print("[patch_client] All custom client patches applied successfully!")


if __name__ == "__main__":
    main()
