"""StateReporter — sendet den HA-State-Payload per REST ans Backend (TODO #50.19).

Sendet alle 60 s via POST /api/agent/state mit X-API-Key-Header.
Der Payload-Aufbau ist identisch mit der früheren WebSocket-Variante — nur der
Transport ändert sich: kein WebSocket mehr, sondern aiohttp.ClientSession.

Fehlerverhalten:
- 5xx / Timeout: warn-loggen, kein Crash, nächster Tick versucht es erneut.
- 4xx (401/403): warn-loggen, Ticker läuft weiter (User korrigiert Key im Config-Flow).
- Netzwerkfehler: wie 5xx behandeln.

Das SIGNAL_CONNECTION_STATE-Signal wird nach jedem Versuch gesendet:
True bei HTTP 2xx, False bei Fehler — damit der Sensor in der UI den
"letzten bekannten Status" zeigt.
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import os
import re
import time
from typing import Any

import aiohttp
from homeassistant.const import __version__ as HA_CORE_VERSION
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from .const import (
    CPU_SAMPLE_INTERVAL_SECONDS,
    DOMAIN,
    ERROR_LOG_LEVELS,
    MAX_ERROR_LOG_MESSAGE_LEN,
    MAX_ERROR_LOGS,
    MAX_WARNING_LOGS,
    SIGNAL_CONNECTION_STATE,
    STATE_UPDATE_INTERVAL_SECONDS,
    TEMPERATURE_CHIP_BLOCKLIST,
    TEMPERATURE_CHIP_PREFERENCE,
    TEMPERATURE_ENTITY_CANDIDATES,
    TEMPERATURE_MAX_CELSIUS,
    TEMPERATURE_MIN_CELSIUS,
    TEMPERATURE_STATUS_OK,
    TEMPERATURE_STATUS_UNAVAILABLE,
    TEMPERATURE_STATUS_VIRTUALIZED,
    TEMPERATURE_ZONE_PREFERENCE,
    VERSION,
    VIRTUALIZATION_CPUINFO_FILE,
    VIRTUALIZATION_DMI_FILES,
    VIRTUALIZATION_DMI_MARKERS,
    VIRTUALIZATION_HYPERVISOR_FILE,
    WARNING_LOG_LEVELS,
)
from .health import HealthMonitor

_LOGGER = logging.getLogger(__name__)

# update.*-Entities mit fester Identitaet (#103). HA-Core/OS/Supervisor tragen
# stabile Entity-IDs; daran haengt die kind-Ableitung (Add-ons/Integrationen/Geraete
# haben keine festen IDs und werden ueber entity_picture, device_class bzw. als Rest
# klassifiziert — siehe StateReporter._classify_update).
_SYSTEM_UPDATE_KINDS = {
    "update.home_assistant_core_update": "core",
    "update.home_assistant_operating_system_update": "os",
    "update.home_assistant_supervisor_update": "supervisor",
}

# Add-on-update-Entities tragen als entity_picture das Supervisor-Icon im Format
# /api/hassio/addons/<slug>/icon (Research §5). Der slug ist der stabile Schluessel
# fuers Matching mit addons[]. .search() statt .match(), weil das Backend evtl.
# einen Host-Prefix/Query-Param anhaengt.
_ADDON_PICTURE_RE = re.compile(r"/api/hassio/addons/(?P<slug>[^/]+)/icon")

# Geraete-Firmware-update-Entities (Shelly, ZHA/Zigbee, ESPHome, Tuya, ...) tragen
# device_class == "firmware" (homeassistant.components.update.UpdateDeviceClass.FIRMWARE).
# Das ist der saubere Negativ-Marker gegen echte Software-Komponenten: Add-ons,
# HACS-/Custom-Integrationen und die System-Entities fuehren KEIN device_class.
# Daran haengt der kind="device"-Zweig — diese Entities sind *Geraete-Firmware*, keine
# Integrationen, und werden in der Updates-Unterseite nur read-only angezeigt
# (Firmware wird NICHT ferngeflasht; der Endkunde loest sie am Geraet selbst aus).
_UPDATE_DEVICE_CLASS_FIRMWARE = "firmware"


class StateReporter:
    """Erhebt periodisch den HA-Systemzustand und sendet ihn per REST ans Backend."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        session: aiohttp.ClientSession,
        backend_url: str,
        api_key: str,
    ) -> None:
        self._hass = hass
        self._entry_id = entry_id
        self._session = session
        # Endpoint: POST {backend_url}/api/agent/state
        self._endpoint = backend_url.rstrip("/") + "/api/agent/state"
        self._api_key = api_key
        self._started_at = time.monotonic()
        # Startzeitpunkt von Home Assistant selbst (#142, B5) — einmal ermittelt, dann
        # gecacht: der Prozess-Start aendert sich zur Laufzeit nicht.
        self._ha_started_at: str | None = None
        self._ha_started_at_checked = False
        self._unsub_interval = None
        # Virtualisierungserkennung (#137): einmal ermitteln, dann cachen — die
        # Hardware wechselt zur Laufzeit nicht.
        self._virtualization: str | None = None
        self._virtualization_checked = False
        # HAOS-Board (#306): gecacht, sobald einmal gefunden — wechselt nicht zur Laufzeit.
        self._os_board: str | None = None
        # Systemgesundheit je Bestandteil (#147). Haengt bewusst am Reporter und
        # nicht an einer eigenen Config-Entry-Komponente: die Ergebnisse reisen im
        # bestehenden 60-s-Payload mit, also teilen sich beide auch den Lebenszyklus.
        self._health = HealthMonitor(hass, session)

    def start(self) -> None:
        """Sofort einen Payload senden und das Intervall registrieren."""
        self._unsub_interval = async_track_time_interval(
            self._hass,
            self._tick,
            datetime.timedelta(seconds=STATE_UPDATE_INTERVAL_SECONDS),
        )
        self._health.start()
        # Erstes Payload sofort — nicht erst nach 60 s warten
        self._hass.async_create_task(self._push_once())

    def stop(self) -> None:
        """Stoppt den periodischen Timer."""
        self._health.stop()
        if self._unsub_interval is not None:
            self._unsub_interval()
            self._unsub_interval = None

    async def push_now(self) -> None:
        """Sendet sofort einen frischen State-Payload — ausserhalb des 60-s-Takts.

        Genutzt nach einem fern ausgeloesten ``system_log.clear`` (#109), damit der
        Backend-Snapshot ohne Wartezeit den nun leeren Log-Stand widerspiegelt.
        """
        await self._push_once()

    # --------------------------------------------------------- Intervall

    async def _tick(self, _now: Any) -> None:
        await self._push_once()

    async def _push_once(self) -> None:
        """Baut den Payload und sendet ihn per HTTP POST."""
        try:
            payload = await self._build_payload()
        except Exception:  # noqa: BLE001 — Sammeln darf nie hart fehlschlagen
            _LOGGER.exception("Aufbau des State-Payloads ist fehlgeschlagen")
            return

        success = await self._post(payload)
        # Sensor-Update: True = letzter Post erfolgreich
        async_dispatcher_send(
            self._hass, SIGNAL_CONNECTION_STATE, self._entry_id, success
        )

    async def _post(self, payload: dict[str, Any]) -> bool:
        """Sendet den Payload ans Backend. Gibt True bei HTTP 2xx zurück."""
        headers = {
            "X-API-Key": self._api_key,
            "Content-Type": "application/json",
        }
        timeout = aiohttp.ClientTimeout(total=10)
        try:
            async with self._session.post(
                self._endpoint,
                json=payload,
                headers=headers,
                timeout=timeout,
            ) as resp:
                if 200 <= resp.status < 300:
                    _LOGGER.debug("State-Payload gesendet (HTTP %d)", resp.status)
                    return True
                if resp.status in (401, 403):
                    _LOGGER.warning(
                        "Backend lehnte State-Push ab (HTTP %d) — API-Key prüfen",
                        resp.status,
                    )
                else:
                    _LOGGER.warning(
                        "State-Push fehlgeschlagen (HTTP %d) — nächster Tick wiederholt",
                        resp.status,
                    )
                return False
        except asyncio.TimeoutError:
            _LOGGER.warning("State-Push Timeout (>10 s) — nächster Tick wiederholt")
            return False
        except aiohttp.ClientError as err:
            _LOGGER.warning("State-Push Netzwerkfehler: %s", err)
            return False

    # --------------------------------------------------------- Payload-Aufbau
    # (Transport-unabhängig — Bugfix nach Bug-Report 2026-05-24)

    async def _build_payload(self) -> dict[str, Any]:
        """Erstellt den State-Payload gemäß REQUIREMENTS §5.2.

        Felder `type` und `api_key` entfallen (REST-Transport trägt sie im Header).

        Quellen-Wahl für CPU/RAM (Bugfix 2026-05-24, Stand 0.2.3):
        Primär `psutil.cpu_percent()` + `psutil.virtual_memory().percent` —
        liefert **Host-Werte** (wie HA-UI sie unter Settings → System anzeigt).
        Im HA-Core-Container ist /proc/meminfo + /proc/stat host-weit sichtbar,
        weil keine Cgroup-Limits gesetzt sind (memory.max = "max").
        Fallback: Supervisor `/core/stats` (Container-Werte) — nur wenn psutil
        nicht verfügbar.

        Disk-Quelle: Supervisor `/host/info` (disk_used / disk_total in MB) —
        misst die HAOS-Daten-Partition. Genauer als `df` im Container.
        """
        payload: dict[str, Any] = {
            "timestamp": dt_util.utcnow().isoformat().replace("+00:00", "Z"),
        }

        # ----- HA-eigene Daten (jedes Feld unabhängig in try/except) -----
        # ha_version: aus dem Modul-Konstanten `homeassistant.const.__version__` lesen.
        # `hass.config.version` ist je nach HA-Version nicht zuverlässig befüllt
        # (z. B. 2026.5.x liefert None vor vollständiger Config-Initialisierung).
        # Die Konstante ist dagegen ab Import sofort gesetzt — gleiche Quelle, die
        # `/api/config` an externe Clients zurückgibt. (#68)
        payload["ha_version"] = self._safe(
            lambda: self._stringify_version(HA_CORE_VERSION)
            or self._stringify_version(getattr(self._hass.config, "version", None))
        )
        # agent_version: eigene Plugin-Version (#100) — statische Konstante, kein
        # _safe noetig. Wird in der System-Karte des Kundendetails angezeigt.
        payload["agent_version"] = VERSION
        payload["uptime_seconds"] = self._safe(
            lambda: int(time.monotonic() - self._started_at)
        )
        # ha_started_at (#142, B5): der Startzeitpunkt von Home Assistant selbst. Das
        # Backend bevorzugt ihn gegenueber uptime_seconds — s. _collect_ha_started_at().
        payload["ha_started_at"] = self._safe(self._collect_ha_started_at)
        payload["entities_count"] = self._safe(
            lambda: len(self._hass.states.async_all())
        )
        payload["devices_count"] = self._safe(
            lambda: len(dr.async_get(self._hass).devices)
        )
        payload["automations_count"] = self._safe(
            lambda: len(self._hass.states.async_all("automation"))
        )
        payload["dashboards_count"] = self._safe(self._count_dashboards)
        payload["integrations"] = await self._safe_async(self._list_integrations) or []
        # Kritische Logs (ERROR/CRITICAL) aus HAs system_log als Snapshot (#65).
        # Loest den frueheren Post-MVP-Platzhalter (errors = 0) ab: errors ist jetzt
        # die Anzahl distinkter Fehler-Eintraege, error_logs traegt die Details.
        error_logs = self._safe(self._collect_error_logs) or []
        payload["error_logs"] = error_logs
        payload["errors"] = len(error_logs)
        # Warnungen (WARNING) als eigene Liste — getrennt von error_logs, damit
        # haeufige Warnungen die Fehler nicht aus dem Limit verdraengen. Eigene
        # warning_logs-Spalte im Backend. warnings ist — exakt wie errors — die
        # Anzahl dieser Log-Eintraege, damit das UI-Badge immer deckungsgleich mit
        # der Warnungs-Liste ist. Frueher kam die Zahl aus den Persistent
        # Notifications (z.B. "Update verfuegbar"); die erschienen als Warnung ohne
        # passenden Listeneintrag und liessen nicht erkennen, was das Problem ist
        # — daher abgeloest und #80 (Notifications durchreichen) verworfen.
        warning_logs = self._safe(self._collect_warning_logs) or []
        payload["warning_logs"] = warning_logs
        payload["warnings"] = len(warning_logs)

        # ----- Supervisor-API (nur HAOS) -----
        host_info, supervisor_info, core_stats = await self._fetch_supervisor_info()

        # CPU/RAM: psutil (Host-Werte) hat Vorrang, /core/stats nur als Fallback.
        cpu_value, ram_value, cpu_source, ram_source = await self._resolve_cpu_ram(core_stats)
        payload["cpu_percent"] = cpu_value
        payload["ram_percent"] = ram_value

        # Disk-Auslastung aus /host/info (disk_used/disk_total in MB).
        payload["disk_percent"] = self._safe(
            lambda: self._percent(host_info, "disk_used", "disk_total")
        )
        # Systemtemperatur (#135). Optional: existiert nur, wenn das Board einen
        # Sensor hat — auf VMs und vielen Container-Setups bleibt der Wert None.
        # Dann sagt `temperature_status` (#137), warum: erkennbar virtualisiert
        # ("geht hier prinzipbedingt nicht") oder schlicht kein Sensor gefunden.
        temperature, temperature_source = await self._resolve_temperature()
        payload["temperature_celsius"] = temperature
        payload["temperature_status"] = await self._resolve_temperature_status(temperature)

        payload["ip"] = self._safe(lambda: self._resolve_ip(host_info))
        # os_board (#306): Board der HAOS-Installation (z. B. generic-x86-64, ova,
        # rpi4-64). Das Backend bietet damit nur OS-Versionen an, für die es eine
        # Update-Datei gibt. Ohne Supervisor/HAOS bleibt das Feld None.
        payload["os_board"] = await self._safe_async(self._fetch_os_board)
        payload["addons"] = self._safe(
            lambda: self._list_addons(supervisor_info)
        ) or []
        # updates[] (#103): alle update.*-Entities — Quelle der Updates-Unterseite.
        # Liest direkt hass.states, braucht also keine Supervisor-Info.
        payload["updates"] = self._safe(self._list_updates) or []

        # Systemgesundheit je Bestandteil (#147). Verdichtete Zahlen plus je
        # Bestandteil ein Kurzstatus — keine Rohdaten, keine zusaetzlichen
        # Requests: die teureren Pruefungen laufen im eigenen 10-Minuten-Takt des
        # HealthMonitors, hier wird nur ihr letztes Ergebnis eingesammelt. Die
        # Add-on-Liste wird durchgereicht, statt die Supervisor-Info erneut zu holen.
        payload["health"] = self._safe(
            lambda: self._health.collect(payload.get("addons"))
        )

        # Diagnose-Log: ohne PII, Quelle pro Feld — hilft beim Bug-Triaging.
        _LOGGER.debug(
            "State-Payload aufgebaut — ha_version=%s cpu=%s(%s) ram=%s(%s) disk=%s temp=%s(%s,%s) ip=%s addons=%d updates=%d loop_lag=%sms unavailable=%s%% health=%s",
            payload.get("ha_version"),
            payload.get("cpu_percent"),
            cpu_source,
            payload.get("ram_percent"),
            ram_source,
            payload.get("disk_percent"),
            payload.get("temperature_celsius"),
            temperature_source,
            payload.get("temperature_status"),
            payload.get("ip"),
            len(payload.get("addons", [])),
            len(payload.get("updates", [])),
            (payload.get("health") or {}).get("loop_lag_ms"),
            (payload.get("health") or {}).get("unavailable_ratio"),
            sorted(
                f"{name}={entry.get('status')}"
                for name, entry in ((payload.get("health") or {}).get("components") or {}).items()
            ),
        )

        return payload

    async def _resolve_cpu_ram(
        self, core_stats: dict | None
    ) -> tuple[float | None, float | None, str, str]:
        """Wählt die Quelle für cpu_percent und ram_percent.

        Reihenfolge:
        1. psutil (Host-Werte) — primär, da HA-UI dieselbe Quelle nutzt.
        2. core_stats aus get_core_stats(hass) — Container-Fallback.
        3. Direkter Supervisor-API-Call /core/stats — letzter Fallback.

        Rückgabe: (cpu, ram, cpu_source, ram_source). Source-Strings nur fürs
        Debug-Log: "psutil" | "core_stats" | "supervisor_api" | "none".
        """
        host_stats = await self._fetch_host_stats_via_psutil()

        cpu_value: float | None = None
        ram_value: float | None = None
        cpu_source = "none"
        ram_source = "none"

        if host_stats:
            if host_stats.get("cpu_percent") is not None:
                cpu_value = float(host_stats["cpu_percent"])
                cpu_source = "psutil"
            if host_stats.get("memory_percent") is not None:
                ram_value = float(host_stats["memory_percent"])
                ram_source = "psutil"

        if cpu_value is not None and ram_value is not None:
            return cpu_value, ram_value, cpu_source, ram_source

        # psutil hat (mind. ein) Feld nicht geliefert — Container-Stats prüfen.
        if not (core_stats and core_stats.get("cpu_percent") is not None):
            api_stats = await self._fetch_core_stats_via_supervisor_api()
            fallback_source = "supervisor_api"
            stats = api_stats
        else:
            fallback_source = "core_stats"
            stats = core_stats

        if stats:
            if cpu_value is None and stats.get("cpu_percent") is not None:
                cpu_value = float(stats["cpu_percent"])
                cpu_source = fallback_source
            if ram_value is None and stats.get("memory_percent") is not None:
                ram_value = float(stats["memory_percent"])
                ram_source = fallback_source

        return cpu_value, ram_value, cpu_source, ram_source

    async def _fetch_host_stats_via_psutil(self) -> dict | None:
        """Liest CPU- und RAM-Auslastung des **Hosts** via psutil.

        Hintergrund: Im HA-Core-Container sind /proc/meminfo und /proc/stat
        host-weit sichtbar — der Container hat kein Cgroup-Memory-Limit
        (memory.max = "max"). Das ergibt z.B. für RAM exakt den Wert, den
        die HA-UI unter Settings → System anzeigt.

        psutil ist eine Pflicht-Dependency von Home Assistant Core (siehe
        homeassistant/package_constraints.txt), also ohne extra `requirements`
        im Manifest verfügbar. Auf Container-Setups ohne /proc-Zugriff fällt
        die Funktion still auf None zurück.

        CPU wird als **5-s-Mittelwert** erhoben (``psutil.cpu_percent(interval=
        CPU_SAMPLE_INTERVAL_SECONDS)``), nicht als Momentaufnahme — Begruendung
        siehe Inline-Kommentar in ``_read`` und REQUIREMENTS §5.2.

        Rückgabe: dict mit `cpu_percent` und `memory_percent` (jeweils float)
        oder None bei Fehler.
        """
        try:
            import psutil  # noqa: PLC0415 — Lazy-Import: nur wenn HAOS-Daten gebraucht werden
        except ImportError:
            _LOGGER.debug("psutil nicht importierbar — Fallback auf Supervisor-Stats")
            return None

        def _read() -> dict:
            # interval=CPU_SAMPLE_INTERVAL_SECONDS (5 s): BLOCKIERENDE Messung
            # ueber ein EIGENES Fenster (eigener Start-/Endpunkt). Anders als das
            # fruehere interval=None misst das NICHT "seit dem letzten psutil-
            # Aufruf" — jener Referenzpunkt ist prozessweit geteilt, und andere
            # psutil-Nutzer im selben HA-Prozess (v.a. die systemmonitor-
            # Integration) setzen ihn staendig zurueck. Das liess unseren 60-s-
            # Tick faktisch nur ein Mini-Intervall messen, das zufaellig in einen
            # lastfreien Moment fallen konnte (Anzeige sprang auf ~1 %). Der
            # 5-s-Mittelwert ist dagegen immun und kennt keinen 0.0-Erstwert.
            # Blockiert nur diesen Executor-Thread, nicht den Event-Loop.
            cpu = psutil.cpu_percent(interval=CPU_SAMPLE_INTERVAL_SECONDS)
            vm = psutil.virtual_memory()
            return {
                "cpu_percent": round(float(cpu), 1),
                "memory_percent": round(float(vm.percent), 1),
            }

        loop = asyncio.get_running_loop()
        try:
            stats = await loop.run_in_executor(None, _read)
            _LOGGER.debug(
                "psutil host stats: cpu=%s%% ram=%s%%",
                stats["cpu_percent"],
                stats["memory_percent"],
            )
            return stats
        except Exception:  # noqa: BLE001 — psutil-Fehler dürfen nichts crashen
            _LOGGER.debug("psutil Aufruf fehlgeschlagen", exc_info=True)
            return None

    # --------------------------------------------------- Systemtemperatur (#135)

    async def _resolve_temperature(self) -> tuple[float | None, str]:
        """Ermittelt die Systemtemperatur in Grad Celsius.

        Es gibt keine einheitliche Quelle: die Supervisor-API liefert keine
        Temperatur, und ob ueberhaupt ein Sensor existiert, haengt am Board.
        Darum drei Quellen in fester Reihenfolge (Begruendung in const.py):
        psutil-hwmon -> /sys/class/thermal -> vorhandene HA-Entity.

        Die beiden datei-basierten Quellen laufen im Executor — sie lesen sysfs
        und duerfen den Event-Loop nicht blockieren.

        Rueckgabe: (Wert oder None, Quellen-String fuers Diagnose-Log).
        """
        loop = asyncio.get_running_loop()

        for source, reader in (
            ("psutil", self._read_temperature_psutil),
            ("thermal_zone", self._read_temperature_thermal_zone),
        ):
            try:
                value = await loop.run_in_executor(None, reader)
            except Exception:  # noqa: BLE001 — Sensor-Fehler duerfen nichts crashen
                _LOGGER.debug("Temperaturquelle %s fehlgeschlagen", source, exc_info=True)
                continue
            if value is not None:
                return value, source

        value = self._safe(self._read_temperature_entity)
        if value is not None:
            return value, "ha_entity"

        return None, "none"

    async def _resolve_temperature_status(self, temperature: float | None) -> str:
        """Begruendet eine fehlende Temperatur (#137).

        Ohne Ursache kann die UI nicht zwischen "Sensor liefert gerade nichts"
        und "geht auf dieser Installation prinzipbedingt nicht" unterscheiden.
        Genau das ist auf virtualisierten Systemen der Normalfall: der Gast sieht
        keine Hardware-Sensoren, egal welches Plugin laeuft.

        - ``ok``: ein Wert liegt vor.
        - ``virtualized``: kein Wert, aber die Umgebung ist erkennbar eine VM.
        - ``unavailable``: kein Wert und keine VM erkennbar (Sensor fehlt oder ist
          im Container nicht sichtbar).
        """
        if temperature is not None:
            return TEMPERATURE_STATUS_OK

        hypervisor = await self._detect_virtualization()
        if hypervisor is not None:
            return TEMPERATURE_STATUS_VIRTUALIZED
        return TEMPERATURE_STATUS_UNAVAILABLE

    async def _detect_virtualization(self) -> str | None:
        """Erkennt eine virtualisierte Umgebung; liefert den Hypervisor-Namen oder None.

        Das Ergebnis wird gecacht: die Hardware wechselt zur Laufzeit nicht, und
        die Erkennung liest sysfs — das soll nicht alle 60 s passieren. Der Read
        laeuft im Executor, damit der Event-Loop nicht blockiert.
        """
        if self._virtualization_checked:
            return self._virtualization
        try:
            loop = asyncio.get_running_loop()
            self._virtualization = await loop.run_in_executor(None, self._read_virtualization)
        except Exception:  # noqa: BLE001 — Erkennung darf nie den Push kippen
            _LOGGER.debug("Virtualisierungserkennung fehlgeschlagen", exc_info=True)
            self._virtualization = None
        self._virtualization_checked = True
        _LOGGER.debug("Virtualisierung erkannt: %s", self._virtualization or "nein")
        return self._virtualization

    @staticmethod
    def _read_virtualization() -> str | None:
        """Liest die drei verlaesslichen Virtualisierungs-Marker unter Linux.

        `systemd-detect-virt` scheidet aus — das Binary fehlt im HA-Container.
        Stattdessen: Xen-Sysfs, DMI-Kennungen und zuletzt das CPU-Flag
        ``hypervisor``, das jede gaengige VM setzt. Container auf echter Hardware
        bleiben damit korrekt unerkannt; die melden ``unavailable``.
        """
        try:
            with open(VIRTUALIZATION_HYPERVISOR_FILE, encoding="utf-8") as handle:
                value = handle.read().strip()
            if value:
                return value.capitalize()
        except OSError:
            pass

        for path in VIRTUALIZATION_DMI_FILES:
            try:
                with open(path, encoding="utf-8") as handle:
                    content = handle.read().strip().lower()
            except OSError:
                continue
            if not content:
                continue
            for marker, name in VIRTUALIZATION_DMI_MARKERS:
                if marker in content:
                    return name

        try:
            with open(VIRTUALIZATION_CPUINFO_FILE, encoding="utf-8") as handle:
                for line in handle:
                    if not line.startswith("flags"):
                        continue
                    if "hypervisor" in line.split(":", 1)[-1].split():
                        # Das Flag verraet nur DASS virtualisiert wird, nicht womit.
                        return "unidentified hypervisor"
                    break
        except OSError:
            pass

        return None

    @classmethod
    def _read_temperature_psutil(cls) -> float | None:
        """Liest die hoechste plausible CPU-/SoC-Temperatur via psutil.

        `sensors_temperatures()` gibt es nur auf Linux und nur, wenn hwmon im
        Container sichtbar ist; sonst fehlt das Attribut oder das Dict ist leer.
        Bevorzugt werden bekannte CPU-Chips, danach jeder nicht gesperrte Chip —
        die Blockliste haelt NVMe-/WLAN-Temperaturen heraus.
        """
        try:
            import psutil  # noqa: PLC0415 — Lazy-Import wie bei den CPU/RAM-Stats
        except ImportError:
            return None

        reader = getattr(psutil, "sensors_temperatures", None)
        if reader is None:
            return None

        readings = reader() or {}

        for chip in TEMPERATURE_CHIP_PREFERENCE:
            value = cls._best_reading(readings.get(chip))
            if value is not None:
                return value

        for chip, entries in readings.items():
            lowered = str(chip).lower()
            if any(blocked in lowered for blocked in TEMPERATURE_CHIP_BLOCKLIST):
                continue
            value = cls._best_reading(entries)
            if value is not None:
                return value

        return None

    @classmethod
    def _read_temperature_thermal_zone(cls) -> float | None:
        """Liest /sys/class/thermal/thermal_zone*/temp (Milligrad Celsius).

        Greift auf Boards, deren hwmon-Chip psutil nicht zuordnen kann. Zonen
        mit CPU-/SoC-Typ haben Vorrang; ohne Treffer gewinnt die waermste
        plausible Zone.
        """
        base = "/sys/class/thermal"
        try:
            zones = sorted(z for z in os.listdir(base) if z.startswith("thermal_zone"))
        except OSError:
            return None

        preferred: list[float] = []
        others: list[float] = []
        for zone in zones:
            try:
                with open(f"{base}/{zone}/temp", encoding="utf-8") as handle:
                    value = cls._plausible(int(handle.read().strip()) / 1000)
            except (OSError, ValueError):
                continue
            if value is None:
                continue
            try:
                with open(f"{base}/{zone}/type", encoding="utf-8") as handle:
                    zone_type = handle.read().strip().lower()
            except OSError:
                zone_type = ""
            if any(marker in zone_type for marker in TEMPERATURE_ZONE_PREFERENCE):
                preferred.append(value)
            else:
                others.append(value)

        candidates = preferred or others
        return max(candidates) if candidates else None

    def _read_temperature_entity(self) -> float | None:
        """Letzte Quelle: eine bereits vorhandene HA-Entity (systemmonitor & Co.).

        Fahrenheit-Anzeigen werden umgerechnet — Payload und Backend fuehren
        ausschliesslich Grad Celsius.
        """
        for entity_id in TEMPERATURE_ENTITY_CANDIDATES:
            state = self._hass.states.get(entity_id)
            if state is None:
                continue
            # HA fuehrt States immer als String — alles andere (None, "unknown",
            # "unavailable") ist kein Messwert.
            raw_state = getattr(state, "state", None)
            if not isinstance(raw_state, str):
                continue
            try:
                raw = float(raw_state)
            except ValueError:
                continue
            unit = (getattr(state, "attributes", None) or {}).get("unit_of_measurement")
            if isinstance(unit, str) and unit.strip().upper().endswith("F"):
                raw = (raw - 32) * 5 / 9
            value = self._plausible(raw)
            if value is not None:
                return value
        return None

    @classmethod
    def _best_reading(cls, entries: Any) -> float | None:
        """Hoechster plausibler `current`-Wert eines Chips (Package/Hotspot gewinnt)."""
        if not entries:
            return None
        values = [
            value
            for value in (cls._plausible(getattr(entry, "current", None)) for entry in entries)
            if value is not None
        ]
        return max(values) if values else None

    @staticmethod
    def _plausible(raw: Any) -> float | None:
        """Verwirft Sensor-Artefakte (0.0 bei unbestuecktem Chip, 127.0 = unbekannt)."""
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return None
        if not TEMPERATURE_MIN_CELSIUS <= value <= TEMPERATURE_MAX_CELSIUS:
            return None
        return round(value, 1)

    # --------------------------------------------------------- Helper

    def _collect_ha_started_at(self) -> str | None:
        """Startzeitpunkt von **Home Assistant selbst** als ISO-8601-UTC (#142, B5).

        ``uptime_seconds`` misst in Wahrheit die Laufzeit *dieses Plugins* seit dem Setup
        seiner Config-Entry (``time.monotonic() - self._started_at``). Ein blosser Reload
        der Integration — Optionsaenderung, HACS-Vorgang, erneutes Setup — setzt den
        Zaehler zurueck. Dem Backend sah das aus wie ein frisch gestarteter Home
        Assistant, und es zog daraus zwei falsche Schluesse: der fern ausgeloeste
        Neustart (#127) galt als bestaetigt, und ein noch offener Update-Befehl als
        „Neustart war, Update kam trotzdem nicht an".

        Quelle ist darum die Startzeit des **HA-Core-Prozesses** (``psutil``, ohnehin eine
        Pflicht-Dependency von HA Core und hier schon fuer CPU/RAM genutzt). Sie ueberlebt
        jeden Integrations-Reload und wechselt genau dann, wenn Home Assistant wirklich neu
        startet. Faellt psutil aus, bleibt das Feld ``None`` — das Backend faellt dann auf
        ``uptime_seconds`` zurueck.
        """
        if self._ha_started_at_checked:
            return self._ha_started_at
        self._ha_started_at_checked = True
        try:
            import psutil  # noqa: PLC0415 — Lazy-Import wie bei den Host-Stats
        except Exception:  # noqa: BLE001
            _LOGGER.debug("psutil nicht importierbar — kein ha_started_at")
            return None
        created = psutil.Process(os.getpid()).create_time()
        self._ha_started_at = (
            dt_util.utc_from_timestamp(created).isoformat().replace("+00:00", "Z")
        )
        _LOGGER.debug("HA-Startzeitpunkt ermittelt: %s", self._ha_started_at)
        return self._ha_started_at

    @staticmethod
    def _safe(fn: Any) -> Any:
        """Führt fn aus und gibt bei jedem Fehler None zurück."""
        try:
            return fn()
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Sammlung einzelnes Feld fehlgeschlagen", exc_info=True)
            return None

    @staticmethod
    async def _safe_async(coro_fn: Any) -> Any:
        """Async-Variante von :meth:`_safe` — erwartet eine Coroutine-Funktion."""
        try:
            return await coro_fn()
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Sammlung einzelnes Feld fehlgeschlagen", exc_info=True)
            return None

    @staticmethod
    def _stringify_version(raw: Any) -> str | None:
        """Konvertiert HA-Version robust zu String — egal ob str oder AwesomeVersion."""
        if raw is None:
            return None
        text = str(raw).strip()
        return text or None

    def _count_dashboards(self) -> int | None:
        """Lovelace-Dashboards aus `hass.data` zählen (interne Struktur)."""
        lovelace = self._hass.data.get("lovelace")
        if lovelace is None:
            return None
        dashboards = getattr(lovelace, "dashboards", None)
        if dashboards is None and isinstance(lovelace, dict):
            dashboards = lovelace.get("dashboards")
        if dashboards is None:
            return None
        return len(dashboards)

    async def _list_integrations(self) -> list[dict[str, str | None]]:
        """Integrationen samt Status und Version — pro Domain aggregiert, eigene Domain ausgeklammert.

        Frueher wurde nur der Domain-Name geladener Integrationen gemeldet; gestoppte
        oder fehlerhafte Integrationen fielen still unter den Tisch. Jetzt wird pro
        Integration ein {domain, status, version} gemeldet, normalisiert auf drei
        UI-Zustaende:

        - ``"active"``  — laeuft (``ConfigEntryState.LOADED``).
        - ``"error"``   — Laden fehlgeschlagen (``SETUP_ERROR`` / ``SETUP_RETRY`` /
          ``MIGRATION_ERROR`` / ``FAILED_UNLOAD``).
        - ``"stopped"`` — installiert, aber nicht aktiv (vom Nutzer deaktiviert
          via ``disabled_by``, ``NOT_LOADED``, ``SETUP_IN_PROGRESS``, ...).

        Mehrere Config-Entries derselben Domain (z.B. zwei Hue-Bridges) werden zu
        EINEM Eintrag zusammengefasst; der schlechteste Status gewinnt
        (``error`` > ``stopped`` > ``active``), damit eine ausgefallene Instanz im
        Monitoring nicht von einer laufenden ueberdeckt wird.

        ``version`` ist die Manifest-Version der Integration (``None``, wenn keine
        vorhanden — Normalfall bei HA-Core-Integrationen, siehe
        :meth:`_integration_versions`). Der Versions-Lookup ist bewusst defensiv
        gekapselt: schlaegt er fehl, bleibt der Status erhalten (``version`` = None).
        """
        from homeassistant.config_entries import ConfigEntryState  # noqa: PLC0415

        error_states = {
            ConfigEntryState.SETUP_ERROR,
            ConfigEntryState.SETUP_RETRY,
            ConfigEntryState.MIGRATION_ERROR,
            ConfigEntryState.FAILED_UNLOAD,
        }
        # Rang fuer die Aggregation: hoeher = schlimmer und gewinnt pro Domain.
        rank = {"active": 0, "stopped": 1, "error": 2}

        worst: dict[str, str] = {}
        for entry in self._hass.config_entries.async_entries():
            if entry.domain == DOMAIN:
                continue
            # disabled_by gesetzt = bewusst deaktiviert (laedt gar nicht erst).
            if getattr(entry, "disabled_by", None) is not None:
                status = "stopped"
            elif entry.state == ConfigEntryState.LOADED:
                status = "active"
            elif entry.state in error_states:
                status = "error"
            else:
                status = "stopped"
            if entry.domain not in worst or rank[status] > rank[worst[entry.domain]]:
                worst[entry.domain] = status

        # Version ist optional — der Status hat Vorrang. Faellt der (gebuendelte)
        # Lookup komplett aus, bleibt die Liste samt Status erhalten (version=None).
        try:
            versions = await self._integration_versions(set(worst))
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Integrations-Versionen nicht ermittelbar", exc_info=True)
            versions = {}

        return [
            {"domain": domain, "status": status, "version": versions.get(domain)}
            for domain, status in sorted(worst.items())
        ]

    async def _integration_versions(self, domains: set[str]) -> dict[str, str | None]:
        """Manifest-Version je Domain (oder ``None``).

        Die Version steht im ``manifest.json`` der Integration und ist bei
        HA-Core-Integrationen meist NICHT gesetzt — nur Custom-/HACS-Integrationen
        fuehren sie zuverlaessig (``integration.version`` ist dann ``None``).
        ``async_get_integrations`` laedt alle Domains gebuendelt (ein Aufruf) und
        liefert je Domain entweder eine ``Integration`` oder eine Exception; beides
        wird defensiv auf ``None`` abgebildet.
        """
        if not domains:
            return {}
        from homeassistant.loader import async_get_integrations  # noqa: PLC0415

        result: dict[str, str | None] = {}
        for domain, integration in (
            await async_get_integrations(self._hass, domains)
        ).items():
            if isinstance(integration, Exception):
                result[domain] = None
                continue
            result[domain] = self._stringify_version(
                getattr(integration, "version", None)
            )
        return result

    def _collect_error_logs(self) -> list[dict[str, Any]]:
        """Liest die juengsten ERROR/CRITICAL-Eintraege aus HAs system_log (#65).

        Spec #65: „Fehler, nicht Warnungen" — daher nur ERROR/CRITICAL. Siehe
        {@link _collect_logs} fuer Quelle und Format.
        """
        return self._collect_logs(ERROR_LOG_LEVELS, MAX_ERROR_LOGS)

    def _collect_warning_logs(self) -> list[dict[str, Any]]:
        """Liest die juengsten WARNING-Eintraege aus HAs system_log.

        Eigene Pipeline parallel zu {@link _collect_error_logs} mit eigenem
        Limit, damit haeufige Warnungen die selteneren Fehler nicht aus dem
        Snapshot verdraengen. Quelle und Format identisch.
        """
        return self._collect_logs(WARNING_LOG_LEVELS, MAX_WARNING_LOGS)

    def _collect_logs(
        self, levels: tuple[str, ...], max_count: int
    ) -> list[dict[str, Any]]:
        """Liest die juengsten Log-Eintraege der gegebenen ``levels`` aus HAs system_log.

        HAs ``system_log``-Komponente haelt die letzten Log-Eintraege (WARNING+)
        in einem Ringpuffer im RAM — dieselbe Quelle, die die WS-API
        ``system_log/list`` und das Log-Panel im HA-Frontend speisen. Wir filtern
        auf ``levels`` und liefern einen kompakten Snapshot, neueste zuerst
        (auf ``max_count`` gekappt, Messages auf MAX_ERROR_LOG_MESSAGE_LEN).

        Greift bewusst direkt auf die interne Struktur zu (analog zu
        ``persistent_notification``/``lovelace``). Liefert eine leere Liste, wenn
        die Komponente nicht geladen ist oder die Struktur unerwartet aussieht —
        nie ein harter Fehler (zusaetzlich von ``_safe`` umschlossen).
        """
        handler = self._hass.data.get("system_log")
        records = getattr(handler, "records", None)
        to_list = getattr(records, "to_list", None)
        if not callable(to_list):
            return []

        result: list[dict[str, Any]] = []
        for entry in to_list():  # to_list() liefert neueste zuerst
            if not isinstance(entry, dict):
                continue
            level = entry.get("level")
            if level not in levels:
                continue
            result.append(
                {
                    "level": level,
                    "source": self._shorten_logger(entry.get("name")),
                    "message": self._first_message(entry.get("message"))[
                        :MAX_ERROR_LOG_MESSAGE_LEN
                    ],
                    "at": self._epoch_to_iso(entry.get("timestamp")),
                }
            )
            if len(result) >= max_count:
                break
        return result

    @staticmethod
    def _first_message(message: Any) -> str:
        """system_log haelt die Message als Liste (dedupliziert, neueste zuletzt)."""
        if isinstance(message, (list, tuple)) and message:
            return str(message[-1])
        if message is None:
            return ""
        return str(message)

    @staticmethod
    def _shorten_logger(name: Any) -> str:
        """Kuerzt einen HA-Logger-Namen auf die Integration/Quelle.

        ``homeassistant.components.knx.climate`` -> ``knx``
        ``custom_components.frigate.api``        -> ``frigate``
        ``homeassistant.core``                   -> ``core``
        ``homeassistant.setup``                  -> ``setup``
        """
        if not name:
            return "?"
        text = str(name)
        for marker in ("custom_components.", "homeassistant.components."):
            if marker in text:
                return text.split(marker, 1)[1].split(".", 1)[0]
        if text == "homeassistant" or text.startswith("homeassistant.core"):
            return "core"
        if text.startswith("homeassistant."):
            return text.split(".")[-1]
        return text.split(".", 1)[0]

    @staticmethod
    def _epoch_to_iso(timestamp: Any) -> str | None:
        """Epoch-Sekunden (float) aus system_log -> ISO-8601-UTC (mit ``Z``)."""
        if timestamp is None:
            return None
        try:
            return (
                dt_util.utc_from_timestamp(float(timestamp))
                .isoformat()
                .replace("+00:00", "Z")
            )
        except (TypeError, ValueError, OverflowError, OSError):
            return None

    async def _fetch_core_stats_via_supervisor_api(self) -> dict | None:
        """Holt die HA-Core-Container-Stats direkt vom Supervisor.

        Endpoint: GET http://supervisor/core/stats
        Auth: Bearer-Token aus der Env-Variable SUPERVISOR_TOKEN (vom HAOS-
        Container injiziert). Funktioniert ohne Stats-Subscription, also
        verlässlicher als `hassio.get_core_stats(hass)`.

        Rückgabe: dict mit Feldern aus dem Supervisor-Stats-Modell, u.a.
        `cpu_percent` (float) und `memory_percent` (float). None bei Fehler.
        """
        token = os.environ.get("SUPERVISOR_TOKEN")
        if not token:
            _LOGGER.debug("Kein SUPERVISOR_TOKEN — vermutlich kein HAOS-Setup")
            return None
        try:
            timeout = aiohttp.ClientTimeout(total=5)
            async with self._session.get(
                "http://supervisor/core/stats",
                headers={"Authorization": f"Bearer {token}"},
                timeout=timeout,
            ) as resp:
                if resp.status != 200:
                    _LOGGER.debug(
                        "Supervisor /core/stats HTTP %d — CPU/RAM-Stats nicht verfügbar",
                        resp.status,
                    )
                    return None
                body = await resp.json()
                # Supervisor wickelt Antworten oft in {"data": {...}, "result": "ok"}.
                # Beide Schemata akzeptieren — defensiv.
                if isinstance(body, dict) and "data" in body and isinstance(body["data"], dict):
                    stats = body["data"]
                else:
                    stats = body if isinstance(body, dict) else None
                _LOGGER.debug(
                    "Supervisor /core/stats OK: cpu=%s mem%%=%s",
                    stats.get("cpu_percent") if isinstance(stats, dict) else "?",
                    stats.get("memory_percent") if isinstance(stats, dict) else "?",
                )
                return stats if isinstance(stats, dict) else None
        except asyncio.TimeoutError:
            _LOGGER.debug("Supervisor /core/stats Timeout")
            return None
        except aiohttp.ClientError as err:
            _LOGGER.debug("Supervisor /core/stats Netzwerkfehler: %s", err)
            return None

    async def _fetch_os_board(self) -> str | None:
        """Board der HAOS-Installation aus der Supervisor-API `/os/info` (#306).

        Reihenfolge: zuerst `hassio.get_os_info(hass)` (von HA gecachte Antwort von
        `/os/info`, kein eigener Request), sonst direkt `GET http://supervisor/os/info`.
        Antwortet der Helfer ohne Board (Supervised ohne HAOS), gilt das — der direkte
        Aufruf brächte dieselbe Antwort und liefe sonst bei jedem Push.
        Das Board ändert sich zur Laufzeit nicht — einmal gefunden, wird es gecacht.
        Ohne HAOS, ohne Token oder bei Fehlern: None, ohne den Push zu blockieren.
        """
        if self._os_board:
            return self._os_board

        is_hassio_fn = self._resolve_hassio_fn("is_hassio")
        if is_hassio_fn is None:
            return None
        try:
            if not is_hassio_fn(self._hass):
                return None
        except Exception:  # noqa: BLE001
            _LOGGER.debug("is_hassio()-Aufruf fehlgeschlagen", exc_info=True)
            return None

        os_info: Any = None
        get_os_info = self._resolve_hassio_fn("get_os_info")
        if get_os_info is not None:
            try:
                os_info = get_os_info(self._hass)
            except Exception:  # noqa: BLE001
                _LOGGER.debug("get_os_info fehlgeschlagen", exc_info=True)
        if not os_info:
            os_info = await self._fetch_os_info_via_supervisor_api()

        board = self._board_from(os_info)
        if board:
            self._os_board = board
        return board

    @staticmethod
    def _board_from(os_info: Any) -> str | None:
        """Liest `board` aus einer `/os/info`-Antwort (mit oder ohne `data`-Hülle)."""
        if not isinstance(os_info, dict):
            return None
        if isinstance(os_info.get("data"), dict):
            os_info = os_info["data"]
        board = os_info.get("board")
        if isinstance(board, str) and board.strip():
            return board.strip()
        return None

    async def _fetch_os_info_via_supervisor_api(self) -> dict | None:
        """Holt `/os/info` direkt vom Supervisor — Fallback, falls der HA-Helfer fehlt."""
        token = os.environ.get("SUPERVISOR_TOKEN")
        if not token:
            return None
        try:
            async with self._session.get(
                "http://supervisor/os/info",
                headers={"Authorization": f"Bearer {token}"},
                timeout=aiohttp.ClientTimeout(total=5),
            ) as resp:
                if resp.status != 200:
                    _LOGGER.debug("Supervisor /os/info HTTP %d", resp.status)
                    return None
                body = await resp.json()
                return body if isinstance(body, dict) else None
        except (asyncio.TimeoutError, aiohttp.ClientError) as err:
            _LOGGER.debug("Supervisor /os/info nicht erreichbar: %s", err)
            return None

    async def _fetch_supervisor_info(
        self,
    ) -> tuple[dict | None, dict | None, dict | None]:
        """Lädt Host-, Supervisor- und Core-Stats — nur wenn HAOS aktiv ist.

        Rückgabe (host_info, supervisor_info, core_stats):
        - host_info: aus `get_host_info(hass)` — enthält hostname, kernel,
          disk_total, disk_used (alles in MB). **Kein** cpu_percent.
        - supervisor_info: aus `get_supervisor_info(hass)` — enthält addons-Liste.
        - core_stats: aus `get_core_stats(hass)` — enthält cpu_percent +
          memory_percent für den HA-Core-Container. Quelle für CPU/RAM-Anzeige.

        Bei nicht-HAOS-Setups gibt es (None, None, None) zurück.
        """
        is_hassio_fn = self._resolve_hassio_fn("is_hassio")
        if is_hassio_fn is None:
            _LOGGER.debug("hassio-Helfer nicht importierbar — kein HAOS-Detect möglich")
            return None, None, None
        try:
            if not is_hassio_fn(self._hass):
                _LOGGER.debug("is_hassio()=False — kein HAOS-Setup")
                return None, None, None
        except Exception:  # noqa: BLE001
            _LOGGER.debug("is_hassio()-Aufruf fehlgeschlagen", exc_info=True)
            return None, None, None

        get_host_info = self._resolve_hassio_fn("get_host_info")
        get_supervisor_info = self._resolve_hassio_fn("get_supervisor_info")
        get_core_stats = self._resolve_hassio_fn("get_core_stats")

        if get_host_info is None and get_supervisor_info is None and get_core_stats is None:
            _LOGGER.debug("Keine Supervisor-Helper-Funktionen verfügbar")
            return None, None, None

        loop = asyncio.get_running_loop()

        def _maybe_call(fn: Any, name: str) -> dict | None:
            if fn is None:
                return None
            try:
                result = fn(self._hass)
                _LOGGER.debug("%s OK (%d keys)", name, len(result) if isinstance(result, dict) else -1)
                return result
            except Exception:  # noqa: BLE001
                _LOGGER.debug("%s fehlgeschlagen", name, exc_info=True)
                return None

        host_info = await loop.run_in_executor(None, _maybe_call, get_host_info, "get_host_info")
        supervisor_info = await loop.run_in_executor(
            None, _maybe_call, get_supervisor_info, "get_supervisor_info"
        )
        core_stats = await loop.run_in_executor(
            None, _maybe_call, get_core_stats, "get_core_stats"
        )
        return host_info, supervisor_info, core_stats

    @staticmethod
    def _resolve_hassio_fn(name: str) -> Any:
        """Sucht eine Hassio-Helfer-Funktion in beiden bekannten Pfaden."""
        for module_path in (
            "homeassistant.components.hassio",
            "homeassistant.helpers.hassio",
        ):
            try:
                module = __import__(module_path, fromlist=[name])
            except Exception:  # noqa: BLE001
                continue
            fn = getattr(module, name, None)
            if fn is not None:
                return fn
        return None

    @staticmethod
    def _percent(host_info: dict | None, used_key: str, total_key: str) -> float | None:
        if not host_info:
            return None
        used = host_info.get(used_key)
        total = host_info.get(total_key)
        if used is None or not total:
            return None
        return round(float(used) / float(total) * 100.0, 1)

    def _resolve_ip(self, host_info: dict | None) -> str | None:
        if host_info and host_info.get("ip_address"):
            return host_info["ip_address"]
        api = getattr(self._hass.config, "api", None)
        if api is not None and getattr(api, "local_ip", None):
            return api.local_ip
        return None

    @staticmethod
    def _list_addons(supervisor_info: dict | None) -> list[dict[str, Any]]:
        """Alle installierten Add-ons samt Status/Version/Update (#102).

        Quelle: ``get_supervisor_info(hass)["addons"]`` — je Eintrag traegt
        ``slug, name, version, version_latest, update_available, state`` (auf der
        Test-VM verifiziert). Frueher meldete das Plugin nur die *Namen* der
        **gestarteten** Add-ons; jetzt werden **alle** installierten gemeldet,
        damit das Kundendetail laufende (gruen) von gestoppten (grau)
        unterscheiden kann — der Filter ``state == "started"`` faellt also weg.

        ``status`` ist auf drei UI-Zustaende normalisiert: ``running`` (Supervisor
        ``started``), ``error`` (``error``) und ``stopped`` (alles uebrige —
        ``stopped``/``unknown``/``startup``/...). ``slug`` ist der stabile
        Schluessel, ``name`` der Anzeigename (beide unterscheiden sich, z.B.
        ``core_ssh`` vs. „Terminal & SSH").

        Pro Add-on defensiv: ein kaputter Eintrag (kein dict, gar keine
        Identitaet) wird uebersprungen und reisst die Liste nicht mit.
        """
        if not supervisor_info:
            return []
        # Supervisor-state → normalisierter UI-Status. Nur "started" und "error"
        # werden direkt gemappt; jeder andere Wert gilt als gestoppt.
        status_map = {"started": "running", "error": "error"}
        result: list[dict[str, Any]] = []
        for addon in supervisor_info.get("addons") or []:
            if not isinstance(addon, dict):
                continue
            slug = addon.get("slug")
            name = addon.get("name")
            if not slug and not name:
                continue
            result.append(
                {
                    "slug": slug,
                    "name": name,
                    "status": status_map.get(addon.get("state"), "stopped"),
                    "version": StateReporter._stringify_version(addon.get("version")),
                    "version_latest": StateReporter._stringify_version(
                        addon.get("version_latest")
                    ),
                    "update_available": bool(addon.get("update_available")),
                }
            )
        return result

    def _list_updates(self) -> list[dict[str, Any]]:
        """Alle ``update.*``-Entities als ``updates[]`` fuer die Updates-Unterseite (#103).

        Home Assistant exponiert alles Updatebare — HA Core, OS, Supervisor, jedes
        Add-on und jede HACS-/Custom-Integration — als ``update.*``-Entity (Research
        §1). Getriggert wird spaeter ueber ``update.install`` (siehe update_handler.py);
        diese Methode liefert nur den Anzeige-Snapshot.

        Pro Entity wird gemeldet:
        - ``kind`` ∈ {core, os, supervisor, addon, integration, device} — abgeleitet in
          :meth:`_classify_update` (feste System-Entity-IDs; Add-on am entity_picture;
          Geraete-Firmware an ``device_class=="firmware"``; alles uebrige = Integration,
          faktisch HACS/Custom).
        - ``slug`` — nur bei Add-ons (aus dem entity_picture), fuers Matching mit
          ``addons[]``; sonst ``None``.
        - ``update_available`` — HA-Konvention: State ``"on"`` = Update verfuegbar.
        - ``supported_features`` — Bitmaske, an der das Frontend Versionswahl
          (SPECIFIC_VERSION=2) und Backup-vor-Update (BACKUP=8) festmacht.

        Defensiv pro Entity: ein kaputter State wird uebersprungen und reisst die
        Liste nicht mit (zusaetzlich von ``_safe`` umschlossen).
        """
        result: list[dict[str, Any]] = []
        for st in self._hass.states.async_all("update"):
            try:
                attrs = getattr(st, "attributes", None) or {}
                entity_id = st.entity_id
                kind, slug = self._classify_update(
                    entity_id,
                    attrs.get("entity_picture"),
                    attrs.get("device_class"),
                )
                result.append(
                    {
                        "entity_id": entity_id,
                        "title": (
                            attrs.get("title")
                            or attrs.get("friendly_name")
                            or entity_id
                        ),
                        "kind": kind,
                        "installed_version": self._stringify_version(
                            attrs.get("installed_version")
                        ),
                        "latest_version": self._stringify_version(
                            attrs.get("latest_version")
                        ),
                        "update_available": st.state == "on",
                        "in_progress": bool(attrs.get("in_progress")),
                        "supported_features": int(attrs.get("supported_features") or 0),
                        "release_url": attrs.get("release_url"),
                        "slug": slug,
                    }
                )
            except Exception:  # noqa: BLE001 — ein kaputter State darf die Liste nicht mitreissen
                _LOGGER.debug("update-Entity uebersprungen", exc_info=True)
        return result

    @staticmethod
    def _classify_update(
        entity_id: str, entity_picture: Any, device_class: Any = None
    ) -> tuple[str, str | None]:
        """Leitet ``(kind, slug)`` einer ``update.*``-Entity ab.

        - HA Core/OS/Supervisor: feste Entity-IDs (:data:`_SYSTEM_UPDATE_KINDS`).
        - Add-on: ``entity_picture`` == ``/api/hassio/addons/<slug>/icon`` →
          ``("addon", slug)``.
        - Geraete-Firmware: ``device_class == "firmware"`` → ``("device", None)``.
          Shelly/ZHA/ESPHome/Tuya legen pro Geraet eine update-Entity fuer die
          *Geraete-Firmware* an — das ist KEINE Integration (read-only in der UI).
        - sonst: ``("integration", None)`` — faktisch HACS/Custom, da Core-
          Integrationen keine eigene update-Entity fuehren (Research §4).

        Reihenfolge ist sicher: die vier Quellen sind disjunkt (System-Entities,
        Add-ons und Geraete-Firmware tragen jeweils ihren eigenen, exklusiven Marker).
        """
        system_kind = _SYSTEM_UPDATE_KINDS.get(entity_id)
        if system_kind is not None:
            return system_kind, None
        if isinstance(entity_picture, str):
            match = _ADDON_PICTURE_RE.search(entity_picture)
            if match:
                return "addon", match.group("slug")
        if (
            isinstance(device_class, str)
            and device_class.lower() == _UPDATE_DEVICE_CLASS_FIRMWARE
        ):
            return "device", None
        return "integration", None
