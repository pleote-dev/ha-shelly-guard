"""Pure-Python Shelly Guard engine (Gen1/Gen2+ HTTP/RPC, backup, hardening, restore, scans)."""

from __future__ import annotations

import base64
import datetime
import hashlib
import html as _html
import ipaddress
import json
import os
import re as _re
import socket
import subprocess
import sys
import threading
import time
from typing import Any

import requests
import urllib3

from .const import DEFAULT_WARRANTY_MONTHS, HTTP_TIMEOUT, MARKER_KEY


def resolve_dir(preferred: str, fallback: str = "/share/shelly_guard") -> str:
    for d in (preferred, fallback):
        if not d:
            continue
        try:
            os.makedirs(d, exist_ok=True)
            probe = os.path.join(d, ".write_test")
            with open(probe, "w", encoding="utf-8") as f:
                f.write("ok")
            os.remove(probe)
            return d
        except Exception:
            continue
    return fallback


def norm_mac(mac: Any) -> str | None:
    m = "".join(c for c in str(mac) if c.isalnum()).upper()
    return m if len(m) == 12 else None


def colon_mac(mac: Any) -> str | None:
    m = norm_mac(mac)
    return ":".join(m[i : i + 2] for i in range(0, 12, 2)).lower() if m else None


def dev_addr(dev: dict[str, Any]) -> str:
    h = str(dev["host"])
    p = int(dev.get("port") or 80)
    return f"{h}:{p}" if (p != 80 and ":" not in h) else h


