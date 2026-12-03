#!/usr/bin/env python3
"""
Custom RustDesk Client Patcher (for GitHub Actions / Custom Build)
==================================================================
Applies 3 enterprise customizations to official `rustdesk/rustdesk` sources:
1. Hardcodes ID/Rendezvous Server, Relay fallback, API Server, and Public Key
   (and forces server config priority so no .bat setup script is needed).
2. Hides the bottom peer panel (Recent / Favorites / LAN Discovery / Address Book / Devices)
   whenever the client is NOT logged in. Once Admin/Technician logs in, the full panel appears.
3. Locks/hides the Network settings tab so end users cannot change server, key, or Direct IP.

Environment variables (supplied via GitHub Actions Secrets):
  RENDEZVOUS_SERVER  e.g. 192.168.101.55 (or remote.company.com)
  RS_PUB_KEY         e.g. rQdbr7wNDZWB14I7y0oJw2RIHNwNWFg0bY+zA1DNkQQ=
  API_SERVER         e.g. http://192.168.101.55:21114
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


def patch_hbb_config(config_path: pathlib.Path, server_host: str, pub_key: str) -> None:
    src = config_path.read_text(encoding="utf-8").replace("\r\n", "\n")

    # Replace default RENDEZVOUS_SERVERS constant
    src, n1 = re.subn(
        r'pub const RENDEZVOUS_SERVERS:\s*&\[&str\]\s*=\s*&\[[^\]]*\];',
        f'pub const RENDEZVOUS_SERVERS: &[&str] = &["{escape_rust_str(server_host)}"];',
        src,
        count=1,
    )
    if n1 != 1:
        raise RuntimeError(f"[patch_client] Failed to patch RENDEZVOUS_SERVERS in {config_path}")

    # Replace default RS_PUB_KEY constant
    src, n2 = re.subn(
        r'pub const RS_PUB_KEY:\s*&str\s*=\s*"[^"]*";',
        f'pub const RS_PUB_KEY: &str = "{escape_rust_str(pub_key)}";',
        src,
        count=1,
    )
    if n2 != 1:
        raise RuntimeError(f"[patch_client] Failed to patch RS_PUB_KEY in {config_path}")

    config_path.write_text(src, encoding="utf-8")
    print(f"[patch_client] Hardcoded RENDEZVOUS_SERVERS & RS_PUB_KEY in {config_path}")


def patch_common_rs(common_path: pathlib.Path, server_host: str, api_server: str) -> None:
    src = common_path.read_text(encoding="utf-8").replace("\r\n", "\n")
    rs_host = escape_rust_str(server_host)
    rs_api = escape_rust_str(api_server.rstrip("/"))

    # 1. Force hardcoded fallback in get_custom_rendezvous_server so client always uses internal server
    src = replace_once(
        src,
        """    if !config::PROD_RENDEZVOUS_SERVER.read().unwrap().is_empty() {
        return config::PROD_RENDEZVOUS_SERVER.read().unwrap().clone();
    }
    "".to_owned()
}""",
        f"""    if !config::PROD_RENDEZVOUS_SERVER.read().unwrap().is_empty() {{
        return config::PROD_RENDEZVOUS_SERVER.read().unwrap().clone();
    }}
    "{rs_host}".to_owned()
}}""",
        "get_custom_rendezvous_server fallback",
    )

    # 2. Replace fallback API server URL ("https://admin.rustdesk.com") with hardcoded internal API_SERVER
    src = replace_once(
        src,
        '    "https://admin.rustdesk.com".to_owned()\n}',
        f'    "{rs_api}".to_owned()\n}}',
        "get_api_server_ fallback",
    )

    common_path.write_text(src, encoding="utf-8")
    print(f"[patch_client] Hardcoded server & API_SERVER fallbacks in {common_path}")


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


def main() -> None:
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()

    server_host = os.environ.get("RENDEZVOUS_SERVER", "").strip()
    pub_key = os.environ.get("RS_PUB_KEY", "").strip()
    api_server = os.environ.get("API_SERVER", "").strip()

    if not server_host or not pub_key:
        raise RuntimeError(
            "[patch_client] Environment variables RENDEZVOUS_SERVER and RS_PUB_KEY are required."
        )
    if not api_server:
        api_server = f"http://{server_host}:21114"

    print(f"[patch_client] Target root : {root}")
    print(f"[patch_client] Server host : {server_host}")
    print(f"[patch_client] API server  : {api_server}")
    print(f"[patch_client] Public key  : {pub_key[:10]}... (len={len(pub_key)})")

    patch_hbb_config(root / "libs" / "hbb_common" / "src" / "config.rs", server_host, pub_key)
    patch_common_rs(root / "src" / "common.rs", server_host, api_server)
    patch_connection_page(
        root / "flutter" / "lib" / "desktop" / "pages" / "connection_page.dart"
    )
    patch_desktop_setting_page(
        root / "flutter" / "lib" / "desktop" / "pages" / "desktop_setting_page.dart"
    )

    print("[patch_client] All custom client patches applied successfully!")


if __name__ == "__main__":
    main()
