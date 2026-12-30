"""Async Home Assistant manager for Shelly Guard."""

from __future__ import annotations

import asyncio
import datetime
import logging
import time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
)
from homeassistant.helpers.dispatcher import async_dispatcher_send

from . import core
from .const import (
    CONF_ASUS_ROUTER_PASSWORD,
    CONF_ASUS_ROUTER_URL,
    CONF_ASUS_ROUTER_USER,
    CONF_AUTO_RESTORE,
    CONF_BACKUP_DIR,
    CONF_HARDEN,
    CONF_KEEP_VERSIONS,
    CONF_NETALERTX_TOKEN,
    CONF_NETALERTX_URL,
    CONF_NOTIFY_SERVICE,
    CONF_NOTIFY_THREAD_ID,
    CONF_SCAN_DEVICES,
    CONF_SCAN_EVERY_MIN,
    CONF_SHELLY_PASSWORD,
    CONF_SHELLY_USER,
    CONF_WIFI_PASSWORD,
    DEFAULT_AUTO_RESTORE,
    DEFAULT_BACKUP_DIR,
    DEFAULT_HARDEN,
    DEFAULT_KEEP_VERSIONS,
    DEFAULT_SCAN_DEVICES,
    DEFAULT_SCAN_EVERY_MIN,
    DEFAULT_SHELLY_USER,
    SIGNAL_UPDATE,
)

_LOGGER = logging.getLogger(__name__)


