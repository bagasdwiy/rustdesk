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

    common_path.write_text(src, encoding="utf-8")
    print(f"[patch_client] Patched {common_path} (dynamic local/public server & API_SERVER)")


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

    patch_hbb_config(
        root / "libs" / "hbb_common" / "src" / "config.rs",
        server_host,
        pub_key,
        api_server,
        public_server,
        public_api,
    )
    patch_common_rs(root / "src" / "common.rs")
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
