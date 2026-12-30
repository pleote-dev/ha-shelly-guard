<p align="center">
  <img src="images/icon.png" alt="Shelly Guard" width="128" />
</p>

<p align="center">
  <strong>🇬🇧 English</strong> · <a href="README.pt.md">🇵🇹 Português</a>
</p>

# Shelly Guard — Custom Integration for Home Assistant (HACS)

[![Buy Me A Coffee](https://img.shields.io/badge/Buy%20Me%20a%20Coffee-ffdd00?style=for-the-badge&logo=buy-me-a-coffee&logoColor=black)](https://www.buymeacoffee.com/pleote)

**Shelly Guard** is a custom integration for **Home Assistant** (installable via **HACS** and configured 100% through the UI) that protects your **Shelly (Gen1, Gen2, Gen3, and Gen4)** devices against accidental factory resets and hardware failures, providing **versioned automatic backups**, **auto-restore**, **Range Extender support**, **warranty tracking**, and a **dedicated sidebar dashboard**.

---

![Shelly Guard Dashboard](images/dashboard.jpg)

---

> **Disclaimer:** Shelly Guard is an independent community project. It is **not** affiliated with, endorsed by, or officially connected to **Shelly** / **Shelly Group** (Allterco Robotics) or **Home Assistant**.

---

## Features

* **100% UI-Configured (HACS):** Install via HACS and configure directly under *Settings → Devices & Services* (Config Flow & Options Flow, with English and Portuguese translations).
* **Versioned Automatic Backups (1 Auto Snapshot per Firmware Version):** Backs up every Shelly device known to Home Assistant (full config, names, profiles, relays/covers, actions, scripts, schedules, webhooks, and KVS). Uses a stable configurable-fields digest (ignoring volatile runtime fields like `time`/`unixtime`) so identical configs always keep only the **oldest** automatic snapshot (preserving the true timestamp since the configuration was set). Firmware-only upgrades automatically preserve the previous firmware's backup and create 1 automatic snapshot for the new version; extra snapshots on the same firmware can be created manually anytime via **Backup Now**.
* **Per-Device Backup Policy & Safe Defaults:** Each device has dedicated toggles for **Allow backups**, **Auto-backup when configuration changes** (defaults to `Off` so manual tweaks are never silently overwritten — instead, differences are flagged for review), and **Allow Auto-Restore** (defaults to `Off`; only triggers on accidental factory resets with standard name + missing `shelly_guard` KVS marker, or when explicitly selected for batch Restore).
* **Side-by-Side Configuration Comparison:** Compare any saved backup against another snapshot or against the **live device** side by side, with a *Show only differences* toggle, secret masking, and one-click actions to **Save Live as Backup** or **Restore Left Backup**.
* **Safe Restore with LAN IP Conflict & Reachability Pre-Flight Checks:** Before restoring a backup that changes a static IP, Shelly Guard probes the local network (HTTP `/shelly`, TCP ports, ping, ARP, and HA inventory) and blocks the restore with a clear warning if the target IP is already in use, avoiding IP collisions. Also checks device reachability first and redacts credentials from error logs.
* **Automatic Hardening:** Disables *factory reset from switch/input* (preventing accidental resets from toggling a wall switch 5×) and ensures every device has a configured name.
* **Factory-Reset Detection & Auto-Restore:** Detects devices that return in factory-default state (requiring both empty/standard `shelly*-<MAC>` name and missing `shelly_guard` KVS marker on Gen2+, plus per-device Auto-Restore enabled; notifying you for manual restore on Gen1) and restores their full configuration from backup (including static IP and authentication).
* **Neighbor AP Scan for Reset Devices:** If a Shelly goes offline, asks nearby online Gen2+ Shellys to run `WiFi.Scan` and notifies you of its recovery SSID (`Shelly...`) and nearest neighbor.
* **Full Range Extender Support (Gen2+/Pro):**
  * Uses `host:port` (NAT `mport`) across all operations;
  * Queries `WiFi.ListAPClients` on Range Extender hosts before raising false factory-reset alerts;
  * Notifies you of the new Range Extender `host:port` so you can apply it with the Shelly integration's Reconfigure option in Home Assistant.
* **Faulty List & New Device Onboarding Wizard:**
  * Manually mark any device as **Faulty** (preserving its latest backup and invoice/warranty details even if removed from HA);
  * Whenever **any new Shelly** joins Home Assistant, an onboarding modal lets you immediately fill in its **purchase date, warranty, store, invoice, and notes** while choosing whether it is a **brand-new device** (running initial hardening + backup) or a **replacement for a faulty/offline device** (automatically restoring the old device's backup onto the new hardware and archiving the old unit as *Replaced*).
* **Per-Device Menu (Backup Now, Per-Backup Restore, Compare, Logs & Warranty):**
  * Individual device modal displays exact backup timestamp, SHA-256 snapshot digest, version count, switch-reset protection status, and **Per-Device Backup Policy** toggles;
  * Lists all **Saved Backups** (`[Auto]` / `[Manual]`, timestamp, hash, and firmware version) with inline **Compare**, **Dry Run**, and **Restore** buttons right next to each backup so you can pick the exact snapshot to restore (plus an **Other device / IP** option for hardware replacement or IP override);
  * Displays **Recent Device Logs** per device (including deduplicated "kept oldest backup" and connection diagnostics);
  * Stores **purchase date**, **warranty duration** (default 36 months), **vendor/store**, **invoice number**, and notes per device (in `/share/shelly_guard/metadata.json`), highlighting store + invoice on faulty units for quick RMA claims.
* **Global Settings Menu (Retention & Fleet-Wide Configuration):**
  * Configure **Max backups per device** (`1–100`) directly from Global Settings;
  * Individual **Apply to All** buttons (plus optional **Dry Run** simulation) for **DNS** and **Gateway** (static-IP devices only, safely skipping DHCP and devices with incomplete network config), **Switch Factory Reset Lock**, **SNTP/NTP server**, **Timezone**, **Eco Mode**, **Shelly Cloud**, **Bluetooth (BLE · Gen2+)**, and **Local Discovery (mDNS)**.
* **Dedicated Admin Sidebar Dashboard (`Shelly Guard`):**
  * Admin-only sidebar panel, HTTP views, and services, with automatic **English / Portuguese** UI localization following your Home Assistant user language;
  * Header shortcuts for **Global Settings**, **Reload**, selection-scoped **Backup** and **Restore** (prompting to select devices when none are checked), and **Full Check** (checks status and flags configuration differences without overwriting backups);
  * Compact clickable KPIs (**Backup / Devices**, **Problems / Diffs**, Online, Offline, Faulty, Upgrades, Range Extender), quick filter chips, live search, multi-select checkboxes with batch actions, **sortable & resizable table columns persisted per user/device**, thin scrollbars, friendly clickable offline links jumping directly to device logs, direct `http://host:port` links, and active **Upgrade** / **Check** buttons.
* **Optional Integrations:** Sync names/areas to **NetAlertX** (configured in Options), audit duplicate scripts/webhooks, and manage **ASUS Router** DHCP static reservations (using optional router credentials configured in Options).

---

## Installation via HACS (Recommended)

Click the button below to open this repository directly in HACS on your Home Assistant instance:

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=pleote-dev&repository=ha-shelly-guard&category=integration)

Or manually:

1. In Home Assistant, open **HACS** → **⋮** (top-right) → **Custom repositories**.
2. Add `https://github.com/pleote-dev/ha-shelly-guard` with category **Integration** → **Add**.
3. Search for **Shelly Guard** → **Download** → **Restart Home Assistant**.
4. Go to **Settings → Devices & Services → Add Integration** → search for **Shelly Guard**.
5. Review the options (backup directory, check interval, `auto_restore`, `harden`, optional notification service) and click **Submit**.

The **Shelly Guard** panel will appear automatically in your sidebar and `sensor.shelly_guard` will become active.

### Manual Installation (without HACS)
Copy `custom_components/shelly_guard` into `/config/custom_components/shelly_guard`, restart Home Assistant, and add **Shelly Guard** under **Settings → Devices & Services**.

---

## Available Services

| Service | Description |
| --- | --- |
| `shelly_guard.check` | Checks all Shellys, applies hardening, resolves Range Extender clients / resets, and updates backups. |
| `shelly_guard.check_device` | Runs check, hardening, and backup for a single device (`mac: "AABBCCDDEEFF"`), protecting saved backups if factory-reset is detected. |
| `shelly_guard.backup_all` | Immediately backs up all reachable Shelly devices. |
| `shelly_guard.backup_device` | Immediately backs up a single Shelly device (`mac`, optional `force`), recording a new snapshot version whenever parameters changed. |
| `shelly_guard.restore` | Restores a device from backup (`mac`, optional `version`, optional `host`, `dry_run: true\|false`, optional `backup_mac` for hardware replacement). |
| `shelly_guard.scan` | Asks online Gen2+ Shellys to scan Wi-Fi for factory-reset APs. |
| `shelly_guard.audit` | Lists (and with `fix: true` removes) duplicate scripts and webhooks on Gen2+. |
| `shelly_guard.router_dhcp` | Compares/adds static DHCP reservations on an ASUS router (skips Range Extender clients). |
| `shelly_guard.sync_netalertx` | Pushes HA device names and areas to NetAlertX (when configured in Options). |
| `shelly_guard.set_metadata` | Saves purchase date, warranty months, vendor, invoice number, and notes for a device. |
| `shelly_guard.set_lifecycle` | Marks a device as `active`, `faulty`, or `replaced`. |
| `shelly_guard.set_backup_flags` | Configures per-device `backup_enabled`, `auto_backup_on_change`, and `auto_restore_enabled` flags. |
| `shelly_guard.confirm_new_device` | Confirms a newly detected Shelly as a brand-new device. |
| `shelly_guard.replace_device` | Restores backup from `old_mac` onto `new_mac` and archives the old device as replaced. |
| `shelly_guard.apply_global_setting` | Applies a single global setting (`dns`, `gateway`, `disable_switch_reset`, `sntp_server`, `timezone`, `eco_mode`, `cloud_enabled`, `ble_enabled`, `discoverable`) across all reachable active Shellys (supports `dry_run`). |
| `shelly_guard.reload` | Reloads the Shelly Guard integration. |

---

## Range Extender Notes

* On Gen2/Pro Shellys, **Range Extender** uses NAT (`192.168.33.0/24`) and exposes each client on a dedicated port of the host Shelly (`http://<HOST_IP>:<mport>`).
* To keep `mport` stable across reboots, set a **static IP** in `192.168.33.x` on the client Shelly and disable its own AP.
* If a Shelly switches to a Range Extender (or its `mport` changes), Shelly Guard automatically discovers it via `WiFi.ListAPClients` and notifies you with the new `host:port` so you can update it via the Shelly integration's Reconfigure option.

---

## ☕ Support this project

If Shelly Guard saved your devices or helped you out, consider supporting ongoing development:

[![Buy Me A Coffee](https://img.shields.io/badge/Buy%20Me%20a%20Coffee-ffdd00?style=for-the-badge&logo=buy-me-a-coffee&logoColor=black)](https://www.buymeacoffee.com/pleote)

---

## License

MIT — see [LICENSE](LICENSE).