def short_fw(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    if "/" in s:
        s = s.split("/", 1)[1]
    for sep in ("-g", "@"):
        if sep in s:
            s = s.split(sep, 1)[0]
    return s


def rpc(
    host: str,
    method: str,
    params: dict[str, Any] | None = None,
    timeout: int = HTTP_TIMEOUT,
    user: str = "admin",
    password: str = "",
) -> Any:
    """Gen2+ JSON-RPC over HTTP POST /rpc."""
    body: dict[str, Any] = {"id": 1, "method": method}
    if params is not None:
        body["params"] = params
    auth = requests.auth.HTTPDigestAuth(user, password) if password else None
    r = requests.post(f"http://{host}/rpc", json=body, timeout=timeout, auth=auth)
    r.raise_for_status()
    data = r.json()
    if "error" in data:
        raise RuntimeError(f"{method}: {data['error']}")
    return data.get("result")


def gen1_get(
    host: str,
    path: str,
    params: dict[str, Any] | None = None,
    timeout: int = HTTP_TIMEOUT,
    user: str = "admin",
    password: str = "",
) -> Any:
    auth = (user, password) if password else None
    r = requests.get(f"http://{host}{path}", params=params, timeout=timeout, auth=auth)
    r.raise_for_status()
    try:
        return r.json()
    except Exception:
        return r.text


def wifi_scan(
    host: str,
    user: str = "admin",
    password: str = "",
    hard_timeout: int = 30,
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """WiFi.Scan with a hard wall-clock limit."""
    box: dict[str, Any] = {}

    def worker() -> None:
        try:
            auth = requests.auth.HTTPDigestAuth(user, password) if password else None
            r = requests.post(
                f"http://{host}/rpc",
                json={"id": 1, "method": "WiFi.Scan"},
                timeout=(4, 20),
                auth=auth,
            )
            box["res"] = (r.json().get("result") or {}).get("results", [])
        except Exception as e:
            box["err"] = f"{type(e).__name__}: {e}"

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    t.join(hard_timeout)
    if t.is_alive():
        return None, "hard timeout"
    return box.get("res"), box.get("err")


def config_digest(payload: dict[str, Any] | None) -> str:
    """Stable SHA-256 short digest computed solely from configurable fields (ignores volatile time/unixtime/fw)."""
    flat = flatten_configurable_fields(payload)
    body = json.dumps(flat, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(body.encode()).hexdigest()[:16]


def _snapshot_meta(path: str) -> tuple[str, str, str, str]:
    """Read (short_fw, trigger, config_digest, saved_at) from an existing snapshot file."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        fname = os.path.basename(path)
        trig = str(data.get("trigger") or ("manual" if "_manual." in fname else "auto"))
        return (
            short_fw(data.get("fw")),
            trig,
            config_digest(data),
            str(data.get("saved_at") or ""),
        )
    except Exception:
        return "", "auto", "", ""


def dedupe_auto_snapshots(backup_dir: str, mac: str) -> int:
    """Keep only the oldest automatic snapshot per (firmware_version, configurable-fields digest).
    Never deletes manual backups. Also aligns latest.json with the oldest matching snapshot
    so the UI reflects the true original timestamp of the current configuration.
    """
    d = os.path.join(backup_dir, mac)
    if not os.path.isdir(d):
        return 0
    try:
        snaps = sorted(x for x in os.listdir(d) if x[:2] == "20" and x.endswith(".json"))
    except Exception:
        return 0
    oldest_by_key: dict[tuple[str, str], str] = {}
    removed = 0
    for fn in snaps:
        full = os.path.join(d, fn)
        sfw, strig, sdig, _ts = _snapshot_meta(full)
        if strig == "manual":
            continue
        key = (sfw, sdig)
        if key in oldest_by_key:
            try:
                os.remove(full)
                removed += 1
            except OSError:
                pass
        else:
            oldest_by_key[key] = fn

    # Ensure latest.json reflects the oldest matching automatic snapshot timestamp if identical
    latest = os.path.join(d, "latest.json")
    if os.path.exists(latest):
        lfw, ltrig, ldig, lts = _snapshot_meta(latest)
        if ltrig != "manual" and (lfw, ldig) in oldest_by_key:
            oldest_fn = oldest_by_key[(lfw, ldig)]
            try:
                with open(os.path.join(d, oldest_fn), encoding="utf-8") as f:
                    oldest_data = json.load(f)
                oldest_data["digest"] = ldig
                if oldest_data.get("saved_at") != lts or oldest_data.get("digest") != ldig:
                    tmp = f"{latest}.{os.getpid()}.{time.time_ns()}.tmp"
                    with open(tmp, "w", encoding="utf-8") as f:
                        json.dump(oldest_data, f, indent=1, sort_keys=True)
                    os.replace(tmp, latest)
            except Exception:
                pass
    return removed


def write_backup(
    backup_dir: str,
    mac: str,
    payload: dict[str, Any],
    keep: int,
    manual: bool = False,
) -> bool:
    """Write latest.json and manage snapshots:
    - Automatic backups keep only the oldest snapshot when (firmware_version, configurable-fields) is unchanged,
      and at most 1 automatic snapshot per firmware version (preserving previous firmware versions
      and all manual snapshots).
    - Manual backups always create a dedicated dated snapshot.
    """
    d = os.path.join(backup_dir, mac)
    os.makedirs(d, exist_ok=True)
    digest = config_digest(payload)
    fw_ver = short_fw(payload.get("fw"))
    trigger = "manual" if manual else "auto"

    latest = os.path.join(d, "latest.json")
    old_digest = None
    old_fw = ""
    if os.path.exists(latest):
        try:
            with open(latest, encoding="utf-8") as f:
                old_data = json.load(f)
                old_digest = config_digest(old_data)
                old_fw = short_fw(old_data.get("fw"))
        except Exception:
            pass

    existing_snaps = sorted(x for x in os.listdir(d) if x[:2] == "20" and x.endswith(".json"))
    fw_slug = _re.sub(r"[^A-Za-z0-9._-]+", "", fw_ver)[:24] if fw_ver else "unknown"

    if not manual:
        # Check existing automatic snapshots for this firmware version (oldest first)
        same_fw_auto: list[tuple[str, str]] = []
        for fn in existing_snaps:
            sfw, strig, sdig, _ts = _snapshot_meta(os.path.join(d, fn))
            if strig != "manual" and sfw == fw_ver:
                same_fw_auto.append((fn, sdig))

        # If an automatic snapshot for this firmware version ALREADY has the exact same config digest,
        # keep the oldest matching file, remove any newer duplicates, and avoid rewriting latest.json.
        matching = [fn for fn, sdig in same_fw_auto if sdig == digest]
        if matching:
            oldest_keep = matching[0]
            for fn, _sdig in same_fw_auto:
                if fn != oldest_keep:
                    try:
                        os.remove(os.path.join(d, fn))
                    except OSError:
                        pass
            if not os.path.exists(latest) or old_digest != digest or old_fw != fw_ver:
                # Point latest.json to the oldest matching snapshot contents
                try:
                    with open(os.path.join(d, oldest_keep), encoding="utf-8") as f:
                        oldest_data = json.load(f)
                    tmp = f"{latest}.{os.getpid()}.{time.time_ns()}.tmp"
                    with open(tmp, "w", encoding="utf-8") as f:
                        json.dump(oldest_data, f, indent=1, sort_keys=True)
                    os.replace(tmp, latest)
                except Exception:
                    pass
            return False

        # Config changed on this FW version (or new FW version): replace older auto snapshots of same FW
        payload["digest"] = digest
        payload["trigger"] = trigger
        tmp = f"{latest}.{os.getpid()}.{time.time_ns()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=1, sort_keys=True)
        os.replace(tmp, latest)

        for fn, _sdig in same_fw_auto:
            try:
                os.remove(os.path.join(d, fn))
            except OSError:
                pass
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        snap_name = f"{stamp}_{digest}_fw{fw_slug}.json"
        with open(os.path.join(d, snap_name), "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=1, sort_keys=True)
        changed = True
    else:
        payload["digest"] = digest
        payload["trigger"] = trigger
        tmp = f"{latest}.{os.getpid()}.{time.time_ns()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=1, sort_keys=True)
        os.replace(tmp, latest)

        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        snap_name = f"{stamp}_{digest}_fw{fw_slug}_manual.json"
        with open(os.path.join(d, snap_name), "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=1, sort_keys=True)
        changed = True

    versions = sorted(x for x in os.listdir(d) if x[:2] == "20" and x.endswith(".json"))
    if len(versions) > keep:
        for old in versions[:-keep]:
            try:
                os.remove(os.path.join(d, old))
            except OSError:
                pass
    return changed


def read_backup(backup_dir: str, mac: str, version: str | None = None) -> dict[str, Any] | None:
    fname = "latest.json"
    if version and str(version).strip() not in ("", "latest", "latest.json"):
        cand = os.path.basename(str(version).strip())
        if not cand.endswith(".json"):
            return None
        fname = cand
    p = os.path.join(backup_dir, mac, fname)
    if not os.path.exists(p):
        return None
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def count_backups(backup_dir: str, mac: str) -> int:
    d = os.path.join(backup_dir, mac)
    if not os.path.isdir(d):
        return 0
    try:
        files = os.listdir(d)
    except Exception:
        return 0
    snaps = sum(1 for x in files if x[:2] == "20" and x.endswith(".json"))
    if snaps > 0:
        return snaps
    return 1 if "latest.json" in files else 0


def list_backups(backup_dir: str, mac: str) -> list[dict[str, Any]]:
    d = os.path.join(backup_dir, mac)
    if not os.path.isdir(d):
        return []
    try:
        files = os.listdir(d)
    except Exception:
        return []
    ordered: list[str] = []
    if "latest.json" in files:
        ordered.append("latest.json")
    ordered.extend(sorted((x for x in files if x[:2] == "20" and x.endswith(".json")), reverse=True))
    out: list[dict[str, Any]] = []
    for fname in ordered:
        p = os.path.join(d, fname)
        try:
            with open(p, encoding="utf-8") as f:
                data = json.load(f)
            out.append(
                {
                    "file": fname,
                    "is_latest": fname == "latest.json",
                    "saved_at": data.get("saved_at") or "",
                    "digest": data.get("digest") or "",
                    "fw": short_fw(data.get("fw")),
                    "gen": int(data.get("gen") or 1),
                    "name": data.get("name") or "",
                    "trigger": str(data.get("trigger") or ("manual" if "_manual." in fname else "auto")),
                }
            )
        except Exception:
            continue
    return out


def write_index(backup_dir: str, index: dict[str, Any]) -> None:
    os.makedirs(backup_dir, exist_ok=True)
    p = os.path.join(backup_dir, "index.json")
    tmp = f"{p}.{os.getpid()}.{time.time_ns()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(index, f, indent=1, sort_keys=True)
    os.replace(tmp, p)


def update_index_entry(backup_dir: str, mac: str, entry_data: dict[str, Any]) -> None:
    os.makedirs(backup_dir, exist_ok=True)
    p = os.path.join(backup_dir, "index.json")
    idx: dict[str, Any] = {}
    if os.path.exists(p):
        try:
            with open(p, encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                idx = loaded
        except Exception:
            idx = {}
    idx[mac] = entry_data
    write_index(backup_dir, idx)


def read_metadata(backup_dir: str) -> dict[str, dict[str, Any]]:
    p = os.path.join(backup_dir, "metadata.json")
    if not os.path.exists(p):
        return {}
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def write_metadata(backup_dir: str, metadata: dict[str, dict[str, Any]]) -> None:
    os.makedirs(backup_dir, exist_ok=True)
    p = os.path.join(backup_dir, "metadata.json")
    tmp = f"{p}.{os.getpid()}.{time.time_ns()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(metadata, f, indent=2, sort_keys=True, ensure_ascii=False)
    os.replace(tmp, p)


def _add_months(d: datetime.date, months: int) -> datetime.date:
    y = d.year + (d.month - 1 + months) // 12
    m = (d.month - 1 + months) % 12 + 1
    # clamp day to end of month
    next_m = datetime.date(y + (m // 12), (m % 12) + 1, 1)
    max_day = (next_m - datetime.timedelta(days=1)).day
    return datetime.date(y, m, min(d.day, max_day))


def compute_warranty(meta: dict[str, Any] | None) -> dict[str, Any]:
    """Return warranty_until (YYYY-MM-DD), days_left, and status (valid|expiring|expired|unknown)."""
    m = meta or {}
    pdate_str = str(m.get("purchase_date") or "").strip()
    months = m.get("warranty_months")
    try:
        months_int = int(months) if months not in (None, "") else DEFAULT_WARRANTY_MONTHS
    except Exception:
        months_int = DEFAULT_WARRANTY_MONTHS
    if not pdate_str:
        return {
            "purchase_date": "",
            "warranty_months": months_int,
            "warranty_until": "",
            "warranty_days_left": None,
            "warranty_status": "unknown",
        }
    try:
        pdate = datetime.date.fromisoformat(pdate_str[:10])
    except Exception:
        return {
            "purchase_date": pdate_str,
            "warranty_months": months_int,
            "warranty_until": "",
            "warranty_days_left": None,
            "warranty_status": "unknown",
        }
    until = _add_months(pdate, max(0, months_int))
    days_left = (until - datetime.date.today()).days
    if days_left < 0:
        status = "expired"
    elif days_left <= 90:
        status = "expiring"
    else:
        status = "valid"
    return {
        "purchase_date": pdate.isoformat(),
        "warranty_months": months_int,
        "warranty_until": until.isoformat(),
        "warranty_days_left": days_left,
        "warranty_status": status,
    }


def nax_update(url: str, token: str, mac: str, column: str, value: str) -> tuple[int, str]:
    r = requests.post(
        f"{url.rstrip('/')}/device/{mac}/update-column",
        headers={"Authorization": f"Bearer {token}"},
        json={"columnName": column, "columnValue": value},
        timeout=HTTP_TIMEOUT,
    )
    return r.status_code, r.text[:200]


def asus_dhcp(
    base: str,
    user: str,
    password: str,
    new_list: str | None = None,
    clients: bool = False,
) -> dict[str, Any]:
    """Read (and optionally write) the ASUS DHCP static list through the router's web API."""
    urllib3.disable_warnings()
    ua = {"User-Agent": "asusrouter--DUTUtil-", "Referer": base + "/"}
    s = requests.Session()
    r = s.post(
        base + "/login.cgi",
        headers=ua,
        verify=False,
        timeout=10,
        data={"login_authorization": base64.b64encode(f"{user}:{password}".encode()).decode()},
    )
    tok = (
        r.json()
        if r.headers.get("content-type", "").startswith("application/json") or r.text.startswith("{")
        else {}
    ).get("asus_token")
    if not tok:
        return {"error": f"login failed ({r.status_code})"}
    s.cookies.set("asus_token", tok)
    out: dict[str, Any] = {}
    try:
        q = (
            "nvram_get(dhcp_staticlist);nvram_get(dhcp_start);nvram_get(dhcp_end);"
            "nvram_get(dhcp_static_x);nvram_get(dhcp_hostnames);nvram_get(productid);"
            "nvram_get(firmver);nvram_get(buildno)"
        )
        g = s.get(base + "/appGet.cgi", params={"hook": q}, headers=ua, verify=False, timeout=10)

        def _dec(v: str) -> str:
            v = _re.sub(r"&#(60|62);?", lambda m: "<" if m.group(1) == "60" else ">", v)
            return _html.unescape(v)

        out = {k: (_dec(v) if isinstance(v, str) else v) for k, v in json.loads(g.text).items()}
        if clients:
            c = s.get(base + "/appGet.cgi", params={"hook": "get_clientlist()"}, headers=ua, verify=False, timeout=15)
            cl = (json.loads(c.text) or {}).get("get_clientlist", {})
            out["clients"] = {
                k.upper(): {
                    "ip": v.get("ip"),
                    "name": v.get("nickName") or v.get("name"),
                    "online": v.get("isOnline"),
                    "wl": v.get("isWL"),
                }
                for k, v in cl.items()
                if isinstance(v, dict) and ":" in k
            }
        if new_list is not None:
            a = s.post(
                base + "/applyapp.cgi",
                headers=ua,
                verify=False,
                timeout=15,
                data={
                    "action_mode": "apply",
                    "rc_service": "restart_dnsmasq",
                    "dhcp_static_x": "1",
                    "dhcp_staticlist": new_list,
                },
            )
            out["apply_status"] = a.status_code
            out["apply_reply"] = a.text[:200]
            g2 = s.get(
                base + "/appGet.cgi",
                params={"hook": "nvram_get(dhcp_staticlist)"},
                headers=ua,
                verify=False,
                timeout=10,
            )
            out["after"] = _dec(json.loads(g2.text).get("dhcp_staticlist") or "")
    finally:
        try:
            s.get(base + "/Logout.asp", headers=ua, verify=False, timeout=5)
        except Exception:
            pass
    return out


def parse_staticlist(raw: str | None) -> list[dict[str, Any]]:
    items = []
    for chunk in (raw or "").split("<"):
        if not chunk:
            continue
        f = chunk.split(">")
        items.append({"mac": f[0].upper(), "ip": f[1] if len(f) > 1 else "", "rest": f[2:]})
    return items


def build_staticlist(items: list[dict[str, Any]]) -> str:
    return "".join("<" + ">".join([i["mac"], i["ip"]] + list(i["rest"])) for i in items)


def plan_reservations(
    existing: list[dict[str, Any]],
    wanted: dict[str, tuple[str, str]],
    template_rest: list[str],
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    def ipn(ip: str) -> int:
        try:
            a = [int(x) for x in ip.split(".")]
            return a[0] << 24 | a[1] << 16 | a[2] << 8 | a[3]
        except Exception:
            return 0

    by_mac = {e["mac"]: e for e in existing}
    by_ip = {e["ip"]: e for e in existing}
    to_add, conflicts, already = [], [], []
    for mac, (ip, name) in sorted(wanted.items(), key=lambda kv: ipn(kv[1][0])):
        if mac in by_mac:
            if by_mac[mac]["ip"] == ip:
                already.append(name)
            else:
                conflicts.append(f"{name} {mac}: router reserves {by_mac[mac]['ip']}, device uses {ip}")
            continue
        if ip in by_ip:
            conflicts.append(f"{name} {mac}: {ip} already reserved for {by_ip[ip]['mac']}")
            continue
        rest = [x if x != "__NAME__" else name.replace(" ", "_")[:32] for x in template_rest]
        to_add.append({"mac": mac, "ip": ip, "rest": rest, "name": name})
    return to_add, conflicts, already


# ---------------------------------------------------------------------------
# Gen1 / Gen2+ Restore, Hardening & Classification
# ---------------------------------------------------------------------------

GEN1_ROOT_KEYS = [
    "name", "discoverable", "led_status_disable", "led_power_disable",
    "sntp_server", "tzautodetect", "timezone", "lat", "lng",
    "max_power", "eco_mode_enabled", "longpush_time", "multipush_time",
    "coiot_enable", "coiot_update_period", "coiot_peer",
    "mqtt_enable", "mqtt_server", "mqtt_user", "mqtt_id", "mqtt_clean_session",
    "mqtt_retain", "mqtt_qos", "mqtt_keep_alive", "mqtt_update_period",
    "mqtt_reconnect_timeout_max", "mqtt_reconnect_timeout_min",
    "cloud_enabled", "wifirecovery_reboot_enabled", "allow_cross_modes",
    "transition", "night_mode_enabled", "allow_cross_origin",
    "longpush_duration_ms", "multipush_time_between_pushes_ms", "favorites_enabled", "dcpower",
]

GEN1_SECTION_KEYS = {
    "relays": ("/settings/relay/{i}", [
        "name", "appliance_type", "default_state", "btn_type", "btn_reverse",
        "btn1_type", "btn1_reverse", "btn2_type", "btn2_reverse", "swap_inputs",
        "auto_on", "auto_off", "max_power", "schedule", "schedule_rules",
    ]),
    "rollers": ("/settings/roller/{i}", [
        "maxtime", "maxtime_open", "maxtime_close", "default_state", "swap",
        "swap_inputs", "input_mode", "button_type", "btn_reverse",
        "safety_switch", "safety_mode", "safety_action", "safety_allowed_on_trigger",
        "off_power", "obstacle_mode", "obstacle_action", "obstacle_power",
        "obstacle_delay", "favorites_enabled", "ends_delay", "schedule", "schedule_rules",
    ]),
    "lights": ("/settings/light/{i}", [
        "name", "default_state", "auto_on", "auto_off", "btn_type", "btn_reverse",
        "schedule", "schedule_rules", "transition",
    ]),
    "emeters": ("/settings/emeter/{i}", ["name", "appliance_type", "ctraf_type", "max_power", "range_extender"]),
    "inputs": ("/settings/input/{i}", ["name", "btn_type", "btn_reverse"]),
}

GEN2_NS = {
    "sys": "Sys", "switch": "Switch", "input": "Input", "cover": "Cover", "light": "Light",
    "rgb": "RGB", "rgbw": "RGBW", "cct": "CCT", "em": "EM", "em1": "EM1", "emdata": "EMData",
    "em1data": "EM1Data", "pm1": "PM1", "temperature": "Temperature", "humidity": "Humidity",
    "voltmeter": "Voltmeter", "cloud": "Cloud", "mqtt": "MQTT", "ble": "BLE", "ws": "WS",
    "ui": "UI", "plugs_ui": "PLUGS_UI", "knx": "KNX", "illuminance": "Illuminance",
    "devicepower": "DevicePower", "smoke": "Smoke", "modbus": "Modbus", "pro_output_add_on": None,
}

GEN2_SKIP = {
    "wifi", "eth", "matter", "zigbee", "bthome", "bthomedevice", "bthomesensor",
    "bthomecontrol", "blugw", "script", "schedule", "webhook", "kvs", "service",
    "ht_ui", "wd", "sensoraddon",
}

VIRTUAL_TYPES = {"boolean", "number", "text", "enum", "button", "group", "object"}

SYS_ALLOWED = {
    "device": ["name", "eco_mode", "discoverable"],
    "location": ["tz", "lat", "lon"],
    "sntp": ["server"],
    "rpc_udp": ["dst_addr", "listen_port"],
    "debug": [],
}


def _gen1_val(v: Any) -> Any:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, list):
        return ",".join(str(x) for x in v)
    return v


def gen1_restore_plan(settings: dict[str, Any], actions: dict[str, Any] | None = None) -> list[tuple[str, dict[str, Any]]]:
    plan: list[tuple[str, dict[str, Any]]] = []
    if settings.get("mode"):
        plan.append(("/settings", {"mode": settings["mode"]}))
    root: dict[str, Any] = {}
    for k in GEN1_ROOT_KEYS:
        v = settings.get(k)
        if v is not None:
            root[k] = _gen1_val(v)
    mq = settings.get("mqtt") or {}
    for src, dst in [
        ("enable", "mqtt_enable"), ("server", "mqtt_server"), ("user", "mqtt_user"),
        ("id", "mqtt_id"), ("clean_session", "mqtt_clean_session"),
        ("retain", "mqtt_retain"), ("max_qos", "mqtt_max_qos"),
        ("keep_alive", "mqtt_keep_alive"), ("update_period", "mqtt_update_period"),
        ("reconnect_timeout_max", "mqtt_reconnect_timeout_max"),
        ("reconnect_timeout_min", "mqtt_reconnect_timeout_min"),
    ]:
        if mq.get(src) is not None:
            root[dst] = _gen1_val(mq[src])
    co = settings.get("coiot") or {}
    if co.get("enabled") is not None:
        root["coiot_enable"] = _gen1_val(co["enabled"])
    if co.get("update_period") is not None:
        root["coiot_update_period"] = co["update_period"]
    if co.get("peer"):
        root["coiot_peer"] = co["peer"]
    sn = settings.get("sntp") or {}
    if sn.get("server"):
        root["sntp_server"] = sn["server"]
    cloud = settings.get("cloud") or {}
    if cloud.get("enabled") is not None:
        root["cloud_enabled"] = _gen1_val(cloud["enabled"])
    root["factory_reset_from_switch"] = "false"
    if "pon_wifi_reset" in settings:
        root["pon_wifi_reset"] = "false"
    plan.append(("/settings", root))

    for section, (path, keys) in GEN1_SECTION_KEYS.items():
        for i, item in enumerate(settings.get(section) or []):
            params = {k: _gen1_val(item[k]) for k in keys if k in item and item[k] is not None}
            if params:
                plan.append((path.format(i=i), params))

    for name, entries in ((actions or {}).get("actions") or {}).items():
        for e in entries:
            p: dict[str, Any] = {
                "index": e.get("index", 0),
                "name": name,
                "enabled": _gen1_val(bool(e.get("enabled"))),
            }
            urls = e.get("urls") or []
            if urls and isinstance(urls[0], dict):
                urls = [u.get("url") for u in urls if u.get("url")]
            p["urls[]"] = urls
            if urls or e.get("enabled"):
                plan.append(("/settings/actions", p))
    return plan


def gen2_restore_plan(backup: dict[str, Any]) -> list[tuple[str, Any]]:
    cfg = backup.get("config") or {}
    head: list[tuple[str, Any]] = []
    prof = backup.get("profile")
    if prof:
        head.append(("Shelly.SetProfile", {"name": prof}))

    sysc = cfg.get("sys") or {}
    sys_new: dict[str, Any] = {}
    for sect, keys in SYS_ALLOWED.items():
        src = sysc.get(sect) or {}
        part = {k: src[k] for k in keys if k in src}
        if part:
            sys_new[sect] = part
    if sys_new:
        head.append(("Sys.SetConfig", {"config": sys_new}))

    virtuals: list[tuple[str, Any]] = []
    comps: list[tuple[str, Any]] = []
    for key, comp in sorted(cfg.items()):
        prefix, _, idx = key.partition(":")
        if prefix == "sys" or prefix in GEN2_SKIP or not isinstance(comp, dict):
            continue
        c = dict(comp)
        c.pop("id", None)
        if prefix == "input":
            c["factory_reset"] = False
        if prefix in VIRTUAL_TYPES and idx.isdigit() and int(idx) >= 200:
            virtuals.append(("Virtual.Add", {"type": prefix, "id": int(idx), "config": c}))
            continue
        if prefix == "mqtt":
            c.pop("pass", None)
        ns = GEN2_NS.get(prefix, prefix.capitalize())
        if ns is None:
            continue
        params: dict[str, Any] = {"config": c}
        if idx.isdigit():
            params["id"] = int(idx)
        comps.append((f"{ns}.SetConfig", params))
    plan = head + virtuals + comps

    for s in backup.get("scripts") or []:
        if str(s.get("name", "")).startswith("aioshelly"):
            continue
        plan.append(("__script__", s))
    sched = backup.get("schedules") or []
    if sched:
        plan.append(("Schedule.DeleteAll", {}))
        for j in sched:
            j = dict(j)
            j.pop("id", None)
            plan.append(("Schedule.Create", j))
    for h in backup.get("webhooks") or []:
        if str(h.get("name", "")).startswith("ha_"):
            continue
        h = dict(h)
        h.pop("id", None)
        plan.append(("Webhook.Create", h))
    for k, v in (backup.get("kvs") or {}).items():
        if k == MARKER_KEY:
            continue
        plan.append(("KVS.Set", {"key": k, "value": v.get("value") if isinstance(v, dict) else v}))
    return plan


def match_reset_aps(
    offline: dict[str, dict[str, Any]],
    scans: dict[str, list[dict[str, Any]]],
) -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    for mac in offline:
        tail6, full = mac[-6:].upper(), mac.upper()
        for scanner, results in scans.items():
            for r in results or []:
                ssid = str(r.get("ssid") or "")
                up = ssid.upper()
                if not up.startswith("SHELLY") or not (up.endswith(full) or up.endswith(tail6)):
                    continue
                rssi = r.get("rssi", -999)
                if mac not in found or rssi > found[mac]["rssi"]:
                    found[mac] = {"ssid": ssid, "near": scanner, "rssi": rssi}
    return found


def reset_by_input_enabled(payload: dict[str, Any]) -> bool:
    c = payload["config"]
    if payload["gen"] == 1:
        st = c.get("settings") or {}
        return bool(st.get("factory_reset_from_switch") or st.get("pon_wifi_reset"))
    return any(
        k.startswith("input:") and isinstance(v, dict) and v.get("factory_reset")
        for k, v in (c.get("config") or {}).items()
    )


def _is_factory_default_name(name: Any, mac: Any = None) -> bool:
    """Return True if device name is empty or matches Shelly's standard factory-reset pattern (shelly*-<MAC>)."""
    s = str(name or "").strip()
    if not s:
        return True
    m = norm_mac(mac) if mac else None
    if m:
        up = s.upper()
        if up.startswith("SHELLY") and (up.endswith(m[-6:]) or up.endswith(m)):
            return True
    return False


def gen1_looks_factory(
    settings: dict[str, Any],
    backup_settings: dict[str, Any] | None,
    mac: Any = None,
) -> bool:
    if not backup_settings:
        return False
    had_name = backup_settings.get("name")
    now_name = settings.get("name")
    if not had_name or _is_factory_default_name(had_name, mac):
        return False
    return _is_factory_default_name(now_name, mac)


def gen2_looks_factory(
    cur_wrap: dict[str, Any],
    backup_wrap: dict[str, Any] | None,
    mac: Any = None,
) -> bool:
    """Return True only when both device name reverted to empty/factory-default and shelly_guard KVS marker was lost."""
    if not backup_wrap:
        return False
    had_name = ((backup_wrap.get("config") or {}).get("sys") or {}).get("device", {}).get("name")
    now_name = ((cur_wrap.get("config") or {}).get("sys") or {}).get("device", {}).get("name")
    if not had_name or _is_factory_default_name(had_name, mac):
        return False
    if not _is_factory_default_name(now_name, mac):
        return False
    backup_kvs = backup_wrap.get("kvs")
    cur_kvs = cur_wrap.get("kvs")
    if not isinstance(backup_kvs, dict) or MARKER_KEY not in backup_kvs:
        return False
    if cur_wrap.get("kvs_ok") is False or not isinstance(cur_kvs, dict):
        return False
    return MARKER_KEY not in cur_kvs


def payload_looks_factory(payload: dict[str, Any] | None, backup: dict[str, Any] | None) -> bool:
    if not payload or not backup:
        return False
    gen = int(payload.get("gen") or 1)
    mac = payload.get("mac") or backup.get("mac")
    if gen == 1:
        return gen1_looks_factory(
            (payload.get("config") or {}).get("settings") or {},
            (backup.get("config") or {}).get("settings"),
            mac=mac,
        )
    return gen2_looks_factory(
        payload.get("config") or {},
        backup.get("config"),
        mac=mac,
    )


def payload_can_auto_restore(payload: dict[str, Any] | None, backup: dict[str, Any] | None) -> bool:
    """Auto-restore is only allowed when strong multi-signal evidence is present (Gen2+ name + KVS marker lost)."""
    if not payload or not backup:
        return False
    if int(payload.get("gen") or 1) == 1:
        return False
    return payload_looks_factory(payload, backup)


def classify_config(
    dev: dict[str, Any],
    cur: dict[str, Any] | None = None,
    backup: dict[str, Any] | None = None,
) -> str:
    src = cur or backup
    gen = dev.get("gen") or (src and src.get("gen")) or 1
    port = int(dev.get("port") or 80)
    parts = [f"Gen{gen}"]
    if port != 80:
        parts.append("Range Extender")
    elif src:
        if gen == 1:
            parts.append("Wi-Fi")
        else:
            c = (src.get("config") or {}).get("config") or {}
            eth = c.get("eth") or {}
            re_on = (((c.get("wifi") or {}).get("ap") or {}).get("range_extender") or {}).get("enable")
            parts.append("Ethernet" if eth.get("enable") else "Wi-Fi")
            if re_on:
                parts.append("RE Host")
    if src:
        if gen == 1:
            st = (src.get("config") or {}).get("settings") or {}
            m = (st.get("wifi_sta") or {}).get("ipv4_method")
            if m:
                parts.append("Static" if m == "static" else "DHCP")
        else:
            c = (src.get("config") or {}).get("config") or {}
            eth = c.get("eth") or {}
            sta = (c.get("wifi") or {}).get("sta") or {}
            m = eth.get("ipv4mode") if eth.get("enable") else sta.get("ipv4mode")
            if m:
                parts.append("Static" if m == "static" else "DHCP")
    return " · ".join(parts)


def extract_fw(
    dev: dict[str, Any],
    cur: dict[str, Any] | None = None,
    backup: dict[str, Any] | None = None,
) -> str:
    src = cur or backup
    if src:
        if src.get("fw"):
            return short_fw(src["fw"])
        if src.get("gen") == 1:
            st = (src.get("config") or {}).get("settings") or {}
            if st.get("fw"):
                return short_fw(st["fw"])
    return short_fw(dev.get("sw_version"))


def _fmt_cfg_val(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, str):
        return v
    try:
        return json.dumps(v, sort_keys=True, ensure_ascii=False)
    except Exception:
        return str(v)


_SECRET_FIELD_NAMES = {"pass", "password", "key", "token", "ha1", "secret", "auth_pass"}
_VOLATILE_GEN2_FIELDS = {"id", "version", "fw_id", "mac", "uptime"}


def _flatten_dict(obj: Any, prefix: str, out: dict[str, str]) -> None:
    if isinstance(obj, dict):
        for k in sorted(obj.keys()):
            kl = str(k).lower()
            if kl in _SECRET_FIELD_NAMES:
                continue
            v = obj[k]
            path = f"{prefix}.{k}" if prefix else str(k)
            if isinstance(v, dict):
                _flatten_dict(v, path, out)
            elif isinstance(v, list):
                if all(not isinstance(x, (dict, list)) for x in v):
                    out[path] = ", ".join(_fmt_cfg_val(x) for x in v)
                else:
                    for idx, item in enumerate(v):
                        _flatten_dict(item, f"{path}[{idx}]", out)
            else:
                out[path] = _fmt_cfg_val(v)
    elif prefix:
        out[prefix] = _fmt_cfg_val(obj)


def flatten_configurable_fields(payload: dict[str, Any] | None) -> dict[str, str]:
    """Extract configurable fields from a device/backup payload into a flat comparable dict.
    Excludes volatile metadata (fw, saved_at, digest, shelly_guard KVS marker) and secrets.
    """
    if not payload or not isinstance(payload, dict):
        return {}
    gen = int(payload.get("gen") or 1)
    cfg_wrap = payload.get("config") or {}
    out: dict[str, str] = {}

    if gen == 1:
        st = cfg_wrap.get("settings") or {}
        if st.get("mode") is not None:
            out["device.mode"] = _fmt_cfg_val(st.get("mode"))
        for k in GEN1_ROOT_KEYS:
            if k in st and st[k] is not None:
                out[f"settings.{k}"] = _fmt_cfg_val(st[k])
        for k in ("factory_reset_from_switch", "pon_wifi_reset"):
            if k in st and st[k] is not None:
                out[f"settings.{k}"] = _fmt_cfg_val(st[k])
        for sect in ("mqtt", "coiot", "sntp", "cloud"):
            if isinstance(st.get(sect), dict):
                _flatten_dict(st[sect], sect, out)
        sta = st.get("wifi_sta") or {}
        if isinstance(sta, dict):
            for k in ("enabled", "ssid", "ipv4_method", "ip", "mask", "gw", "dns"):
                if k in sta and sta[k] is not None:
                    out[f"wifi_sta.{k}"] = _fmt_cfg_val(sta[k])
        login = st.get("login") or {}
        if isinstance(login, dict):
            for k in ("enabled", "username"):
                if k in login and login[k] is not None:
                    out[f"login.{k}"] = _fmt_cfg_val(login[k])
        for section, (_path, keys) in GEN1_SECTION_KEYS.items():
            for i, item in enumerate(st.get(section) or []):
                if not isinstance(item, dict):
                    continue
                for k in keys:
                    if k in item and item[k] is not None:
                        out[f"{section}[{i}].{k}"] = _fmt_cfg_val(item[k])
        actions = (cfg_wrap.get("actions") or {}).get("actions") or {}
        for aname in sorted(actions.keys()):
            for e in actions.get(aname) or []:
                idx = e.get("index", 0)
                urls = e.get("urls") or []
                if urls and isinstance(urls[0], dict):
                    urls = [u.get("url") for u in urls if u.get("url")]
                if e.get("enabled") or urls:
                    out[f"actions.{aname}[{idx}].enabled"] = _fmt_cfg_val(bool(e.get("enabled")))
                    out[f"actions.{aname}[{idx}].urls"] = ", ".join(str(u) for u in urls)
        return out

    # Gen2+
    if cfg_wrap.get("profile"):
        out["device.profile"] = _fmt_cfg_val(cfg_wrap.get("profile"))
    conf = cfg_wrap.get("config") or {}
    for comp_key in sorted(conf.keys()):
        comp = conf[comp_key]
        if not isinstance(comp, dict):
            continue
        cleaned = {k: v for k, v in comp.items() if str(k).lower() not in _VOLATILE_GEN2_FIELDS}
        _flatten_dict(cleaned, comp_key, out)
    for sc in sorted(cfg_wrap.get("scripts") or [], key=lambda x: str(x.get("name") or "")):
        sname = str(sc.get("name") or "")
        if not sname or sname.startswith("aioshelly"):
            continue
        code = str(sc.get("code") or "")
        code_hash = hashlib.sha256(code.encode()).hexdigest()[:10] if code else "empty"
        out[f"script.{sname}.enable"] = _fmt_cfg_val(bool(sc.get("enable")))
        out[f"script.{sname}.code"] = f"{len(code)} bytes (#{code_hash})"
    for idx, job in enumerate(cfg_wrap.get("schedules") or []):
        if isinstance(job, dict):
            j = {k: v for k, v in job.items() if k != "id"}
            out[f"schedule[{idx}]"] = _fmt_cfg_val(j)
    for h in sorted(
        cfg_wrap.get("webhooks") or [],
        key=lambda x: (str(x.get("name") or ""), str(x.get("event") or "")),
    ):
        hname = str(h.get("name") or "")
        if hname.startswith("ha_"):
            continue
        hc = {k: v for k, v in h.items() if k != "id"}
        out[f"webhook.{hname or h.get('event') or 'hook'}"] = _fmt_cfg_val(hc)
    kvs = cfg_wrap.get("kvs") or {}
    if isinstance(kvs, dict):
        for k in sorted(kvs.keys()):
            if k == MARKER_KEY:
                continue
            v = kvs[k]
            out[f"kvs.{k}"] = _fmt_cfg_val(v.get("value") if isinstance(v, dict) else v)
    return out


def diff_payloads(
    left: dict[str, Any] | None,
    right: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """Compare configurable fields of two payloads side by side."""
    lf = flatten_configurable_fields(left)
    rf = flatten_configurable_fields(right)
    rows: list[dict[str, Any]] = []
    for k in sorted(set(lf) | set(rf)):
        lv = lf.get(k, "")
        rv = rf.get(k, "")
        rows.append({"key": k, "left": lv, "right": rv, "changed": lv != rv})
    return rows


def config_has_changes(
    cur: dict[str, Any] | None,
    backup: dict[str, Any] | None,
) -> tuple[bool, list[dict[str, Any]]]:
    """Return (has_config_changes, changed_rows) ignoring firmware-only version changes."""
    if not cur or not backup:
        return False, []
    changed = [r for r in diff_payloads(backup, cur) if r["changed"]]
    return bool(changed), changed


def build_device_row(
    mac: str,
    dev: dict[str, Any],
    cur: dict[str, Any] | None = None,
    backup: dict[str, Any] | None = None,
    online: bool = True,
    reset: bool = False,
    err: str = "",
    meta: dict[str, Any] | None = None,
    backup_count: int | None = None,
    config_changed: bool = False,
    config_diff_count: int = 0,
    config_diff_preview: list[str] | None = None,
) -> dict[str, Any]:
    bk = backup or cur
    m = meta or {}
    w = compute_warranty(m)
    has_bk = bool(bk and bk.get("saved_at"))
    return {
        "mac": mac,
        "name": dev.get("name") or m.get("last_name") or mac,
        "area": dev.get("area") or m.get("last_area") or "",
        "host": dev.get("host") or m.get("last_host") or "",
        "port": int(dev.get("port") or m.get("last_port") or 80),
        "gen": int(dev.get("gen") or m.get("last_gen") or 1),
        "model": dev.get("model") or m.get("last_model") or "",
        "online": bool(online),
        "reset": bool(reset),
        "has_backup": has_bk,
        "backup_at": (bk or {}).get("saved_at") or "",
        "backup_digest": (bk or {}).get("digest") or "",
        "backup_count": int(backup_count) if backup_count is not None else (1 if has_bk else 0),
        "backup_enabled": bool(m.get("backup_enabled", True)),
        "auto_backup_on_change": bool(m.get("auto_backup_on_change", False)),
        "auto_restore_enabled": bool(m.get("auto_restore_enabled", False)),
        "config_changed": bool(config_changed),
        "config_diff_count": int(config_diff_count),
        "config_diff_preview": list(config_diff_preview or [])[:5],
        "config_type": classify_config(dev, cur, backup),
        "fw": extract_fw(dev, cur, backup),
        "update_entity": dev.get("update_entity") or "",
        "hardened": (not reset_by_input_enabled(cur)) if cur else None,
        "global_settings": extract_global_settings(cur or backup),
        "checked_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "error": str(err)[:120] if err else "",
        "lifecycle": m.get("lifecycle") or "active",
        "faulty_at": m.get("faulty_at") or "",
        "faulty_reason": m.get("faulty_reason") or "",
        "replaced_by": m.get("replaced_by") or "",
        "replaced_at": m.get("replaced_at") or "",
        "replaces": m.get("replaces") or "",
        "vendor": m.get("vendor") or "",
        "invoice_number": m.get("invoice_number") or "",
        "notes": m.get("notes") or "",
        "events": list(m.get("events") or [])[-30:],
        **w,
    }


def fetch_device(dev: dict[str, Any], default_user: str = "admin", default_pass: str = "") -> dict[str, Any]:
    host, gen = dev_addr(dev), int(dev["gen"])
    u = dev.get("user") or default_user
    p = dev.get("password") or default_pass
    if gen == 1:
        settings = gen1_get(host, "/settings", user=u, password=p)
        try:
            actions = gen1_get(host, "/settings/actions", user=u, password=p)
        except Exception:
            actions = None
        cfg: dict[str, Any] = {"settings": settings, "actions": actions}
        fw = settings.get("fw") or dev.get("sw_version")
    else:
        conf = rpc(host, "Shelly.GetConfig", user=u, password=p)
        info = rpc(host, "Shelly.GetDeviceInfo", user=u, password=p) or {}
        fw = info.get("ver") or info.get("fw_id") or dev.get("sw_version")
        scripts = []
        try:
            for s in (rpc(host, "Script.List", user=u, password=p) or {}).get("scripts", []):
                code, offset = "", 0
                while True:
                    r = rpc(
                        host,
                        "Script.GetCode",
                        {"id": s["id"], "offset": offset, "len": 2048},
                        user=u,
                        password=p,
                    )
                    chunk = r.get("data", "")
                    code += chunk
                    offset += len(chunk)
                    if not chunk or r.get("left", 0) == 0:
                        break
                s["code"] = code
                scripts.append(s)
        except Exception:
            pass
        schedules, webhooks, kvs = [], [], {}
        kvs_ok = False
        try:
            schedules = (rpc(host, "Schedule.List", user=u, password=p) or {}).get("jobs", [])
        except Exception:
            pass
        try:
            webhooks = (rpc(host, "Webhook.List", user=u, password=p) or {}).get("hooks", [])
        except Exception:
            pass
        try:
            raw_kvs = (rpc(host, "KVS.GetMany", {"match": "*"}, user=u, password=p) or {}).get("items", {})
            if isinstance(raw_kvs, list):
                kvs = {i["key"]: {"value": i.get("value")} for i in raw_kvs}
            else:
                kvs = raw_kvs
            kvs_ok = True
        except Exception:
            pass
        cfg = {
            "config": conf,
            "profile": info.get("profile"),
            "scripts": scripts,
            "schedules": schedules,
            "webhooks": webhooks,
            "kvs": kvs,
            "kvs_ok": kvs_ok,
        }
    return {
        "mac": dev["mac"],
        "gen": gen,
        "name": dev["name"],
        "area": dev.get("area"),
        "model": dev.get("model"),
        "host": dev["host"],
        "port": int(dev.get("port") or 80),
        "fw": fw,
        "saved_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "config": cfg,
    }


def harden_device(
    dev: dict[str, Any],
    current: dict[str, Any],
    default_user: str = "admin",
    default_pass: str = "",
) -> list[Any]:
    host, gen, changes = dev_addr(dev), int(dev["gen"]), []
    u = dev.get("user") or default_user
    p = dev.get("password") or default_pass
    if gen == 1:
        s = current["config"]["settings"]
        params: dict[str, Any] = {}
        if s.get("factory_reset_from_switch"):
            params["factory_reset_from_switch"] = "false"
        if s.get("pon_wifi_reset"):
            params["pon_wifi_reset"] = "false"
        if not s.get("name") and dev["name"]:
            params["name"] = dev["name"]
        if params:
            gen1_get(host, "/settings", params, user=u, password=p)
            changes.append(params)
    else:
        conf = current["config"]["config"]
        for key, comp in conf.items():
            if key.startswith("input:") and isinstance(comp, dict) and comp.get("factory_reset"):
                rpc(
                    host,
                    "Input.SetConfig",
                    {"id": int(key.split(":")[1]), "config": {"factory_reset": False}},
                    user=u,
                    password=p,
                )
                changes.append(f"{key}.factory_reset=false")
        if not ((conf.get("sys") or {}).get("device") or {}).get("name") and dev["name"]:
            rpc(host, "Sys.SetConfig", {"config": {"device": {"name": dev["name"]}}}, user=u, password=p)
            changes.append("name")
        if MARKER_KEY not in (current["config"].get("kvs") or {}):
            rpc(host, "KVS.Set", {"key": MARKER_KEY, "value": current["saved_at"]}, user=u, password=p)
            changes.append("marker")
    return changes


def _redact_secrets(text: str) -> str:
    """Mask password/key query parameters so credentials are never leaked in error messages."""
    s = _re.sub(r"(?i)(password|key|pass)=[^&\s'\"\\)]+", r"\1=***", str(text or ""))
    return s


def backup_static_ip(backup: dict[str, Any] | None) -> str | None:
    """Return the static IPv4 address configured in a backup, if any."""
    if not backup or not isinstance(backup, dict):
        return None
    gen = int(backup.get("gen") or 1)
    cfg_wrap = backup.get("config") or {}
    if gen == 1:
        sta = (cfg_wrap.get("settings") or {}).get("wifi_sta") or {}
        if sta.get("ipv4_method") == "static" and sta.get("ip"):
            return str(sta["ip"]).strip()
        return None
    conf = cfg_wrap.get("config") or {}
    eth = conf.get("eth") or {}
    if eth.get("enable") and eth.get("ipv4mode") == "static" and eth.get("ip"):
        return str(eth["ip"]).strip()
    sta2 = (conf.get("wifi") or {}).get("sta") or {}
    if sta2.get("ipv4mode") == "static" and sta2.get("ip"):
        return str(sta2["ip"]).strip()
    return None


def _arp_mac_for_ip(ip: str) -> str | None:
    """Read Linux /proc/net/arp to check if an IP has a live MAC entry."""
    try:
        with open("/proc/net/arp", encoding="utf-8") as f:
            lines = f.readlines()[1:]
        for line in lines:
            parts = line.split()
            if len(parts) >= 4 and parts[0] == ip:
                flags, hw_mac = parts[2], parts[3]
                if flags != "0x0" and hw_mac != "00:00:00:00:00:00":
                    return norm_mac(hw_mac)
    except Exception:
        pass
    return None


def check_ip_in_use(target_ip: str, exclude_mac: str | None = None) -> tuple[bool, str]:
    """Check whether target_ip is currently in use by another device on the local network."""
    try:
        ip = str(ipaddress.IPv4Address(str(target_ip).strip()))
    except Exception:
        return False, ""
    excl = norm_mac(exclude_mac) if exclude_mac else None

    # 1. Quick HTTP check on port 80 (/shelly identifies Shelly MACs directly)
    try:
        r = requests.get(f"http://{ip}/shelly", timeout=1.5)
        try:
            data = r.json()
        except Exception:
            data = None
        if isinstance(data, dict) and data.get("mac"):
            found_mac = norm_mac(data.get("mac"))
            if excl and found_mac == excl:
                return False, ""
            model = data.get("model") or data.get("type") or "Shelly"
            return True, f"{model} ({found_mac or data.get('mac')})"
        return True, f"HTTP service on {ip}:80 (status {r.status_code})"
    except requests.RequestException:
        pass

    # 2. Quick TCP probe on common local ports
    for port in (443, 22, 8080, 554, 445):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(0.5)
        try:
            if s.connect_ex((ip, port)) == 0:
                return True, f"active host listening on TCP/{port}"
        except Exception:
            pass
        finally:
            try:
                s.close()
            except Exception:
                pass

    # 3. Quick ICMP ping (populates ARP cache on Linux as well)
    ping_flag = "-t" if sys.platform == "darwin" else "-W"
    try:
        proc = subprocess.run(
            ["ping", "-c", "1", ping_flag, "1", ip],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2.5,
            check=False,
        )
        if proc.returncode == 0:
            arp_mac = _arp_mac_for_ip(ip)
            if excl and arp_mac == excl:
                return False, ""
            return True, f"host responding to ping" + (f" (MAC {arp_mac})" if arp_mac else "")
    except Exception:
        pass

    # 4. Fallback: live ARP table entry on Linux
    arp_mac = _arp_mac_for_ip(ip)
    if arp_mac:
        if excl and arp_mac == excl:
            return False, ""
        return True, f"ARP entry (MAC {arp_mac})"

    return False, ""


def restore_device(
    dev: dict[str, Any],
    backup: dict[str, Any],
    dry_run: bool = True,
    default_user: str = "admin",
    default_pass: str = "",
    wifi_password: str = "",
) -> tuple[list[str], list[str]]:
    host, gen = dev_addr(dev), int(backup["gen"])
    u = dev.get("user") or default_user
    p = dev.get("password") or default_pass
    done: list[str] = []
    failed: list[str] = []

    if not dry_run:
        try:
            if gen == 1:
                gen1_get(host, "/shelly", timeout=4, user=u, password=p)
            else:
                rpc(host, "Shelly.GetDeviceInfo", timeout=4, user=u, password=p)
        except Exception as e:
            failed.append(
                f"Target device {host} is unreachable ({_redact_secrets(str(e))}). "
                f"Verify its current IP before restoring."
            )
            return done, failed

    if gen == 1:
        plan = gen1_restore_plan(backup["config"]["settings"], backup["config"].get("actions"))
        for path, params in plan:
            if dry_run:
                done.append(f"GET {path} {params}")
                continue
            try:
                gen1_get(host, path, params, user=u, password=p)
                done.append(path)
                if "mode" in params and len(params) == 1:
                    time.sleep(3)
            except Exception as e:
                failed.append(f"{path}: {_redact_secrets(str(e))}")
        if not dry_run and p:
            try:
                gen1_get(host, "/settings/login", {"enabled": "true", "username": u, "password": p}, user=u, password=p)
                done.append("auth")
            except Exception as e:
                failed.append(f"auth: {_redact_secrets(str(e))}")
        sta = backup["config"]["settings"].get("wifi_sta") or {}
        if not dry_run and done:
            try:
                gen1_get(host, "/reboot", user=u, password=p)
                done.append("reboot")
                time.sleep(25)
            except Exception as e:
                failed.append(f"reboot: {_redact_secrets(str(e))}")
        if sta.get("ipv4_method") == "static" and sta.get("ip"):
            if not wifi_password:
                failed.append(f"static IP {sta['ip']} not set: no Wi-Fi password configured")
            elif not sta.get("ssid"):
                failed.append(f"static IP {sta['ip']} not set: backup has no Wi-Fi SSID")
            elif dry_run:
                done.append(f"GET /settings/sta static {sta['ip']}")
            else:
                try:
                    gen1_get(
                        host,
                        "/settings/sta",
                        {
                            "enabled": "true",
                            "ssid": sta["ssid"],
                            "key": wifi_password,
                            "ipv4_method": "static",
                            "ip": sta["ip"],
                            "netmask": sta.get("mask"),
                            "gateway": sta.get("gw"),
                            "dns": sta.get("dns"),
                        },
                        user=u,
                        password=p,
                    )
                    done.append(f"static IP {sta['ip']}")
                except Exception as e:
                    failed.append(f"static IP: {_redact_secrets(str(e))}")
        rollers = backup["config"]["settings"].get("rollers") or []
        if not dry_run and any(r.get("positioning") for r in rollers):
            failed.append("roller: needs recalibration (/roller/0/calibrate)")
        return done, failed

    plan2 = gen2_restore_plan(backup["config"])
    need_reboot = False
    existing_scripts: dict[str, int] = {}
    existing_hooks: list[dict[str, Any]] = []
    if not dry_run:
        try:
            for s0 in (rpc(host, "Script.List", user=u, password=p) or {}).get("scripts", []):
                existing_scripts[s0.get("name")] = s0["id"]
        except Exception:
            pass
        try:
            existing_hooks = (rpc(host, "Webhook.List", user=u, password=p) or {}).get("hooks", [])
        except Exception:
            pass
    for method, params in plan2:
        if dry_run:
            done.append(f"{method} {json.dumps(params)[:160]}")
            continue
        try:
            if method == "Shelly.SetProfile":
                cur = (rpc(host, "Shelly.GetDeviceInfo", user=u, password=p) or {}).get("profile")
                if cur and cur != params["name"]:
                    rpc(host, method, params, user=u, password=p)
                    time.sleep(25)
            elif method == "__script__":
                s = params
                sid = existing_scripts.get(s.get("name"))
                if sid is None:
                    sid = rpc(host, "Script.Create", {"name": s.get("name")}, user=u, password=p)["id"]
                else:
                    try:
                        rpc(host, "Script.Stop", {"id": sid}, user=u, password=p)
                    except Exception:
                        pass
                code = s.get("code", "")
                for i in range(0, max(len(code), 1), 1024):
                    rpc(
                        host,
                        "Script.PutCode",
                        {"id": sid, "code": code[i : i + 1024], "append": i > 0},
                        user=u,
                        password=p,
                    )
                rpc(host, "Script.SetConfig", {"id": sid, "config": {"enable": bool(s.get("enable"))}}, user=u, password=p)
                if s.get("running"):
                    rpc(host, "Script.Start", {"id": sid}, user=u, password=p)
            elif method == "Webhook.Create" and any(
                h.get("name") == params.get("name")
                and h.get("event") == params.get("event")
                and h.get("cid") == params.get("cid")
                for h in existing_hooks
            ):
                done.append("Webhook exists: " + str(params.get("name")))
                continue
            else:
                res = rpc(host, method, params, user=u, password=p)
                if isinstance(res, dict) and res.get("restart_required"):
                    need_reboot = True
            done.append(method)
        except Exception as e:
            failed.append(f"{method}: {e}")
    if not dry_run and need_reboot:
        try:
            rpc(host, "Shelly.Reboot", user=u, password=p)
            time.sleep(20)
        except Exception as e:
            failed.append(f"reboot: {e}")
    sta2 = ((backup["config"].get("config") or {}).get("wifi") or {}).get("sta") or {}
    if sta2.get("ipv4mode") == "static" and sta2.get("ip"):
        cfg_ip = {
            "sta": {
                "ipv4mode": "static",
                "ip": sta2["ip"],
                "netmask": sta2.get("netmask"),
                "gw": sta2.get("gw"),
                "nameserver": sta2.get("nameserver"),
            }
        }
        if dry_run:
            done.append(f"WiFi.SetConfig static {sta2['ip']}")
        else:
            try:
                rpc(host, "WiFi.SetConfig", {"config": cfg_ip}, user=u, password=p)
                done.append(f"static IP {sta2['ip']}")
            except Exception as e:
                failed.append(f"static IP: {e}")
    if not dry_run and p:
        try:
            dev_id = (rpc(host, "Shelly.GetDeviceInfo", user=u, password=p) or {}).get("id")
            ha1 = hashlib.sha256(f"admin:{dev_id}:{p}".encode()).hexdigest()
            rpc(host, "Shelly.SetAuth", {"user": "admin", "realm": dev_id, "ha1": ha1}, user=u, password=p)
            done.append("auth")
        except Exception as e:
            failed.append(f"auth: {e}")
    if not dry_run:
        try:
            rpc(host, "KVS.Set", {"key": MARKER_KEY, "value": "restored " + backup["saved_at"]}, user=u, password=p)
        except Exception:
            pass
        if any(k.startswith("cover:") for k in (backup["config"].get("config") or {})):
            failed.append("cover: run calibration in HA/web UI (Cover.Calibrate)")
    return done, failed


# ---------------------------------------------------------------------------
# Global Settings (fleet-wide parameter updates for Gen1 & Gen2+)
# ---------------------------------------------------------------------------

GLOBAL_SETTINGS_KEYS = (
    "dns",
    "gateway",
    "disable_switch_reset",
    "sntp_server",
    "timezone",
    "eco_mode",
    "cloud_enabled",
    "ble_enabled",
    "discoverable",
)

GLOBAL_BOOL_SETTINGS = {
    "disable_switch_reset",
    "eco_mode",
    "cloud_enabled",
    "ble_enabled",
    "discoverable",
}


def _to_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    s = str(val or "").strip().lower()
    if s in ("true", "1", "yes", "on"):
        return True
    if s in ("false", "0", "no", "off"):
        return False
    raise ValueError(f"invalid boolean value: {val}")


def validate_global_setting(setting: str, value: Any) -> tuple[str, Any]:
    """Validate and normalize (setting, value) pair for global application."""
    key = str(setting or "").strip()
    if key not in GLOBAL_SETTINGS_KEYS:
        raise ValueError(f"unsupported global setting: {key}")
    if key in ("dns", "gateway"):
        s = str(value or "").strip()
        try:
            ip = str(ipaddress.IPv4Address(s))
        except Exception as err:
            raise ValueError(f"invalid IPv4 address for {key}: '{s}'") from err
        return key, ip
    if key in ("sntp_server", "timezone"):
        s = str(value or "").strip()
        if not s:
            raise ValueError(f"{key} cannot be empty")
        return key, s
    if key in GLOBAL_BOOL_SETTINGS:
        return key, _to_bool(value)
    return key, value


def extract_global_settings(payload: dict[str, Any] | None) -> dict[str, Any]:
    """Extract current global-configurable parameters from a device payload (live or backup)."""
    if not payload or not isinstance(payload, dict):
        return {}
    gen = int(payload.get("gen") or 1)
    cfg_wrap = payload.get("config") or {}
    if gen == 1:
        st = cfg_wrap.get("settings") or {}
        sta = st.get("wifi_sta") or {}
        sntp = st.get("sntp") or {}
        cloud = st.get("cloud") or {}
        return {
            "ipv4_mode": str(sta.get("ipv4_method") or ""),
            "iface": "wifi",
            "dns": str(sta.get("dns") or ""),
            "gateway": str(sta.get("gw") or ""),
            "disable_switch_reset": not reset_by_input_enabled(payload),
            "sntp_server": str(sntp.get("server") or st.get("sntp_server") or ""),
            "timezone": str(st.get("timezone") or ""),
            "eco_mode": bool(st["eco_mode_enabled"]) if "eco_mode_enabled" in st else None,
            "cloud_enabled": bool(cloud["enabled"]) if "enabled" in cloud else None,
            "ble_enabled": None,
            "discoverable": bool(st["discoverable"]) if "discoverable" in st else None,
        }

    conf = cfg_wrap.get("config") or {}
    eth = conf.get("eth") or {}
    sta = (conf.get("wifi") or {}).get("sta") or {}
    use_eth = bool(eth.get("enable"))
    net = eth if use_eth else sta
    sysc = conf.get("sys") or {}
    dev_cfg = sysc.get("device") or {}
    loc_cfg = sysc.get("location") or {}
    sntp_cfg = sysc.get("sntp") or {}
    cloud_cfg = conf.get("cloud") or {}
    ble_cfg = conf.get("ble")
    has_inputs = any(k.startswith("input:") and isinstance(v, dict) for k, v in conf.items())
    return {
        "ipv4_mode": str(net.get("ipv4mode") or ""),
        "iface": "eth" if use_eth else "wifi",
        "dns": str(net.get("nameserver") or ""),
        "gateway": str(net.get("gw") or ""),
        "disable_switch_reset": (not reset_by_input_enabled(payload)) if has_inputs else None,
        "sntp_server": str(sntp_cfg.get("server") or ""),
        "timezone": str(loc_cfg.get("tz") or ""),
        "eco_mode": bool(dev_cfg["eco_mode"]) if "eco_mode" in dev_cfg else None,
        "cloud_enabled": bool(cloud_cfg["enable"]) if "enable" in cloud_cfg else None,
        "ble_enabled": bool(ble_cfg["enable"]) if isinstance(ble_cfg, dict) and "enable" in ble_cfg else None,
        "discoverable": bool(dev_cfg["discoverable"]) if "discoverable" in dev_cfg else None,
    }


def fetch_device_config(
    dev: dict[str, Any],
    default_user: str = "admin",
    default_pass: str = "",
    timeout: int = 4,
) -> dict[str, Any]:
    """Fast single-request config fetch (Gen1 /settings or Gen2+ Shelly.GetConfig)."""
    host, gen = dev_addr(dev), int(dev["gen"])
    u = dev.get("user") or default_user
    p = dev.get("password") or default_pass
    if gen == 1:
        settings = gen1_get(host, "/settings", timeout=timeout, user=u, password=p)
        cfg: dict[str, Any] = {"settings": settings}
    else:
        conf = rpc(host, "Shelly.GetConfig", timeout=timeout, user=u, password=p)
        cfg = {"config": conf}
    return {
        "mac": dev["mac"],
        "gen": gen,
        "name": dev["name"],
        "host": dev["host"],
        "port": int(dev.get("port") or 80),
        "config": cfg,
    }


def apply_global_setting_device(
    dev: dict[str, Any],
    current: dict[str, Any],
    setting: str,
    value: Any,
    dry_run: bool = False,
    default_user: str = "admin",
    default_pass: str = "",
) -> dict[str, Any]:
    """Apply a single global setting to one online Shelly (Gen1 or Gen2+)."""
    key, val = validate_global_setting(setting, value)
    host = dev_addr(dev)
    gen = int(dev.get("gen") or current.get("gen") or 1)
    port = int(dev.get("port") or 80)
    u = dev.get("user") or default_user
    p = dev.get("password") or default_pass

    def _finish_rpc(res: Any, detail: str, before: Any, after: Any) -> dict[str, Any]:
        rebooted = False
        if isinstance(res, dict) and res.get("restart_required"):
            try:
                rpc(host, "Shelly.Reboot", user=u, password=p)
                rebooted = True
            except Exception:
                pass
        return {
            "status": "updated",
            "detail": detail,
            "before": before,
            "after": after,
            "rebooted": rebooted,
        }

    # --- Network settings: DNS & Gateway (Static IP only) ---
    if key in ("dns", "gateway"):
        if port != 80:
            return {"status": "skipped", "detail": "Range Extender client (DHCP)", "rebooted": False}
        if gen == 1:
            sta = (current.get("config", {}).get("settings") or {}).get("wifi_sta") or {}
            if sta.get("ipv4_method") != "static" or not sta.get("ip"):
                return {"status": "skipped", "detail": "DHCP", "rebooted": False}
            mask = str(sta.get("mask") or "").strip()
            gw = str(sta.get("gw") or "").strip()
            dns = str(sta.get("dns") or "").strip()
            if not mask or (key != "gateway" and not gw) or (key != "dns" and not dns):
                return {
                    "status": "skipped",
                    "detail": "Incomplete static network config (missing netmask/gateway/dns)",
                    "rebooted": False,
                }
            cur_val = dns if key == "dns" else gw
            if cur_val == val:
                return {"status": "already_ok", "detail": cur_val, "before": cur_val, "after": val, "rebooted": False}
            detail = f"{cur_val or '—'} → {val}"
            if dry_run:
                return {"status": "would_update", "detail": detail, "before": cur_val, "after": val, "rebooted": False}
            params: dict[str, Any] = {
                "ipv4_method": "static",
                "ip": sta["ip"],
                "netmask": mask,
                "gateway": val if key == "gateway" else gw,
                "dns": val if key == "dns" else dns,
            }
            gen1_get(host, "/settings/sta", params, user=u, password=p)
            return {"status": "updated", "detail": detail, "before": cur_val, "after": val, "rebooted": False}

        conf = current.get("config", {}).get("config") or {}
        eth = conf.get("eth") or {}
        sta = (conf.get("wifi") or {}).get("sta") or {}
        use_eth = bool(eth.get("enable"))
        net = eth if use_eth else sta
        if net.get("ipv4mode") != "static" or not net.get("ip"):
            return {"status": "skipped", "detail": "DHCP", "rebooted": False}
        mask = str(net.get("netmask") or "").strip()
        gw = str(net.get("gw") or "").strip()
        dns = str(net.get("nameserver") or "").strip()
        if not mask or (key != "gateway" and not gw) or (key != "dns" and not dns):
            return {
                "status": "skipped",
                "detail": "Incomplete static network config (missing netmask/gateway/dns)",
                "rebooted": False,
            }
        cur_val = dns if key == "dns" else gw
        if cur_val == val:
            return {"status": "already_ok", "detail": cur_val, "before": cur_val, "after": val, "rebooted": False}
        detail = f"{cur_val or '—'} → {val}"
        if dry_run:
            return {"status": "would_update", "detail": detail, "before": cur_val, "after": val, "rebooted": False}
        new_net: dict[str, Any] = {
            "ipv4mode": "static",
            "ip": net["ip"],
            "netmask": mask,
            "gw": val if key == "gateway" else gw,
            "nameserver": val if key == "dns" else dns,
        }
        if use_eth:
            new_net["enable"] = True
            res = rpc(host, "Eth.SetConfig", {"config": new_net}, user=u, password=p)
        else:
            res = rpc(host, "WiFi.SetConfig", {"config": {"sta": new_net}}, user=u, password=p)
        return _finish_rpc(res, detail, cur_val, val)

    # --- Disable factory reset from switch ---
    if key == "disable_switch_reset":
        want_protected = bool(val)
        if gen == 1:
            st = current.get("config", {}).get("settings") or {}
            cur_protected = not bool(st.get("factory_reset_from_switch") or st.get("pon_wifi_reset"))
            if cur_protected == want_protected:
                return {"status": "already_ok", "detail": str(cur_protected), "before": cur_protected, "after": want_protected, "rebooted": False}
            detail = f"{cur_protected} → {want_protected}"
            if dry_run:
                return {"status": "would_update", "detail": detail, "before": cur_protected, "after": want_protected, "rebooted": False}
            params = {"factory_reset_from_switch": _gen1_val(not want_protected)}
            if "pon_wifi_reset" in st:
                params["pon_wifi_reset"] = _gen1_val(not want_protected)
            gen1_get(host, "/settings", params, user=u, password=p)
            return {"status": "updated", "detail": detail, "before": cur_protected, "after": want_protected, "rebooted": False}

        conf = current.get("config", {}).get("config") or {}
        inputs = [(k, v) for k, v in conf.items() if k.startswith("input:") and isinstance(v, dict)]
        if not inputs:
            return {"status": "skipped", "detail": "No inputs", "rebooted": False}
        target_fr = not want_protected
        to_change = [int(k.split(":")[1]) for k, v in inputs if bool(v.get("factory_reset")) != target_fr]
        if not to_change:
            return {"status": "already_ok", "detail": str(want_protected), "before": want_protected, "after": want_protected, "rebooted": False}
        detail = f"{len(to_change)} input(s) → factory_reset={str(target_fr).lower()}"
        if dry_run:
            return {"status": "would_update", "detail": detail, "before": not want_protected, "after": want_protected, "rebooted": False}
        rebooted = False
        for iid in to_change:
            res = rpc(host, "Input.SetConfig", {"id": iid, "config": {"factory_reset": target_fr}}, user=u, password=p)
            if isinstance(res, dict) and res.get("restart_required"):
                rebooted = True
        if rebooted:
            try:
                rpc(host, "Shelly.Reboot", user=u, password=p)
            except Exception:
                rebooted = False
        return {"status": "updated", "detail": detail, "before": not want_protected, "after": want_protected, "rebooted": rebooted}

    # --- SNTP / NTP Server ---
    if key == "sntp_server":
        if gen == 1:
            st = current.get("config", {}).get("settings") or {}
            cur_val = str(((st.get("sntp") or {}).get("server")) or st.get("sntp_server") or "").strip()
            if cur_val == val:
                return {"status": "already_ok", "detail": cur_val, "before": cur_val, "after": val, "rebooted": False}
            detail = f"{cur_val or '—'} → {val}"
            if dry_run:
                return {"status": "would_update", "detail": detail, "before": cur_val, "after": val, "rebooted": False}
            gen1_get(host, "/settings", {"sntp_server": val}, user=u, password=p)
            return {"status": "updated", "detail": detail, "before": cur_val, "after": val, "rebooted": False}

        conf = current.get("config", {}).get("config") or {}
        cur_val = str((((conf.get("sys") or {}).get("sntp")) or {}).get("server") or "").strip()
        if cur_val == val:
            return {"status": "already_ok", "detail": cur_val, "before": cur_val, "after": val, "rebooted": False}
        detail = f"{cur_val or '—'} → {val}"
        if dry_run:
            return {"status": "would_update", "detail": detail, "before": cur_val, "after": val, "rebooted": False}
        res = rpc(host, "Sys.SetConfig", {"config": {"sntp": {"server": val}}}, user=u, password=p)
        return _finish_rpc(res, detail, cur_val, val)

    # --- Timezone ---
    if key == "timezone":
        if gen == 1:
            st = current.get("config", {}).get("settings") or {}
            cur_val = str(st.get("timezone") or "").strip()
            if cur_val == val:
                return {"status": "already_ok", "detail": cur_val, "before": cur_val, "after": val, "rebooted": False}
            detail = f"{cur_val or '—'} → {val}"
            if dry_run:
                return {"status": "would_update", "detail": detail, "before": cur_val, "after": val, "rebooted": False}
            gen1_get(host, "/settings", {"tzautodetect": "false", "timezone": val}, user=u, password=p)
            return {"status": "updated", "detail": detail, "before": cur_val, "after": val, "rebooted": False}

        conf = current.get("config", {}).get("config") or {}
        cur_val = str((((conf.get("sys") or {}).get("location")) or {}).get("tz") or "").strip()
        if cur_val == val:
            return {"status": "already_ok", "detail": cur_val, "before": cur_val, "after": val, "rebooted": False}
        detail = f"{cur_val or '—'} → {val}"
        if dry_run:
            return {"status": "would_update", "detail": detail, "before": cur_val, "after": val, "rebooted": False}
        res = rpc(host, "Sys.SetConfig", {"config": {"location": {"tz": val}}}, user=u, password=p)
        return _finish_rpc(res, detail, cur_val, val)

    # --- Eco Mode ---
    if key == "eco_mode":
        bval = bool(val)
        if gen == 1:
            st = current.get("config", {}).get("settings") or {}
            if "eco_mode_enabled" not in st:
                return {"status": "skipped", "detail": "Not supported", "rebooted": False}
            cur_val = bool(st.get("eco_mode_enabled"))
            if cur_val == bval:
                return {"status": "already_ok", "detail": str(cur_val), "before": cur_val, "after": bval, "rebooted": False}
            detail = f"{cur_val} → {bval}"
            if dry_run:
                return {"status": "would_update", "detail": detail, "before": cur_val, "after": bval, "rebooted": False}
            gen1_get(host, "/settings", {"eco_mode_enabled": _gen1_val(bval)}, user=u, password=p)
            return {"status": "updated", "detail": detail, "before": cur_val, "after": bval, "rebooted": False}

        dev_cfg = ((current.get("config", {}).get("config") or {}).get("sys") or {}).get("device") or {}
        if "eco_mode" not in dev_cfg:
            return {"status": "skipped", "detail": "Not supported", "rebooted": False}
        cur_val = bool(dev_cfg.get("eco_mode"))
        if cur_val == bval:
            return {"status": "already_ok", "detail": str(cur_val), "before": cur_val, "after": bval, "rebooted": False}
        detail = f"{cur_val} → {bval}"
        if dry_run:
            return {"status": "would_update", "detail": detail, "before": cur_val, "after": bval, "rebooted": False}
        res = rpc(host, "Sys.SetConfig", {"config": {"device": {"eco_mode": bval}}}, user=u, password=p)
        return _finish_rpc(res, detail, cur_val, bval)

    # --- Shelly Cloud ---
    if key == "cloud_enabled":
        bval = bool(val)
        if gen == 1:
            cl = (current.get("config", {}).get("settings") or {}).get("cloud") or {}
            if "enabled" not in cl:
                return {"status": "skipped", "detail": "Not supported", "rebooted": False}
            cur_val = bool(cl.get("enabled"))
            if cur_val == bval:
                return {"status": "already_ok", "detail": str(cur_val), "before": cur_val, "after": bval, "rebooted": False}
            detail = f"{cur_val} → {bval}"
            if dry_run:
                return {"status": "would_update", "detail": detail, "before": cur_val, "after": bval, "rebooted": False}
            gen1_get(host, "/settings/cloud", {"enabled": _gen1_val(bval)}, user=u, password=p)
            return {"status": "updated", "detail": detail, "before": cur_val, "after": bval, "rebooted": False}

        cl = (current.get("config", {}).get("config") or {}).get("cloud") or {}
        if "enable" not in cl:
            return {"status": "skipped", "detail": "Not supported", "rebooted": False}
        cur_val = bool(cl.get("enable"))
        if cur_val == bval:
            return {"status": "already_ok", "detail": str(cur_val), "before": cur_val, "after": bval, "rebooted": False}
        detail = f"{cur_val} → {bval}"
        if dry_run:
            return {"status": "would_update", "detail": detail, "before": cur_val, "after": bval, "rebooted": False}
        res = rpc(host, "Cloud.SetConfig", {"config": {"enable": bval}}, user=u, password=p)
        return _finish_rpc(res, detail, cur_val, bval)

    # --- Bluetooth (BLE, Gen2+ only) ---
    if key == "ble_enabled":
        bval = bool(val)
        if gen == 1:
            return {"status": "skipped", "detail": "Gen2+ only", "rebooted": False}
        ble = (current.get("config", {}).get("config") or {}).get("ble")
        if not isinstance(ble, dict) or "enable" not in ble:
            return {"status": "skipped", "detail": "Not supported", "rebooted": False}
        cur_val = bool(ble.get("enable"))
        if cur_val == bval:
            return {"status": "already_ok", "detail": str(cur_val), "before": cur_val, "after": bval, "rebooted": False}
        detail = f"{cur_val} → {bval}"
        if dry_run:
            return {"status": "would_update", "detail": detail, "before": cur_val, "after": bval, "rebooted": False}
        res = rpc(host, "BLE.SetConfig", {"config": {"enable": bval}}, user=u, password=p)
        return _finish_rpc(res, detail, cur_val, bval)

    # --- Discoverable (mDNS) ---
    if key == "discoverable":
        bval = bool(val)
        if gen == 1:
            st = current.get("config", {}).get("settings") or {}
            if "discoverable" not in st:
                return {"status": "skipped", "detail": "Not supported", "rebooted": False}
            cur_val = bool(st.get("discoverable"))
            if cur_val == bval:
                return {"status": "already_ok", "detail": str(cur_val), "before": cur_val, "after": bval, "rebooted": False}
            detail = f"{cur_val} → {bval}"
            if dry_run:
                return {"status": "would_update", "detail": detail, "before": cur_val, "after": bval, "rebooted": False}
            gen1_get(host, "/settings", {"discoverable": _gen1_val(bval)}, user=u, password=p)
            return {"status": "updated", "detail": detail, "before": cur_val, "after": bval, "rebooted": False}

        dev_cfg = ((current.get("config", {}).get("config") or {}).get("sys") or {}).get("device") or {}
        if "discoverable" not in dev_cfg:
            return {"status": "skipped", "detail": "Not supported", "rebooted": False}
        cur_val = bool(dev_cfg.get("discoverable"))
        if cur_val == bval:
            return {"status": "already_ok", "detail": str(cur_val), "before": cur_val, "after": bval, "rebooted": False}
        detail = f"{cur_val} → {bval}"
        if dry_run:
            return {"status": "would_update", "detail": detail, "before": cur_val, "after": bval, "rebooted": False}
        res = rpc(host, "Sys.SetConfig", {"config": {"device": {"discoverable": bval}}}, user=u, password=p)
        return _finish_rpc(res, detail, cur_val, bval)

    return {"status": "skipped", "detail": "Unsupported", "rebooted": False}