class ShellyGuardManager:
    """Coordinates Shelly Guard checks, backups, hardening, Range Extender discovery and state."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self._lock = asyncio.Lock()
        self.backup_dir: str = DEFAULT_BACKUP_DIR
        self.suspect: dict[str, int] = {}
        self.offline_runs: dict[str, int] = {}
        self.notified: dict[str, str] = {}
        self.last_scan_ts: float = 0.0
        self.metadata: dict[str, dict[str, Any]] = {}
        self.pending_new_devices: dict[str, dict[str, Any]] = {}
        self.device_table: dict[str, dict[str, Any]] = {}
        self.live_configs: dict[str, dict[str, Any]] = {}
        self.global_job: dict[str, Any] | None = None
        self.status: dict[str, Any] = {
            "devices": 0,
            "faulty": 0,
            "pending_new": 0,
            "offline": [],
            "reset_detected": [],
            "restored": [],
            "errors": [],
            "hardened": [],
            "last_backup": None,
            "last_device_backup": None,
            "last_check": None,
            "last_device_check": None,
            "state_ts": None,
        }

    def _cfg(self, key: str, default: Any = None) -> Any:
        if key in self.entry.options:
            return self.entry.options[key]
        return self.entry.data.get(key, default)

    async def _save_metadata(self) -> None:
        await self.hass.async_add_executor_job(core.write_metadata, self.backup_dir, self.metadata)

    def _touch_meta_snapshot(self, mac: str, dev: dict[str, Any]) -> dict[str, Any]:
        m = self.metadata.setdefault(mac, {})
        m["last_name"] = dev.get("name") or m.get("last_name") or mac
        if dev.get("area"):
            m["last_area"] = dev["area"]
        if dev.get("model"):
            m["last_model"] = dev["model"]
        if dev.get("host"):
            m["last_host"] = dev["host"]
        if dev.get("port"):
            m["last_port"] = int(dev["port"])
        if dev.get("gen"):
            m["last_gen"] = int(dev["gen"])
        m.setdefault("lifecycle", "active")
        m.setdefault("backup_enabled", True)
        m.setdefault("auto_backup_on_change", False)
        m.setdefault("auto_restore_enabled", False)
        return m

    @staticmethod
    def _backup_flags(meta: dict[str, Any]) -> tuple[bool, bool]:
        return bool(meta.get("backup_enabled", True)), bool(meta.get("auto_backup_on_change", False))

    @staticmethod
    def _auto_restore_enabled(meta: dict[str, Any]) -> bool:
        return bool(meta.get("auto_restore_enabled", False))

    async def _evaluate_auto_backup(
        self,
        mac: str,
        dev: dict[str, Any],
        cur: dict[str, Any],
        backup: dict[str, Any] | None,
        meta: dict[str, Any],
        keep: int,
    ) -> dict[str, Any]:
        """Apply per-device backup flags & 1-auto-backup-per-FW-version policy.
        Returns dict with keys: saved, changed, effective_backup, bcount, config_changed, diff_count, diff_preview, reason.
        """
        self.live_configs[mac] = cur
        bk_enabled, auto_on_change = self._backup_flags(meta)
        cur_fw = core.short_fw(cur.get("fw"))
        bk_fw = core.short_fw((backup or {}).get("fw")) if backup else ""
        cfg_changed, diff_rows = core.config_has_changes(cur, backup) if backup else (False, [])
        fw_changed = bool(backup is not None and cur_fw and bk_fw and cur_fw != bk_fw)
        diff_preview = [r["key"] for r in diff_rows[:5]]

        if not bk_enabled:
            bcount = await self.hass.async_add_executor_job(core.count_backups, self.backup_dir, mac)
            return {
                "saved": False,
                "changed": False,
                "effective_backup": backup,
                "bcount": bcount,
                "config_changed": cfg_changed,
                "diff_count": len(diff_rows),
                "diff_preview": diff_preview,
                "reason": "backup_disabled",
            }

        if backup is None:
            changed = await self.hass.async_add_executor_job(
                core.write_backup, self.backup_dir, mac, cur, keep, False
            )
            bcount = await self.hass.async_add_executor_job(core.count_backups, self.backup_dir, mac)
            self._log_device_event(
                mac, "ok", "backup", f"Initial backup saved (FW {cur_fw or '?'}, #{(cur.get('digest') or '')[:8]})"
            )
            return {
                "saved": True,
                "changed": changed,
                "effective_backup": cur,
                "bcount": bcount,
                "config_changed": False,
                "diff_count": 0,
                "diff_preview": [],
                "reason": "initial",
            }

        if not cfg_changed and not fw_changed:
            pruned = await self.hass.async_add_executor_job(core.dedupe_auto_snapshots, self.backup_dir, mac)
            eff_bk = (
                await self.hass.async_add_executor_job(core.read_backup, self.backup_dir, mac)
                if pruned
                else backup
            ) or backup
            bcount = await self.hass.async_add_executor_job(core.count_backups, self.backup_dir, mac)
            kept_ts = (eff_bk or {}).get("saved_at") or ""
            kept_dg = ((eff_bk or {}).get("digest") or "")[:8]
            extra = f"; removed {pruned} duplicate(s)" if pruned else ""
            self._log_device_event(
                mac,
                "info",
                "backup",
                f"No changes (FW {cur_fw or '?'}, #{kept_dg}) — kept oldest backup ({kept_ts}){extra}",
            )
            return {
                "saved": False,
                "changed": False,
                "effective_backup": eff_bk,
                "bcount": bcount,
                "config_changed": False,
                "diff_count": 0,
                "diff_preview": [],
                "reason": "unchanged",
            }

        if not cfg_changed and fw_changed:
            # Firmware-only upgrade: always keep old FW backup & create new automatic backup for new FW
            changed = await self.hass.async_add_executor_job(
                core.write_backup, self.backup_dir, mac, cur, keep, False
            )
            bcount = await self.hass.async_add_executor_job(core.count_backups, self.backup_dir, mac)
            self._log_device_event(
                mac,
                "ok",
                "backup",
                f"Firmware upgraded ({bk_fw} → {cur_fw}) — kept previous backup and saved new version",
            )
            return {
                "saved": True,
                "changed": changed,
                "effective_backup": cur,
                "bcount": bcount,
                "config_changed": False,
                "diff_count": 0,
                "diff_preview": [],
                "reason": "fw_upgrade",
            }

        # Config changed
        if auto_on_change:
            changed = await self.hass.async_add_executor_job(
                core.write_backup, self.backup_dir, mac, cur, keep, False
            )
            bcount = await self.hass.async_add_executor_job(core.count_backups, self.backup_dir, mac)
            self._log_device_event(
                mac,
                "ok",
                "backup",
                f"Auto-backup updated ({len(diff_rows)} change(s), FW {cur_fw or '?'}, #{(cur.get('digest') or '')[:8]})",
            )
            return {
                "saved": True,
                "changed": changed,
                "effective_backup": cur,
                "bcount": bcount,
                "config_changed": False,
                "diff_count": 0,
                "diff_preview": [],
                "reason": "auto_updated",
            }

        # Config changed, auto_backup_on_change is False -> preserve old backup & flag differences
        bcount = await self.hass.async_add_executor_job(core.count_backups, self.backup_dir, mac)
        self._log_device_event(
            mac,
            "warn",
            "diff",
            f"{len(diff_rows)} config difference(s) vs backup (auto-backup on change disabled)",
        )
        return {
            "saved": False,
            "changed": False,
            "effective_backup": backup,
            "bcount": bcount,
            "config_changed": True,
            "diff_count": len(diff_rows),
            "diff_preview": diff_preview,
            "reason": "diff_flagged",
        }

    def _log_device_event(self, mac: str, level: str, event: str, msg: str) -> None:
        """Append a timestamped event to a device's persistent log (last 30 entries)."""
        m = self.metadata.setdefault(mac, {"lifecycle": "active"})
        evts = m.setdefault("events", [])
        if not isinstance(evts, list):
            evts = []
            m["events"] = evts
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        clean_msg = str(msg or "").strip()[:220]
        # Avoid spamming consecutive identical offline or unchanged-backup entries; refresh timestamp instead
        if (
            evts
            and evts[-1].get("event") == event
            and evts[-1].get("msg") == clean_msg
            and event in ("offline", "backup")
        ):
            evts[-1]["ts"] = ts
            evts[-1]["count"] = int(evts[-1].get("count") or 1) + 1
        else:
            evts.append({"ts": ts, "level": level, "event": event, "msg": clean_msg})
        if len(evts) > 30:
            del evts[:-30]
        if mac in self.device_table:
            self.device_table[mac]["events"] = list(evts)

    @staticmethod
    def _apply_meta_fields(
        meta: dict[str, Any],
        purchase_date: str | None = None,
        warranty_months: int | None = None,
        vendor: str | None = None,
        invoice_number: str | None = None,
        notes: str | None = None,
    ) -> None:
        if purchase_date is not None:
            meta["purchase_date"] = str(purchase_date).strip()
        if warranty_months is not None and str(warranty_months).strip() != "":
            meta["warranty_months"] = int(warranty_months)
        if vendor is not None:
            meta["vendor"] = str(vendor).strip()
        if invoice_number is not None:
            meta["invoice_number"] = str(invoice_number).strip()
        if notes is not None:
            meta["notes"] = str(notes).strip()

    async def async_init(self) -> None:
        pref = self._cfg(CONF_BACKUP_DIR, DEFAULT_BACKUP_DIR)
        self.backup_dir = await self.hass.async_add_executor_job(core.resolve_dir, pref, DEFAULT_BACKUP_DIR)
        self.metadata = await self.hass.async_add_executor_job(core.read_metadata, self.backup_dir)
        await self._seed_table_from_registry()
        self._publish()

    async def _seed_table_from_registry(self) -> None:
        """Populate initial device rows from HA registries + existing backups + faulty/replaced metadata."""
        inv = self.shelly_inventory()
        first_seed = len(self.metadata) == 0
        meta_changed = False
        for mac, dev in inv.items():
            m = self._touch_meta_snapshot(mac, dev)
            backup = await self.hass.async_add_executor_job(core.read_backup, self.backup_dir, mac)
            bcount = await self.hass.async_add_executor_job(core.count_backups, self.backup_dir, mac)
            if not m.get("known") and not m.get("pending_new") and (first_seed or backup is not None):
                m["known"] = True
                meta_changed = True
            self.device_table[mac] = core.build_device_row(
                mac, dev, cur=None, backup=backup, online=True, meta=m, backup_count=bcount
            )
        # Keep faulty / replaced devices visible even if removed from HA Shelly integration
        for mac, m in self.metadata.items():
            if mac not in self.device_table and m.get("lifecycle") in ("faulty", "replaced"):
                backup = await self.hass.async_add_executor_job(core.read_backup, self.backup_dir, mac)
                bcount = await self.hass.async_add_executor_job(core.count_backups, self.backup_dir, mac)
                stub = {
                    "mac": mac,
                    "name": m.get("last_name") or (backup or {}).get("name") or mac,
                    "area": m.get("last_area") or (backup or {}).get("area") or "",
                    "host": m.get("last_host") or (backup or {}).get("host") or "",
                    "port": int(m.get("last_port") or (backup or {}).get("port") or 80),
                    "gen": int(m.get("last_gen") or (backup or {}).get("gen") or 1),
                    "model": m.get("last_model") or (backup or {}).get("model") or "",
                }
                self.device_table[mac] = core.build_device_row(
                    mac, stub, cur=None, backup=backup, online=False, meta=m, backup_count=bcount
                )
        if meta_changed:
            await self._save_metadata()
        self.status["devices"] = len(inv)
        await self.async_detect_new_devices(inv=inv, notify=False)

    async def async_detect_new_devices(
        self, inv: dict[str, dict[str, Any]] | None = None, notify: bool = True
    ) -> None:
        """Detect newly added Shelly MACs for warranty registration and optional faulty replacement."""
        inv = inv if inv is not None else self.shelly_inventory()
        candidates_exist = any(
            (r.get("lifecycle") == "faulty") or (not r.get("online") and r.get("lifecycle") == "active")
            for r in self.device_table.values()
        )
        meta_changed = False
        now_iso = datetime.datetime.now().isoformat(timespec="seconds")
        for mac, dev in inv.items():
            m = self._touch_meta_snapshot(mac, dev)
            if m.get("known") and not m.get("pending_new"):
                self.pending_new_devices.pop(mac, None)
                continue

            already_notified = bool(m.get("pending_notified"))
            if not m.get("pending_new"):
                m["pending_new"] = True
                m["known"] = False
                m["detected_at"] = m.get("detected_at") or now_iso
                meta_changed = True

            if mac not in self.device_table:
                backup = await self.hass.async_add_executor_job(core.read_backup, self.backup_dir, mac)
                bcount = await self.hass.async_add_executor_job(core.count_backups, self.backup_dir, mac)
                self.device_table[mac] = core.build_device_row(
                    mac, dev, cur=None, backup=backup, online=True, meta=m, backup_count=bcount
                )

            self.pending_new_devices[mac] = {
                "mac": mac,
                "name": dev["name"],
                "area": dev.get("area") or "",
                "model": dev.get("model") or "",
                "host": dev["host"],
                "port": int(dev.get("port") or 80),
                "gen": int(dev.get("gen") or 1),
                "detected_at": m.get("detected_at") or now_iso,
            }

            if notify and not already_notified:
                m["pending_notified"] = True
                meta_changed = True
                extra = (
                    "confirma se substitui um dispositivo avariado ou regista os dados de garantia."
                    if candidates_exist
                    else "regista os dados de compra/garantia e o backup inicial."
                )
                await self._notify(
                    "Novo Shelly detetado",
                    f"{dev['name']} ({dev.get('model') or 'Shelly'}) entrou na rede. "
                    f"Abre o painel Shelly Guard e {extra}",
                )

        # Drop pending entries that disappeared from HA
        for stale in [m for m in list(self.pending_new_devices) if m not in inv]:
            self.pending_new_devices.pop(stale, None)
        if meta_changed:
            await self._save_metadata()

    def shelly_inventory(self) -> dict[str, dict[str, Any]]:
        dreg = dr.async_get(self.hass)
        areg = ar.async_get(self.hass)
        ereg = er.async_get(self.hass)
        default_user = self._cfg(CONF_SHELLY_USER, DEFAULT_SHELLY_USER) or DEFAULT_SHELLY_USER
        default_pass = self._cfg(CONF_SHELLY_PASSWORD, "") or ""
        out: dict[str, dict[str, Any]] = {}
        for entry in self.hass.config_entries.async_entries("shelly"):
            if entry.source == "ignore" or entry.disabled_by:
                continue
            host = entry.data.get("host")
            port = int(entry.data.get("port") or 80)
            gen = int(entry.data.get("gen") or 1)
            mac = core.norm_mac(entry.unique_id or "")
            if not host or not mac:
                continue
            name, area, model, label, sw_ver = entry.title, None, entry.data.get("model"), None, None
            for dev in dr.async_entries_for_config_entry(dreg, entry.entry_id):
                if dev.via_device_id:
                    continue
                label = dev.name_by_user
                name = dev.name or name
                model = dev.model or model
                sw_ver = dev.sw_version
                if dev.area_id and (area_obj := areg.async_get_area(dev.area_id)):
                    area = area_obj.name
                break
            upd_eid = None
            for ent in er.async_entries_for_config_entry(ereg, entry.entry_id):
                if ent.entity_id.startswith("update.") and not ent.disabled_by and "beta" not in ent.entity_id:
                    upd_eid = ent.entity_id
                    break
            out[mac] = {
                "mac": mac,
                "host": host,
                "port": port,
                "gen": gen,
                "name": name,
                "area": area,
                "model": model,
                "label": label,
                "sw_version": sw_ver,
                "update_entity": upd_eid,
                "entry_id": entry.entry_id,
                "state": str(entry.state),
                "user": default_user,
                "password": default_pass,
            }
        return out

    def get_state_payload(self) -> dict[str, Any]:
        rows = sorted(
            self.device_table.values(),
            key=lambda x: (
                0 if x.get("lifecycle") == "faulty" else (1 if not x.get("online", True) else 2),
                (x.get("name") or "").lower(),
            ),
        )
        return {
            "updated_at": self.status.get("state_ts"),
            "status": self.status,
            "devices": rows,
            "pending_new_devices": list(self.pending_new_devices.values()),
            "global_job": self.global_job,
            "keep_versions": int(self._cfg(CONF_KEEP_VERSIONS, DEFAULT_KEEP_VERSIONS)),
        }

    def _publish(self) -> None:
        self.status["state_ts"] = datetime.datetime.now().isoformat(timespec="seconds")
        self.status["faulty"] = sum(1 for r in self.device_table.values() if r.get("lifecycle") == "faulty")
        self.status["pending_new"] = len(self.pending_new_devices)
        async_dispatcher_send(self.hass, SIGNAL_UPDATE)

    async def _notify(self, title: str, message: str) -> None:
        _LOGGER.warning("[shelly_guard] %s: %s", title, message)
        svc_full = str(self._cfg(CONF_NOTIFY_SERVICE, "") or "").strip()
        if svc_full and "." in svc_full:
            dom, svc = svc_full.split(".", 1)
            payload: dict[str, Any] = {"title": title, "message": message}
            tid = self._cfg(CONF_NOTIFY_THREAD_ID, "")
            if tid:
                payload["data"] = {"push": {"thread-id": tid}}
            try:
                await self.hass.services.async_call(dom, svc, payload, blocking=False)
            except Exception as e:
                _LOGGER.error("[shelly_guard] notify failed: %s", e)

    async def _resolve_via_range_extenders(
        self,
        offline_map: dict[str, dict[str, Any]],
        range_extenders: list[dict[str, Any]],
    ) -> dict[str, dict[str, Any]]:
        resolved: dict[str, dict[str, Any]] = {}
        if not offline_map or not range_extenders:
            return resolved
        du = self._cfg(CONF_SHELLY_USER, DEFAULT_SHELLY_USER) or DEFAULT_SHELLY_USER
        dp = self._cfg(CONF_SHELLY_PASSWORD, "") or ""
        for ext in range_extenders:
            u = ext.get("user") or du
            p = ext.get("password") or dp
            try:
                res = await self.hass.async_add_executor_job(
                    core.rpc, core.dev_addr(ext), "WiFi.ListAPClients", None, 4, u, p
                )
            except Exception as e:
                _LOGGER.debug("[shelly_guard] ListAPClients %s: %s", ext["name"], e)
                continue
            for c in (res or {}).get("ap_clients") or []:
                cmac = core.norm_mac(c.get("mac") or "")
                mport = c.get("mport")
                if not cmac or cmac not in offline_map or not mport:
                    continue
                dev = offline_map[cmac]
                new_host, new_port = ext["host"], int(mport)
                address_changed = (
                    dev.get("host") != new_host or int(dev.get("port") or 80) != new_port
                )
                resolved[cmac] = {
                    "via": ext["name"],
                    "host": new_host,
                    "port": new_port,
                    "client_ip": c.get("ip"),
                    "address_changed": address_changed,
                }
                self.offline_runs.pop(cmac, None)
                re_key = f"re:{new_host}:{new_port}"
                if address_changed and self.notified.get(cmac) != re_key:
                    self.notified[cmac] = re_key
                    await self._notify(
                        "Shelly via Range Extender",
                        f"{dev['name']} ({dev['area'] or '-'}) is connected via Range Extender "
                        f"{ext['name']} at {new_host}:{new_port}. "
                        f"Update its address using the Shelly integration's Reconfigure option in Home Assistant.",
                    )
                elif not address_changed:
                    self.notified.pop(cmac, None)
        return resolved

    async def _fetch_single_with_re(
        self,
        mac: str,
        dev: dict[str, Any],
        inv: dict[str, dict[str, Any]],
        du: str,
        dp: str,
    ) -> tuple[dict[str, Any] | None, dict[str, Any], str]:
        try:
            cur = await self.hass.async_add_executor_job(core.fetch_device, dev, du, dp)
            return cur, dev, ""
        except Exception as e:
            err_msg = f"{type(e).__name__} {str(e)[:120]}"
            re_hosts = [d for d in inv.values() if d["gen"] != 1 and d["mac"] != mac]
            re_res = await self._resolve_via_range_extenders({mac: dev}, re_hosts)
            if mac in re_res:
                dev_re = dict(dev)
                dev_re["host"] = re_res[mac]["host"]
                dev_re["port"] = re_res[mac]["port"]
                try:
                    cur = await self.hass.async_add_executor_job(core.fetch_device, dev_re, du, dp)
                    return cur, dev_re, ""
                except Exception as e2:
                    return None, dev_re, str(e2)[:120]
            return None, dev, err_msg

    async def _scan_for_reset_aps(
        self,
        offline_devs: dict[str, dict[str, Any]],
        online_gen2: list[dict[str, Any]],
    ) -> None:
        areas = {d["area"] for d in offline_devs.values() if d.get("area")}
        same = [d for d in online_gen2 if d.get("area") in areas]
        other = [d for d in online_gen2 if d.get("area") not in areas]
        limit = int(self._cfg(CONF_SCAN_DEVICES, DEFAULT_SCAN_DEVICES))
        scanners = (same + other)[:limit]
        du = self._cfg(CONF_SHELLY_USER, DEFAULT_SHELLY_USER) or DEFAULT_SHELLY_USER
        dp = self._cfg(CONF_SHELLY_PASSWORD, "") or ""
        scans: dict[str, list[dict[str, Any]]] = {}
        for d in scanners:
            res, err = await self.hass.async_add_executor_job(
                core.wifi_scan, core.dev_addr(d), d.get("user") or du, d.get("password") or dp
            )
            if res is None:
                _LOGGER.warning("[shelly_guard] scan via %s failed: %s", d["name"], err)
                continue
            scans[d["name"]] = res
        found = core.match_reset_aps(offline_devs, scans)
        needs = []
        for mac, hit in found.items():
            dev = offline_devs[mac]
            item = {
                "mac": mac,
                "name": dev["name"],
                "area": dev.get("area"),
                "gen": dev["gen"],
                "ssid": hit["ssid"],
                "near": hit["near"],
                "rssi": hit["rssi"],
            }
            needs.append(item)
            if self.notified.get(mac) == hit["ssid"]:
                continue
            self.notified[mac] = hit["ssid"]
            if dev["gen"] == 1:
                how = (
                    f"Connect to Wi-Fi '{hit['ssid']}', open http://192.168.33.1 > "
                    "Internet & Security > Wi-Fi Mode - Client and join your home Wi-Fi."
                )
            else:
                how = (
                    "In Home Assistant open Settings > Devices & services > Discovered and use "
                    "'Provision Wi-Fi via Bluetooth' (or join its Wi-Fi and open http://192.168.33.1)."
                )
            await self._notify(
                "Shelly needs Wi-Fi",
                f"{dev['name']} ({dev.get('area') or '-'}) appears factory-reset and is broadcasting "
                f"'{hit['ssid']}' near {hit['near']}. {how}",
            )
            self.hass.bus.async_fire("shelly_guard_reconnect_needed", item)
        self.status["needs_reconnect"] = needs
        self.status["last_scan"] = {
            "at": datetime.datetime.now().isoformat(timespec="seconds"),
            "scanners": list(scans.keys()),
            "offline_checked": [d["name"] for d in offline_devs.values()],
        }

    async def async_check_all(self) -> None:
        if self._lock.locked():
            _LOGGER.debug("[shelly_guard] check already running, skipping")
            return
        async with self._lock:
            inv = self.shelly_inventory()
            self.status["devices"] = len(inv)
            keep = int(self._cfg(CONF_KEEP_VERSIONS, DEFAULT_KEEP_VERSIONS))
            auto_restore = bool(self._cfg(CONF_AUTO_RESTORE, DEFAULT_AUTO_RESTORE))
            harden = bool(self._cfg(CONF_HARDEN, DEFAULT_HARDEN))
            scan_every = int(self._cfg(CONF_SCAN_EVERY_MIN, DEFAULT_SCAN_EVERY_MIN)) * 60
            du = self._cfg(CONF_SHELLY_USER, DEFAULT_SHELLY_USER) or DEFAULT_SHELLY_USER
            dp = self._cfg(CONF_SHELLY_PASSWORD, "") or ""
            wpass = self._cfg(CONF_WIFI_PASSWORD, "") or ""

            resets, restored, hardened, offline, errors, risky = [], [], [], [], [], []
            saved = 0
            online_gen2, range_extenders = [], []
            offline_devs: dict[str, dict[str, Any]] = {}
            all_offline: dict[str, dict[str, Any]] = {}

            # Prioritize devices with no backup first so Full Check always catches them immediately
            ordered_inv = sorted(
                inv.items(),
                key=lambda kv: (
                    1 if (self.device_table.get(kv[0]) or {}).get("has_backup") else 0,
                    (kv[1].get("name") or "").lower(),
                ),
            )
            sem = asyncio.Semaphore(8)

            async def _check_one(mac: str, dev: dict[str, Any]) -> None:
                nonlocal saved
                async with sem:
                    meta = self._touch_meta_snapshot(mac, dev)
                    lifecycle = meta.get("lifecycle") or "active"
                    backup = await self.hass.async_add_executor_job(core.read_backup, self.backup_dir, mac)
                    bcount = await self.hass.async_add_executor_job(core.count_backups, self.backup_dir, mac)
                    cur: dict[str, Any] | None = None
                    last_err: Exception | None = None
                    # Retry once if the device has no backup yet to overcome transient Wi-Fi hiccups
                    attempts = 2 if backup is None else 1
                    for attempt in range(attempts):
                        try:
                            cur = await self.hass.async_add_executor_job(core.fetch_device, dev, du, dp)
                            last_err = None
                            break
                        except Exception as e:
                            last_err = e
                            if attempt + 1 < attempts:
                                await asyncio.sleep(1.5)

                    if cur is None:
                        err_msg = f"{type(last_err).__name__}: {str(last_err)[:120]}" if last_err else "unreachable"
                        if lifecycle == "active":
                            offline.append(f"{dev['name']}: {err_msg}")
                            all_offline[mac] = dev
                            self.offline_runs[mac] = self.offline_runs.get(mac, 0) + 1
                            if self.offline_runs[mac] >= 2:
                                offline_devs[mac] = dev
                        self._log_device_event(mac, "err", "offline", f"Check failed: {err_msg}")
                        self.device_table[mac] = core.build_device_row(
                            mac, dev, cur=None, backup=backup, online=False, err=err_msg, meta=meta, backup_count=bcount
                        )
                        return

                    if self.offline_runs.pop(mac, 0):
                        self._log_device_event(mac, "ok", "online", "Device back online")
                        if mac in self.notified:
                            self.notified.pop(mac, None)
                            await self._notify(
                                "Shelly back online",
                                f"{dev['name']} ({dev.get('area') or '-'}) is back on the network.",
                            )

                    if dev["gen"] != 1:
                        online_gen2.append(dev)
                        re_cfg = (
                            ((cur["config"].get("config") or {}).get("wifi") or {}).get("ap") or {}
                        ).get("range_extender") or {}
                        if re_cfg.get("enable"):
                            range_extenders.append(dev)

                    is_reset = core.payload_looks_factory(cur, backup)

                    if is_reset:
                        self.suspect[mac] = self.suspect.get(mac, 0) + 1
                        resets.append(dev["name"])
                        self._log_device_event(mac, "warn", "reset", "Factory-reset state detected")
                        self.device_table[mac] = core.build_device_row(
                            mac, dev, cur=cur, backup=backup, online=True, reset=True, meta=meta, backup_count=bcount
                        )
                        if self.suspect[mac] < 2:
                            return
                        self.suspect.pop(mac, None)
                        if (
                            auto_restore
                            and self._auto_restore_enabled(meta)
                            and backup
                            and core.payload_can_auto_restore(cur, backup)
                        ):
                            done, failed = await self.hass.async_add_executor_job(
                                core.restore_device, dev, backup, False, du, dp, wpass
                            )
                            restored.append(dev["name"])
                            self.notified.pop(mac, None)
                            self._log_device_event(
                                mac,
                                "warn" if failed else "ok",
                                "restore",
                                f"Auto-restored from {backup['saved_at']} ({len(done)} ok, {len(failed)} warnings)",
                            )
                            await self._notify(
                                "Shelly restored",
                                f"{dev['name']} ({dev.get('area') or '-'}) came back factory-reset and was "
                                f"restored from {backup['saved_at']}: {len(done)} steps ok"
                                + (f", to check: {'; '.join(failed)}" if failed else "."),
                            )
                            if failed:
                                errors.extend(f"{dev['name']}: {f}" for f in failed)
                        elif backup and self.notified.get(mac) != "reset":
                            self.notified[mac] = "reset"
                            await self._notify(
                                "Shelly factory-reset detected",
                                f"{dev['name']} appears to have lost its configuration. "
                                f"Backup from {backup['saved_at']} is ready to restore manually in Shelly Guard.",
                            )
                        return

                    self.suspect.pop(mac, None)
                    ch: list[Any] = []
                    if harden:
                        try:
                            ch = await self.hass.async_add_executor_job(core.harden_device, dev, cur, du, dp)
                            if ch:
                                hardened.append(f"{dev['name']}: {ch}")
                                self._log_device_event(mac, "info", "harden", f"Applied hardening: {ch}")
                        except Exception as e:
                            errors.append(f"{dev['name']} harden: {e}")
                            self._log_device_event(mac, "warn", "harden", f"Hardening error: {str(e)[:120]}")

                    try:
                        final = (
                            await self.hass.async_add_executor_job(core.fetch_device, dev, du, dp)
                            if ch
                            else cur
                        )
                        ev = await self._evaluate_auto_backup(mac, dev, final, backup, meta, keep)
                        if ev["saved"]:
                            saved += 1
                        if core.reset_by_input_enabled(final):
                            risky.append(dev["name"])
                        self.device_table[mac] = core.build_device_row(
                            mac,
                            dev,
                            cur=final,
                            backup=ev["effective_backup"],
                            online=True,
                            meta=meta,
                            backup_count=ev["bcount"],
                            config_changed=ev["config_changed"],
                            config_diff_count=ev["diff_count"],
                            config_diff_preview=ev["diff_preview"],
                        )
                    except Exception as e:
                        errors.append(f"{dev['name']} backup: {e}")
                        self._log_device_event(mac, "err", "backup", f"Backup write failed: {str(e)[:120]}")
                        self.device_table[mac] = core.build_device_row(
                            mac, dev, cur=cur, backup=backup, online=True, err=str(e), meta=meta, backup_count=bcount
                        )

            await asyncio.gather(*(_check_one(mac, dev) for mac, dev in ordered_inv))

            for stale in [
                m for m in list(self.device_table)
                if m not in inv and (self.metadata.get(m) or {}).get("lifecycle") not in ("faulty", "replaced")
            ]:
                self.device_table.pop(stale, None)

            re_resolved = await self._resolve_via_range_extenders(all_offline, range_extenders)
            for cmac, rinfo in re_resolved.items():
                offline_devs.pop(cmac, None)
                cname = all_offline[cmac]["name"]
                offline = [o for o in offline if not o.startswith(f"{cname}:")]
                dev_re = dict(all_offline[cmac])
                dev_re["host"] = rinfo["host"]
                dev_re["port"] = rinfo["port"]
                cmeta = self._touch_meta_snapshot(cmac, dev_re)
                try:
                    cur_re = await self.hass.async_add_executor_job(core.fetch_device, dev_re, du, dp)
                    old_bk = await self.hass.async_add_executor_job(core.read_backup, self.backup_dir, cmac)
                    if not core.payload_looks_factory(cur_re, old_bk):
                        ev_re = await self._evaluate_auto_backup(cmac, dev_re, cur_re, old_bk, cmeta, keep)
                        if ev_re["saved"]:
                            saved += 1
                        self.device_table[cmac] = core.build_device_row(
                            cmac,
                            dev_re,
                            cur=cur_re,
                            backup=ev_re["effective_backup"],
                            online=True,
                            meta=cmeta,
                            backup_count=ev_re["bcount"],
                            config_changed=ev_re["config_changed"],
                            config_diff_count=ev_re["diff_count"],
                            config_diff_preview=ev_re["diff_preview"],
                        )
                    else:
                        bcount_re = await self.hass.async_add_executor_job(core.count_backups, self.backup_dir, cmac)
                        self.device_table[cmac] = core.build_device_row(
                            cmac, dev_re, cur=cur_re, backup=old_bk, online=True, reset=True, meta=cmeta, backup_count=bcount_re
                        )
                except Exception:
                    if cmac in self.device_table:
                        self.device_table[cmac]["host"] = rinfo["host"]
                        self.device_table[cmac]["port"] = rinfo["port"]
                        self.device_table[cmac]["online"] = True
                        self.device_table[cmac]["error"] = ""

            if offline_devs and time.time() - self.last_scan_ts >= scan_every:
                await self._scan_for_reset_aps(offline_devs, online_gen2)
                self.last_scan_ts = time.time()

            await self.async_detect_new_devices(inv=inv, notify=True)
            await self._save_metadata()

            self.status.update(
                reset_detected=resets,
                restored=restored,
                hardened=hardened,
                offline=offline,
                range_extender_resolved=re_resolved,
                backed_up=saved,
                reset_by_switch_still_on=risky,
                errors=errors[-20:],
                last_check=datetime.datetime.now().isoformat(timespec="seconds"),
            )
            self._publish()

    async def async_check_device(self, mac: str) -> dict[str, Any]:
        m = core.norm_mac(mac or "")
        if not m:
            _LOGGER.error("[shelly_guard] check_device: invalid mac=%s", mac)
            return {"ok": False, "error": f"invalid mac: {mac}"}
        inv = self.shelly_inventory()
        dev = inv.get(m)
        if not dev:
            _LOGGER.error("[shelly_guard] check_device: mac %s not found in HA Shelly inventory", m)
            return {"ok": False, "error": f"device {m} not found in Home Assistant"}
        keep = int(self._cfg(CONF_KEEP_VERSIONS, DEFAULT_KEEP_VERSIONS))
        harden = bool(self._cfg(CONF_HARDEN, DEFAULT_HARDEN))
        du = self._cfg(CONF_SHELLY_USER, DEFAULT_SHELLY_USER) or DEFAULT_SHELLY_USER
        dp = self._cfg(CONF_SHELLY_PASSWORD, "") or ""
        meta = self._touch_meta_snapshot(m, dev)
        backup = await self.hass.async_add_executor_job(core.read_backup, self.backup_dir, m)
        bcount = await self.hass.async_add_executor_job(core.count_backups, self.backup_dir, m)

        cur, dev, err_msg = await self._fetch_single_with_re(m, dev, inv, du, dp)
        if cur is None:
            self._log_device_event(m, "err", "offline", f"Single check failed: {err_msg}")
            await self._save_metadata()
            self.device_table[m] = core.build_device_row(
                m, dev, cur=None, backup=backup, online=False, err=err_msg, meta=meta, backup_count=bcount
            )
            self._publish()
            return {"ok": False, "mac": m, "name": dev["name"], "error": err_msg}

        meta = self._touch_meta_snapshot(m, dev)

        # Protect existing backup if device appears factory-reset
        if core.payload_looks_factory(cur, backup):
            self.device_table[m] = core.build_device_row(
                m, dev, cur=cur, backup=backup, online=True, reset=True, meta=meta, backup_count=bcount
            )
            self.status["last_device_check"] = f"{dev['name']} (RESET!) @ {datetime.datetime.now().strftime('%H:%M:%S')}"
            await self._save_metadata()
            self._publish()
            return {
                "ok": True,
                "mac": m,
                "name": dev["name"],
                "reset_detected": True,
                "backup_preserved": (backup or {}).get("saved_at") or "",
            }

        if harden:
            try:
                ch = await self.hass.async_add_executor_job(core.harden_device, dev, cur, du, dp)
                if ch:
                    cur = await self.hass.async_add_executor_job(core.fetch_device, dev, du, dp)
            except Exception as e:
                _LOGGER.warning("[shelly_guard] single harden %s: %s", dev["name"], e)

        ev = await self._evaluate_auto_backup(m, dev, cur, backup, meta, keep)
        changed = ev["changed"]
        bcount = ev["bcount"]
        if ev["saved"]:
            try:
                idx_entry = {k: dev.get(k) for k in ("name", "area", "model", "host", "port", "gen")}
                idx_entry["saved_at"] = cur.get("saved_at")
                idx_entry["digest"] = cur.get("digest")
                await self.hass.async_add_executor_job(core.update_index_entry, self.backup_dir, m, idx_entry)
            except Exception as e:
                _LOGGER.warning("[shelly_guard] single index update %s: %s", dev["name"], e)
        if ev["reason"] in ("unchanged", "initial", "auto_updated", "fw_upgrade"):
            self._log_device_event(
                m,
                "ok",
                "check",
                f"Check ok — backup {'updated' if changed else 'verified'} (#{(cur.get('digest') or '')[:8]})",
            )
        self.device_table[m] = core.build_device_row(
            m,
            dev,
            cur=cur,
            backup=ev["effective_backup"],
            online=True,
            meta=meta,
            backup_count=bcount,
            config_changed=ev["config_changed"],
            config_diff_count=ev["diff_count"],
            config_diff_preview=ev["diff_preview"],
        )
        self.status["offline"] = [o for o in self.status.get("offline", []) if not o.startswith(f"{dev['name']}:")]
        self.status["last_device_check"] = f"{dev['name']} @ {datetime.datetime.now().strftime('%H:%M:%S')}"
        await self._save_metadata()
        self._publish()
        return {
            "ok": True,
            "mac": m,
            "name": dev["name"],
            "changed": changed,
            "config_changed": ev["config_changed"],
            "diff_count": ev["diff_count"],
            "reason": ev["reason"],
            "digest": (ev["effective_backup"] or cur).get("digest") or "",
            "saved_at": (ev["effective_backup"] or cur).get("saved_at") or "",
            "backup_count": bcount,
        }

    async def async_backup_device(self, mac: str, force: bool = False) -> dict[str, Any]:
        """Immediately fetch and save a single Shelly's configuration to backup."""
        m = core.norm_mac(mac or "")
        if not m:
            return {"ok": False, "error": f"invalid mac: {mac}"}
        inv = self.shelly_inventory()
        dev = inv.get(m)
        if not dev:
            return {"ok": False, "error": f"device {m} not found in Home Assistant"}
        keep = int(self._cfg(CONF_KEEP_VERSIONS, DEFAULT_KEEP_VERSIONS))
        du = self._cfg(CONF_SHELLY_USER, DEFAULT_SHELLY_USER) or DEFAULT_SHELLY_USER
        dp = self._cfg(CONF_SHELLY_PASSWORD, "") or ""
        meta = self._touch_meta_snapshot(m, dev)
        backup = await self.hass.async_add_executor_job(core.read_backup, self.backup_dir, m)
        bcount = await self.hass.async_add_executor_job(core.count_backups, self.backup_dir, m)

        cur, dev, err_msg = await self._fetch_single_with_re(m, dev, inv, du, dp)
        if cur is None:
            self._log_device_event(m, "err", "offline", f"Single check failed: {err_msg}")
            await self._save_metadata()
            self.device_table[m] = core.build_device_row(
                m, dev, cur=None, backup=backup, online=False, err=err_msg, meta=meta, backup_count=bcount
            )
            self._publish()
            return {"ok": False, "mac": m, "name": dev["name"], "error": err_msg}

        meta = self._touch_meta_snapshot(m, dev)
        if not force and core.payload_looks_factory(cur, backup):
            self.device_table[m] = core.build_device_row(
                m, dev, cur=cur, backup=backup, online=True, reset=True, meta=meta, backup_count=bcount
            )
            self._publish()
            return {
                "ok": False,
                "mac": m,
                "name": dev["name"],
                "reset_detected": True,
                "backup_preserved": (backup or {}).get("saved_at") or "",
                "error": "Device appears factory-reset; existing backup preserved.",
            }

        bk_enabled, _ = self._backup_flags(meta)
        if not bk_enabled and not force:
            return {
                "ok": False,
                "mac": m,
                "name": dev["name"],
                "backup_disabled": True,
                "error": "Backups are disabled for this device. Enable backups in device settings first.",
            }

        self.live_configs[m] = cur
        try:
            changed = await self.hass.async_add_executor_job(core.write_backup, self.backup_dir, m, cur, keep, True)
            idx_entry = {k: dev.get(k) for k in ("name", "area", "model", "host", "port", "gen")}
            idx_entry["saved_at"] = cur.get("saved_at")
            idx_entry["digest"] = cur.get("digest")
            await self.hass.async_add_executor_job(core.update_index_entry, self.backup_dir, m, idx_entry)
            bcount = await self.hass.async_add_executor_job(core.count_backups, self.backup_dir, m)
        except Exception as e:
            _LOGGER.error("[shelly_guard] backup_device %s: %s", dev["name"], e)
            return {"ok": False, "mac": m, "name": dev["name"], "error": str(e)}

        now_iso = datetime.datetime.now().isoformat(timespec="seconds")
        self._log_device_event(
            m,
            "ok",
            "backup",
            f"Manual backup saved (#{(cur.get('digest') or '')[:8]})",
        )
        self.device_table[m] = core.build_device_row(
            m,
            dev,
            cur=cur,
            backup=cur,
            online=True,
            meta=meta,
            backup_count=bcount,
            config_changed=False,
            config_diff_count=0,
            config_diff_preview=[],
        )
        self.status["offline"] = [o for o in self.status.get("offline", []) if not o.startswith(f"{dev['name']}:")]
        self.status["last_backup"] = now_iso
        self.status["last_device_backup"] = f"{dev['name']} @ {datetime.datetime.now().strftime('%H:%M:%S')}"
        await self._save_metadata()
        self._publish()
        return {
            "ok": True,
            "mac": m,
            "name": dev["name"],
            "changed": changed,
            "digest": cur.get("digest") or "",
            "saved_at": cur.get("saved_at") or "",
            "backup_count": bcount,
        }

    async def async_get_device_backups(self, mac: str) -> dict[str, Any]:
        m = core.norm_mac(mac or "")
        if not m:
            return {"ok": False, "error": "invalid mac", "backups": []}
        items = await self.hass.async_add_executor_job(core.list_backups, self.backup_dir, m)
        return {"ok": True, "mac": m, "backups": items}

    async def async_set_backup_flags(
        self,
        mac: str,
        backup_enabled: bool | None = None,
        auto_backup_on_change: bool | None = None,
        auto_restore_enabled: bool | None = None,
    ) -> dict[str, Any]:
        m = core.norm_mac(mac or "")
        if not m:
            return {"ok": False, "error": "invalid mac"}
        meta = self.metadata.setdefault(m, {"lifecycle": "active", "known": True})
        if backup_enabled is not None:
            meta["backup_enabled"] = bool(backup_enabled)
        if auto_backup_on_change is not None:
            meta["auto_backup_on_change"] = bool(auto_backup_on_change)
        if auto_restore_enabled is not None:
            meta["auto_restore_enabled"] = bool(auto_restore_enabled)
        bk_en, auto_ch = self._backup_flags(meta)
        auto_rst = self._auto_restore_enabled(meta)
        await self._save_metadata()
        if m in self.device_table:
            self.device_table[m]["backup_enabled"] = bk_en
            self.device_table[m]["auto_backup_on_change"] = auto_ch
            self.device_table[m]["auto_restore_enabled"] = auto_rst
        self._publish()
        return {
            "ok": True,
            "mac": m,
            "backup_enabled": bk_en,
            "auto_backup_on_change": auto_ch,
            "auto_restore_enabled": auto_rst,
        }

    async def async_set_keep_versions(self, keep_versions: Any) -> dict[str, Any]:
        """Update max backup snapshots kept per device in Shelly Guard's own options."""
        try:
            val = int(keep_versions)
        except (TypeError, ValueError):
            return {"ok": False, "error": "keep_versions must be an integer between 1 and 100"}
        if val < 1 or val > 100:
            return {"ok": False, "error": "keep_versions must be between 1 and 100"}
        new_opts = dict(self.entry.options)
        new_opts[CONF_KEEP_VERSIONS] = val
        self.hass.config_entries.async_update_entry(self.entry, options=new_opts)
        self._publish()
        return {"ok": True, "keep_versions": val}

    async def async_compare_backups(
        self,
        mac: str,
        left: str = "latest.json",
        right: str = "__live__",
    ) -> dict[str, Any]:
        """Compare configurable fields between two snapshots or between a snapshot and live device config."""
        m = core.norm_mac(mac or "")
        if not m:
            return {"ok": False, "error": "invalid mac"}

        async def _load_side(spec: str) -> tuple[dict[str, Any] | None, dict[str, Any], str]:
            s = str(spec or "").strip() or "latest.json"
            if s == "__live__":
                inv = self.shelly_inventory()
                dev = inv.get(m)
                if not dev:
                    cached = self.live_configs.get(m)
                    if cached:
                        return (
                            cached,
                            {"id": "__live__", "saved_at": cached.get("saved_at") or "", "fw": core.short_fw(cached.get("fw")), "trigger": "live"},
                            "",
                        )
                    return None, {"id": "__live__"}, f"device {m} not found in Home Assistant"
                du = self._cfg(CONF_SHELLY_USER, DEFAULT_SHELLY_USER) or DEFAULT_SHELLY_USER
                dp = self._cfg(CONF_SHELLY_PASSWORD, "") or ""
                cur, _dev2, err = await self._fetch_single_with_re(m, dev, inv, du, dp)
                if cur is not None:
                    self.live_configs[m] = cur
                    return (
                        cur,
                        {"id": "__live__", "saved_at": cur.get("saved_at") or "", "fw": core.short_fw(cur.get("fw")), "trigger": "live"},
                        "",
                    )
                cached = self.live_configs.get(m)
                if cached:
                    return (
                        cached,
                        {"id": "__live__", "saved_at": cached.get("saved_at") or "", "fw": core.short_fw(cached.get("fw")), "trigger": "live"},
                        "",
                    )
                return None, {"id": "__live__"}, f"device unreachable ({err})"

            bk = await self.hass.async_add_executor_job(core.read_backup, self.backup_dir, m, s)
            if not bk:
                return None, {"id": s}, f"backup '{s}' not found"
            return (
                bk,
                {
                    "id": s,
                    "saved_at": bk.get("saved_at") or "",
                    "fw": core.short_fw(bk.get("fw")),
                    "digest": bk.get("digest") or "",
                    "trigger": str(bk.get("trigger") or ("manual" if "_manual." in s else "auto")),
                },
                "",
            )

        left_p, left_meta, left_err = await _load_side(left)
        if left_err:
            return {"ok": False, "error": left_err}
        right_p, right_meta, right_err = await _load_side(right)
        if right_err:
            return {"ok": False, "error": right_err}

        rows = core.diff_payloads(left_p, right_p)
        changed_count = sum(1 for r in rows if r["changed"])
        return {
            "ok": True,
            "mac": m,
            "left_meta": left_meta,
            "right_meta": right_meta,
            "rows": rows,
            "changed_count": changed_count,
            "total_count": len(rows),
        }

    async def async_batch_backup(self, macs: list[str], force: bool = False) -> dict[str, Any]:
        """Run manual backup on multiple selected devices."""
        results: list[dict[str, Any]] = []
        ok_count = 0
        fail_count = 0
        for raw_mac in macs or []:
            res = await self.async_backup_device(str(raw_mac), force=force)
            results.append(res)
            if res.get("ok"):
                ok_count += 1
            else:
                fail_count += 1
        return {"ok": fail_count == 0, "ok_count": ok_count, "fail_count": fail_count, "results": results}

    async def async_batch_restore(self, macs: list[str], dry_run: bool = False) -> dict[str, Any]:
        """Run restore from latest backup on selected devices that have auto_restore_enabled=True."""
        results: list[dict[str, Any]] = []
        ok_count = 0
        fail_count = 0
        skipped_count = 0
        for raw_mac in macs or []:
            m = core.norm_mac(str(raw_mac))
            meta = self.metadata.get(m or "") or {}
            if not m or not self._auto_restore_enabled(meta):
                skipped_count += 1
                results.append(
                    {
                        "ok": False,
                        "skipped": True,
                        "mac": m or str(raw_mac),
                        "error": "Auto-restore is disabled for this device; use the individual Restore button in the device's backup list.",
                    }
                )
                continue
            res = await self.async_restore(m, dry_run=dry_run)
            results.append(res)
            if res.get("ok") and not res.get("failed"):
                ok_count += 1
            else:
                fail_count += 1
        return {
            "ok": fail_count == 0 and skipped_count == 0,
            "ok_count": ok_count,
            "fail_count": fail_count,
            "skipped_count": skipped_count,
            "results": results,
        }

    async def async_set_metadata(
        self,
        mac: str,
        purchase_date: str | None = None,
        warranty_months: int | None = None,
        vendor: str | None = None,
        invoice_number: str | None = None,
        notes: str | None = None,
    ) -> None:
        m = core.norm_mac(mac or "")
        if not m:
            return
        meta = self.metadata.setdefault(m, {"lifecycle": "active", "known": True})
        self._apply_meta_fields(meta, purchase_date, warranty_months, vendor, invoice_number, notes)
        await self._save_metadata()
        if m in self.device_table:
            w = core.compute_warranty(meta)
            self.device_table[m].update(
                vendor=meta.get("vendor") or "",
                invoice_number=meta.get("invoice_number") or "",
                notes=meta.get("notes") or "",
                **w,
            )
        self._publish()

    async def async_set_lifecycle(self, mac: str, lifecycle: str, reason: str = "") -> None:
        m = core.norm_mac(mac or "")
        if not m or lifecycle not in ("active", "faulty", "replaced"):
            return
        meta = self.metadata.setdefault(m, {"known": True})
        meta["lifecycle"] = lifecycle
        meta["known"] = True
        meta["pending_new"] = False
        self.pending_new_devices.pop(m, None)
        today = datetime.date.today().isoformat()
        if lifecycle == "faulty":
            meta["faulty_at"] = today
            meta["faulty_reason"] = str(reason or "").strip()
            self.offline_runs.pop(m, None)
            self.notified.pop(m, None)
        elif lifecycle == "active":
            meta["faulty_at"] = ""
            meta["faulty_reason"] = ""
        elif lifecycle == "replaced":
            meta["replaced_at"] = today
        await self._save_metadata()
        if m in self.device_table:
            self.device_table[m]["lifecycle"] = lifecycle
            self.device_table[m]["faulty_at"] = meta.get("faulty_at") or ""
            self.device_table[m]["faulty_reason"] = meta.get("faulty_reason") or ""
            self.device_table[m]["replaced_at"] = meta.get("replaced_at") or ""
        self._publish()

    async def async_confirm_new_device(
        self,
        mac: str,
        purchase_date: str | None = None,
        warranty_months: int | None = None,
        vendor: str | None = None,
        invoice_number: str | None = None,
        notes: str | None = None,
    ) -> dict[str, Any]:
        m = core.norm_mac(mac or "")
        if not m:
            return {"ok": False, "error": "invalid mac"}
        meta = self.metadata.setdefault(m, {"lifecycle": "active"})
        meta["known"] = True
        meta["pending_new"] = False
        meta["lifecycle"] = "active"
        self._apply_meta_fields(meta, purchase_date, warranty_months, vendor, invoice_number, notes)
        self.pending_new_devices.pop(m, None)
        await self._save_metadata()
        if m in self.device_table:
            w = core.compute_warranty(meta)
            self.device_table[m].update(
                vendor=meta.get("vendor") or "",
                invoice_number=meta.get("invoice_number") or "",
                notes=meta.get("notes") or "",
                **w,
            )
        chk = await self.async_check_device(m)
        self._publish()
        return {"ok": True, "mac": m, "check": chk}

    async def async_replace_device(
        self,
        old_mac: str,
        new_mac: str,
        purchase_date: str | None = None,
        warranty_months: int | None = None,
        vendor: str | None = None,
        invoice_number: str | None = None,
        notes: str | None = None,
    ) -> dict[str, Any]:
        om = core.norm_mac(old_mac or "")
        nm = core.norm_mac(new_mac or "")
        if not om or not nm or om == nm:
            return {"ok": False, "error": "invalid old_mac/new_mac"}
        res = await self.async_restore(mac=nm, dry_run=False, backup_mac=om)
        if res.get("error"):
            await self._notify("Erro na substituição Shelly", f"{om} → {nm}: {res['error']}")
            return res
        today = datetime.date.today().isoformat()
        old_meta = self.metadata.setdefault(om, {})
        old_meta["lifecycle"] = "replaced"
        old_meta["replaced_by"] = nm
        old_meta["replaced_at"] = today
        old_meta["known"] = True
        old_meta["pending_new"] = False

        new_meta = self.metadata.setdefault(nm, {})
        new_meta["lifecycle"] = "active"
        new_meta["known"] = True
        new_meta["pending_new"] = False
        new_meta["replaces"] = om
        self._apply_meta_fields(new_meta, purchase_date, warranty_months, vendor, invoice_number, notes)
        self.pending_new_devices.pop(nm, None)
        await self._save_metadata()

        if om in self.device_table:
            self.device_table[om]["lifecycle"] = "replaced"
            self.device_table[om]["replaced_by"] = nm
            self.device_table[om]["replaced_at"] = today

        await self.async_check_device(nm)
        old_name = (self.device_table.get(om) or {}).get("name") or old_meta.get("last_name") or om
        done = res.get("done") or []
        failed = res.get("failed") or []
        await self._notify(
            "Shelly substituído com sucesso",
            f"Backup de {old_name} ({om}) restaurado em {nm}: {len(done)} passos ok"
            + (f", avisos: {'; '.join(failed)}" if failed else "."),
        )
        return res

    async def async_backup_all(self) -> None:
        inv = self.shelly_inventory()
        keep = int(self._cfg(CONF_KEEP_VERSIONS, DEFAULT_KEEP_VERSIONS))
        du = self._cfg(CONF_SHELLY_USER, DEFAULT_SHELLY_USER) or DEFAULT_SHELLY_USER
        dp = self._cfg(CONF_SHELLY_PASSWORD, "") or ""
        offline: list[str] = []
        index: dict[str, Any] = {}
        changed = 0
        for mac, dev in inv.items():
            meta = self._touch_meta_snapshot(mac, dev)
            old_bk = await self.hass.async_add_executor_job(core.read_backup, self.backup_dir, mac)
            try:
                payload = await self.hass.async_add_executor_job(core.fetch_device, dev, du, dp)
                if core.payload_looks_factory(payload, old_bk):
                    bcount = await self.hass.async_add_executor_job(core.count_backups, self.backup_dir, mac)
                    self.device_table[mac] = core.build_device_row(
                        mac, dev, cur=payload, backup=old_bk, online=True, reset=True, meta=meta, backup_count=bcount
                    )
                    continue
                ev = await self._evaluate_auto_backup(mac, dev, payload, old_bk, meta, keep)
                if ev["changed"]:
                    changed += 1
                eff_bk = ev["effective_backup"]
                if eff_bk:
                    index[mac] = {k: dev[k] for k in ("name", "area", "model", "host", "port", "gen")}
                    index[mac]["saved_at"] = eff_bk.get("saved_at")
                    index[mac]["digest"] = eff_bk.get("digest") or ""
                self.device_table[mac] = core.build_device_row(
                    mac,
                    dev,
                    cur=payload,
                    backup=eff_bk,
                    online=True,
                    meta=meta,
                    backup_count=ev["bcount"],
                    config_changed=ev["config_changed"],
                    config_diff_count=ev["diff_count"],
                    config_diff_preview=ev["diff_preview"],
                )
            except Exception as e:
                offline.append(dev["name"])
                _LOGGER.info("[shelly_guard] backup %s (%s): %s", dev["name"], dev["host"], e)
        await self.hass.async_add_executor_job(core.write_index, self.backup_dir, index)
        await self._save_metadata()
        self.status.update(
            devices=len(inv),
            offline=offline,
            last_backup=datetime.datetime.now().isoformat(timespec="seconds"),
        )
        self._publish()
        _LOGGER.info("[shelly_guard] backup done: %d ok, %d changed, %d offline", len(index), changed, len(offline))

    async def async_restore(
        self,
        mac: str,
        host: str | None = None,
        dry_run: bool = True,
        backup_mac: str | None = None,
        version: str | None = None,
    ) -> dict[str, Any]:
        m = core.norm_mac(mac or "")
        if not m:
            return {"ok": False, "error": "invalid mac"}
        inv = self.shelly_inventory()
        meta = self.metadata.get(m) or {}
        fallback_dev = {
            "mac": m,
            "host": meta.get("last_host") or "",
            "port": int(meta.get("last_port") or 80),
            "gen": meta.get("last_gen"),
            "name": meta.get("last_name") or m,
            "area": meta.get("last_area"),
            "model": meta.get("last_model"),
        }
        dev = dict(inv.get(m) or fallback_dev)
        if host and str(host).strip():
            h_clean = str(host).strip()
            if ":" in h_clean:
                hp, pp = h_clean.rsplit(":", 1)
                dev["host"] = hp
                if pp.isdigit():
                    dev["port"] = int(pp)
            else:
                dev["host"] = h_clean
        if not dev.get("host"):
            return {"ok": False, "error": f"no host known for {m}; specify host IP"}

        bmac = core.norm_mac(backup_mac) if backup_mac else m
        backup = await self.hass.async_add_executor_job(core.read_backup, self.backup_dir, bmac or m, version)
        if not backup:
            _LOGGER.error("[shelly_guard] no backup for %s (version=%s)", bmac or m, version)
            return {"ok": False, "error": f"no backup found for {bmac or m}"}

        # Pre-flight check: if the backup sets a static IP different from the device's current IP,
        # verify that the target static IP is free on the local network before restoring.
        ip_conflict_msg: str | None = None
        target_static_ip = core.backup_static_ip(backup)
        current_host_ip = str(dev.get("host") or "").strip()
        if target_static_ip and target_static_ip != current_host_ip:
            ha_holder = next(
                (
                    d
                    for omac, d in inv.items()
                    if omac != m
                    and str(d.get("host") or "").strip() == target_static_ip
                    and int(d.get("port") or 80) == 80
                ),
                None,
            )
            in_use, detail = await self.hass.async_add_executor_job(
                core.check_ip_in_use, target_static_ip, m
            )
            other_active_ha = bool(
                ha_holder
                and ha_holder.get("mac") != bmac
                and ((self.metadata.get(ha_holder["mac"]) or {}).get("lifecycle") or "active") == "active"
            )
            if in_use or other_active_ha:
                who = detail
                if ha_holder:
                    ha_desc = f"HA Shelly '{ha_holder.get('name')}' ({ha_holder.get('mac')})"
                    who = f"{ha_desc}; {detail}" if detail else ha_desc
                ip_conflict_msg = (
                    f"IP conflict: static IP {target_static_ip} in backup is already in use on the local network ({who}). "
                    f"Free or reassign {target_static_ip} first before running a restore that changes the IP."
                )
                if not dry_run:
                    _LOGGER.warning("[shelly_guard] restore aborted for %s: %s", dev.get("name") or m, ip_conflict_msg)
                    self._log_device_event(m, "warn", "restore", ip_conflict_msg)
                    await self._save_metadata()
                    return {
                        "ok": False,
                        "dry_run": False,
                        "mac": m,
                        "name": dev.get("name") or m,
                        "backup_mac": bmac or m,
                        "version": version or "latest.json",
                        "ip_conflict": target_static_ip,
                        "error": ip_conflict_msg,
                        "done": [],
                        "failed": [ip_conflict_msg],
                    }

        du = self._cfg(CONF_SHELLY_USER, DEFAULT_SHELLY_USER) or DEFAULT_SHELLY_USER
        dp = self._cfg(CONF_SHELLY_PASSWORD, "") or ""
        wpass = self._cfg(CONF_WIFI_PASSWORD, "") or ""
        done, failed = await self.hass.async_add_executor_job(
            core.restore_device, dev, backup, dry_run, du, dp, wpass
        )
        if ip_conflict_msg:
            failed.insert(0, ip_conflict_msg)
        _LOGGER.warning(
            "[shelly_guard] restore %s (ver=%s) dry_run=%s: %d ok, %d issues",
            dev["name"],
            version or "latest",
            dry_run,
            len(done),
            len(failed),
        )
        if not dry_run and m in inv:
            try:
                cur = await self.hass.async_add_executor_job(core.fetch_device, dev, du, dp)
                bcount = await self.hass.async_add_executor_job(core.count_backups, self.backup_dir, m)
                self.device_table[m] = core.build_device_row(
                    m, dev, cur=cur, backup=backup, online=True, meta=meta, backup_count=bcount
                )
                self._publish()
            except Exception:
                pass
        return {
            "ok": True,
            "dry_run": dry_run,
            "mac": m,
            "name": dev.get("name") or m,
            "backup_mac": bmac or m,
            "version": version or "latest.json",
            "backup_saved_at": backup.get("saved_at") or "",
            "backup_digest": backup.get("digest") or "",
            "done": done,
            "failed": failed,
        }

    async def async_scan_now(self) -> None:
        inv = self.shelly_inventory()
        du = self._cfg(CONF_SHELLY_USER, DEFAULT_SHELLY_USER) or DEFAULT_SHELLY_USER
        dp = self._cfg(CONF_SHELLY_PASSWORD, "") or ""
        offline_devs: dict[str, dict[str, Any]] = {}
        online_gen2: list[dict[str, Any]] = []
        for mac, dev in inv.items():
            u = dev.get("user") or du
            p = dev.get("password") or dp
            addr = core.dev_addr(dev)
            try:
                if dev["gen"] == 1:
                    await self.hass.async_add_executor_job(core.gen1_get, addr, "/shelly", None, 4, u, p)
                else:
                    await self.hass.async_add_executor_job(core.rpc, addr, "Shelly.GetDeviceInfo", None, 4, u, p)
                    online_gen2.append(dev)
            except Exception:
                offline_devs[mac] = dev
        resolved = await self._resolve_via_range_extenders(offline_devs, online_gen2)
        for cmac in resolved:
            offline_devs.pop(cmac, None)
        await self._scan_for_reset_aps(offline_devs, online_gen2)
        self.last_scan_ts = time.time()
        self._publish()

    async def async_audit(self, fix: bool = False) -> None:
        du = self._cfg(CONF_SHELLY_USER, DEFAULT_SHELLY_USER) or DEFAULT_SHELLY_USER
        dp = self._cfg(CONF_SHELLY_PASSWORD, "") or ""
        report: list[str] = []
        for dev in self.shelly_inventory().values():
            if dev["gen"] == 1:
                continue
            u = dev.get("user") or du
            p = dev.get("password") or dp
            addr = core.dev_addr(dev)
            try:
                scripts = (await self.hass.async_add_executor_job(core.rpc, addr, "Script.List", None, 8, u, p) or {}).get("scripts", [])
                hooks = (await self.hass.async_add_executor_job(core.rpc, addr, "Webhook.List", None, 8, u, p) or {}).get("hooks", [])
            except Exception:
                continue
            seen: dict[Any, int] = {}
            for sc in scripts:
                key = sc.get("name")
                if key in seen:
                    report.append(f"{dev['name']}: duplicate script '{key}' id={sc['id']}")
                    if fix:
                        try:
                            await self.hass.async_add_executor_job(core.rpc, addr, "Script.Stop", {"id": sc["id"]}, 8, u, p)
                        except Exception:
                            pass
                        await self.hass.async_add_executor_job(core.rpc, addr, "Script.Delete", {"id": sc["id"]}, 8, u, p)
                else:
                    seen[key] = sc["id"]
            seen = {}
            for h in hooks:
                key = (h.get("name"), h.get("event"), h.get("cid"), tuple(h.get("urls") or []))
                if key in seen:
                    report.append(f"{dev['name']}: duplicate webhook {key[0]}/{key[1]} id={h['id']}")
                    if fix:
                        await self.hass.async_add_executor_job(core.rpc, addr, "Webhook.Delete", {"id": h["id"]}, 8, u, p)
                else:
                    seen[key] = h["id"]
        self.status["audit"] = report or ["no duplicates"]
        self._publish()

    async def async_router_dhcp(self, apply: bool = False) -> None:
        base = str(self._cfg(CONF_ASUS_ROUTER_URL, "") or "").strip().rstrip("/")
        user = str(self._cfg(CONF_ASUS_ROUTER_USER, "") or "").strip()
        pw = str(self._cfg(CONF_ASUS_ROUTER_PASSWORD, "") or "")
        if not (base and user and pw):
            _LOGGER.error("[shelly_guard] ASUS router URL/username/password not configured in Shelly Guard options")
            self.status["router_dhcp"] = {"error": "ASUS router credentials not configured in Shelly Guard options"}
            self._publish()
            return
        cur = await self.hass.async_add_executor_job(core.asus_dhcp, base, user, pw)
        if cur.get("error"):
            self.status["router_dhcp"] = {"error": cur["error"], "base": base}
            self._publish()
            return
        existing = core.parse_staticlist(cur.get("dhcp_staticlist"))
        template = existing[0]["rest"] if existing else ["", "__NAME__"]
        template = ["__NAME__" if i == len(template) - 1 else "" for i in range(len(template))] or ["", "__NAME__"]
        wanted: dict[str, tuple[str, str]] = {}
        for mac, dev in self.shelly_inventory().items():
            if int(dev.get("port") or 80) != 80:
                continue
            if "Pro" in str(dev.get("model") or ""):
                mac = "%012X" % (int(mac, 16) + 3)
            wanted[":".join(mac[i : i + 2] for i in range(0, 12, 2))] = (dev["host"], dev["name"])
        to_add, conflicts, already = core.plan_reservations(existing, wanted, template)
        raw = cur.get("dhcp_staticlist") or ""
        sane = ("&#" not in raw) and (len(existing) == raw.count("<")) and all(
            len(e["mac"]) == 17 and e["ip"].count(".") == 3 for e in existing
        )
        report: dict[str, Any] = {
            "router": f"{cur.get('productid')} {cur.get('firmver')}.{cur.get('buildno')}",
            "existing_count": len(existing),
            "already_ok": already,
            "to_add": [f"{a['name']} {a['mac']} {a['ip']}" for a in to_add],
            "conflicts": conflicts,
            "parse_ok": sane,
            "applied": False,
        }
        if apply and to_add and sane:
            new_raw = core.build_staticlist(existing + to_add)
            res = await self.hass.async_add_executor_job(core.asus_dhcp, base, user, pw, new_raw)
            after = core.parse_staticlist(res.get("after"))
            report["applied"] = True
            report["count_after"] = len(after)
        self.status["router_dhcp"] = report
        self._publish()

    async def async_sync_netalertx(self) -> None:
        url = str(self._cfg(CONF_NETALERTX_URL, "") or "").strip()
        tok = str(self._cfg(CONF_NETALERTX_TOKEN, "") or "").strip()
        if not (url and tok):
            _LOGGER.error("[shelly_guard] NetAlertX URL/token not configured")
            return
        ok, missing = 0, []
        for mac, dev in self.shelly_inventory().items():
            cm = core.colon_mac(mac) or ""
            code, txt = await self.hass.async_add_executor_job(core.nax_update, url, tok, cm, "devName", dev["name"])
            if code == 200 and "false" not in txt.lower():
                ok += 1
                await self.hass.async_add_executor_job(core.nax_update, url, tok, cm, "devVendor", "Shelly")
                if dev.get("area"):
                    await self.hass.async_add_executor_job(core.nax_update, url, tok, cm, "devLocation", dev["area"])
            else:
                missing.append(f"{dev['name']} {cm} [{code}]")
        self.status["netalertx"] = {"renamed": ok, "failed": missing}
        self._publish()

    async def async_start_global_setting(
        self,
        setting: str,
        value: Any,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Validate and launch a global setting job in the background (avoids HTTP timeouts)."""
        try:
            key, norm_val = core.validate_global_setting(setting, value)
        except ValueError as err:
            return {"ok": False, "error": str(err)}

        if self._lock.locked() or (self.global_job and self.global_job.get("running")):
            return {
                "ok": False,
                "error": "Another Shelly Guard operation is running; please wait a moment and try again.",
            }

        job_id = f"{key}_{int(time.time() * 1000)}"
        inv = self.shelly_inventory()
        total = sum(
            1
            for mac in inv
            if ((self.metadata.get(mac) or {}).get("lifecycle") or "active") not in ("faulty", "replaced")
        )
        self.global_job = {
            "ok": True,
            "job_id": job_id,
            "running": True,
            "setting": key,
            "value": norm_val,
            "dry_run": bool(dry_run),
            "total": total,
            "done": 0,
            "updated": [],
            "already_ok": [],
            "skipped": [],
            "failed": [],
            "started_at": datetime.datetime.now().isoformat(timespec="seconds"),
            "finished_at": None,
            "error": None,
        }
        self._publish()
        self.hass.async_create_task(self.async_apply_global_setting(key, norm_val, dry_run=bool(dry_run), job_id=job_id))
        return {"ok": True, "started": True, "job_id": job_id, "global_job": self.global_job}

    async def async_apply_global_setting(
        self,
        setting: str,
        value: Any,
        dry_run: bool = False,
        job_id: str | None = None,
    ) -> dict[str, Any]:
        """Apply a single global setting across all active reachable Shelly devices."""
        try:
            key, norm_val = core.validate_global_setting(setting, value)
        except ValueError as err:
            return {"ok": False, "error": str(err)}

        if self._lock.locked():
            err_msg = "Another Shelly Guard operation is running; please wait a moment and try again."
            if self.global_job and self.global_job.get("job_id") == job_id:
                self.global_job["running"] = False
                self.global_job["ok"] = False
                self.global_job["error"] = err_msg
                self.global_job["finished_at"] = datetime.datetime.now().isoformat(timespec="seconds")
                self._publish()
            return {"ok": False, "error": err_msg}

        async with self._lock:
            inv = self.shelly_inventory()
            keep = int(self._cfg(CONF_KEEP_VERSIONS, DEFAULT_KEEP_VERSIONS))
            du = self._cfg(CONF_SHELLY_USER, DEFAULT_SHELLY_USER) or DEFAULT_SHELLY_USER
            dp = self._cfg(CONF_SHELLY_PASSWORD, "") or ""

            targets: list[tuple[str, dict[str, Any]]] = []
            for mac, dev in sorted(inv.items(), key=lambda kv: (kv[1].get("name") or "").lower()):
                lifecycle = (self.metadata.get(mac) or {}).get("lifecycle") or "active"
                if lifecycle in ("faulty", "replaced"):
                    continue
                targets.append((mac, dev))

            updated: list[dict[str, Any]] = []
            already_ok: list[dict[str, Any]] = []
            skipped: list[dict[str, Any]] = []
            failed: list[dict[str, Any]] = []
            done_count = 0

            job: dict[str, Any] = {
                "ok": True,
                "job_id": job_id or f"{key}_{int(time.time() * 1000)}",
                "running": True,
                "setting": key,
                "value": norm_val,
                "dry_run": bool(dry_run),
                "total": len(targets),
                "done": 0,
                "updated": updated,
                "already_ok": already_ok,
                "skipped": skipped,
                "failed": failed,
                "started_at": datetime.datetime.now().isoformat(timespec="seconds"),
                "finished_at": None,
                "error": None,
            }
            self.global_job = job

            sem = asyncio.Semaphore(10)

            async def _process(mac: str, dev: dict[str, Any]) -> None:
                nonlocal done_count
                async with sem:
                    try:
                        meta = self._touch_meta_snapshot(mac, dev)
                        try:
                            cur = await self.hass.async_add_executor_job(
                                core.fetch_device_config, dev, du, dp, 4
                            )
                        except Exception as err:
                            err_short = f"{type(err).__name__}: {str(err)[:110]}"
                            failed.append(
                                {
                                    "mac": mac,
                                    "name": dev["name"],
                                    "detail": f"Offline / unreachable ({err_short})",
                                }
                            )
                            self._log_device_event(mac, "err", "offline", f"Global {key} unreachable: {err_short}")
                            if mac in self.device_table:
                                self.device_table[mac]["online"] = False
                                self.device_table[mac]["error"] = err_short[:120]
                            return

                        if mac in self.device_table:
                            self.device_table[mac]["online"] = True
                            self.device_table[mac]["error"] = ""

                        try:
                            res = await self.hass.async_add_executor_job(
                                core.apply_global_setting_device,
                                dev,
                                cur,
                                key,
                                norm_val,
                                dry_run,
                                du,
                                dp,
                            )
                        except Exception as err:
                            err_short = str(err)[:160]
                            failed.append(
                                {
                                    "mac": mac,
                                    "name": dev["name"],
                                    "detail": err_short,
                                }
                            )
                            self._log_device_event(mac, "err", "global", f"Global {key}={norm_val} error: {err_short}")
                            return

                        st = res.get("status")
                        item = {
                            "mac": mac,
                            "name": dev["name"],
                            "detail": res.get("detail") or "",
                            "rebooted": bool(res.get("rebooted")),
                        }
                        if st in ("updated", "would_update"):
                            updated.append(item)
                            if st == "updated":
                                self._log_device_event(
                                    mac,
                                    "ok",
                                    "global",
                                    f"Global {key}: {item['detail']}" + (" (rebooted)" if item["rebooted"] else ""),
                                )
                                if not res.get("rebooted"):
                                    try:
                                        cur2 = await self.hass.async_add_executor_job(core.fetch_device, dev, du, dp)
                                        await self.hass.async_add_executor_job(
                                            core.write_backup, self.backup_dir, mac, cur2, keep
                                        )
                                        bcount = await self.hass.async_add_executor_job(
                                            core.count_backups, self.backup_dir, mac
                                        )
                                        self.device_table[mac] = core.build_device_row(
                                            mac, dev, cur=cur2, backup=cur2, online=True, meta=meta, backup_count=bcount
                                        )
                                    except Exception:
                                        if mac in self.device_table:
                                            gs = dict(self.device_table[mac].get("global_settings") or {})
                                            gs[key] = norm_val
                                            self.device_table[mac]["global_settings"] = gs
                                else:
                                    if mac in self.device_table:
                                        gs = dict(self.device_table[mac].get("global_settings") or {})
                                        gs[key] = norm_val
                                        self.device_table[mac]["global_settings"] = gs
                                        if key == "disable_switch_reset":
                                            self.device_table[mac]["hardened"] = bool(norm_val)
                        elif st == "already_ok":
                            already_ok.append(item)
                            if mac in self.device_table:
                                self.device_table[mac]["global_settings"] = core.extract_global_settings(cur)
                                self.device_table[mac]["hardened"] = not core.reset_by_input_enabled(cur)
                        elif st == "skipped":
                            skipped.append(item)
                            if mac in self.device_table:
                                self.device_table[mac]["global_settings"] = core.extract_global_settings(cur)
                        else:
                            failed.append(item)
                    except Exception as err:
                        _LOGGER.exception("[shelly_guard] global setting %s error on %s", key, dev.get("name"))
                        failed.append(
                            {
                                "mac": mac,
                                "name": dev.get("name") or mac,
                                "detail": f"{type(err).__name__}: {str(err)[:120]}",
                            }
                        )
                    finally:
                        done_count += 1
                        job["done"] = done_count

            try:
                await asyncio.gather(*(_process(mac, dev) for mac, dev in targets))

                updated.sort(key=lambda x: x["name"].lower())
                already_ok.sort(key=lambda x: x["name"].lower())
                skipped.sort(key=lambda x: x["name"].lower())
                failed.sort(key=lambda x: x["name"].lower())

                if not dry_run:
                    self.status["last_global_apply"] = (
                        f"{key}={norm_val} ({len(updated)} updated) @ {datetime.datetime.now().strftime('%H:%M:%S')}"
                    )
                # Keep status.offline in sync with live device_table reachability
                self.status["offline"] = [
                    f"{r['name']}: {r.get('error') or 'offline'}"
                    for r in self.device_table.values()
                    if r.get("lifecycle") == "active" and not r.get("online", True)
                ]
                await self._save_metadata()
            except Exception as err:
                _LOGGER.exception("[shelly_guard] async_apply_global_setting failed")
                job["ok"] = False
                job["error"] = f"{type(err).__name__}: {err}"
            finally:
                job["running"] = False
                job["finished_at"] = datetime.datetime.now().isoformat(timespec="seconds")
                self._publish()

            return dict(job)
