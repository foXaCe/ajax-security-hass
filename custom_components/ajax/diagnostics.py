"""Diagnostics support for Ajax."""

from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntry

from . import AjaxConfigEntry
from ._log_redaction import MAC_PATTERN, normalize_mac
from ._raw_inventory import async_collect_raw_inventory
from .const import CONF_AUTH_MODE, DOMAIN

_LOGGER = logging.getLogger(__name__)

# The diagnostics download fails silently past 60 seconds. With many devices
# the detail calls alone can take longer, as the API client is rate-limited.
DIAGNOSTICS_DETAIL_BUDGET_SECONDS = 35.0
# Every API call of the dump, list calls included, stops here, leaving the
# rest of the 60 seconds for the redaction and the download itself (#282).
DIAGNOSTICS_TOTAL_BUDGET_SECONDS = 45.0

# Read the integration version straight from the manifest so the value
# stays accurate across releases without a second source of truth.
_MANIFEST_VERSION: str | None = None


def _integration_version() -> str:
    global _MANIFEST_VERSION  # noqa: PLW0603
    if _MANIFEST_VERSION is None:
        try:
            manifest = json.loads((Path(__file__).parent / "manifest.json").read_text())
            _MANIFEST_VERSION = str(manifest.get("version", "unknown"))
        except (OSError, ValueError):
            _MANIFEST_VERSION = "unknown"
    return _MANIFEST_VERSION


def _seconds_since(epoch: float | None) -> float | None:
    """Return ``time.time() - epoch`` (or None when ``epoch`` is falsy)."""
    if not epoch:
        return None
    return round(time.time() - epoch, 1)


def _runtime_snapshot(coordinator: Any) -> dict[str, Any]:
    """Pure-Python view of the coordinator's runtime state (no IO)."""
    update_interval = coordinator.update_interval.total_seconds() if coordinator.update_interval else None
    last_exception = getattr(coordinator, "last_exception", None)
    return {
        "integration_version": _integration_version(),
        "auth_mode": coordinator.config_entry.data.get(CONF_AUTH_MODE) if coordinator.config_entry else None,
        "last_update_success": coordinator.last_update_success,
        "last_exception": repr(last_exception) if last_exception else None,
        "update_interval_seconds": update_interval,
        "cycle_counter": coordinator._cycle_counter,
        "consecutive_auth_errors": coordinator._consecutive_auth_errors,
        "seconds_since_last_metadata_refresh": _seconds_since(coordinator._last_metadata_refresh),
        "spaces": len(coordinator.account.spaces) if coordinator.account else 0,
    }


def _sqs_connected(sqs_client: Any) -> bool:
    """Whether the SQS receiver thread is alive and holds a queue URL.

    ``AjaxSQSClient`` exposes no ``is_connected`` accessor, so derive the
    connection state from its existing attributes (mirroring the logic of
    ``AjaxSSEClient.is_connected``).
    """
    if sqs_client is None:
        return False
    thread = getattr(sqs_client, "_thread", None)
    queue_url = getattr(sqs_client, "_queue_url", None)
    return thread is not None and thread.is_alive() and queue_url is not None


def _connectivity_snapshot(coordinator: Any) -> dict[str, Any]:
    """SSE / SQS / ONVIF connection status without touching the network."""
    sse = coordinator.sse_manager
    sqs = coordinator.sqs_manager
    onvif = getattr(coordinator, "onvif_manager", None)

    sse_client = sse.sse_client if sse else None
    sqs_client = sqs.sqs_client if sqs else None
    return {
        "sse": {
            "enabled": sse is not None,
            "connected": bool(getattr(sse_client, "is_connected", False)) if sse_client else False,
        },
        "sqs": {
            "enabled": sqs is not None,
            "connected": _sqs_connected(sqs_client),
            "seconds_since_last_event": _seconds_since(getattr(sqs, "_last_event_time", None)) if sqs else None,
        },
        "onvif": {
            "configured_count": len(onvif._clients) if onvif else 0,
            "connected_count": onvif.connected_count if onvif else 0,
        },
    }


def _cache_snapshot(coordinator: Any) -> dict[str, Any]:
    """Sizes of the short-TTL API caches (per-hub + per-space)."""
    api = coordinator.api
    return {
        "devices_cache_entries": len(getattr(api, "_devices_cache", {}) or {}),
        "devices_cache_ttl_seconds": getattr(api, "_devices_cache_ttl", None),
        "space_cache_entries": len(getattr(api, "_space_cache", {}) or {}),
        "space_cache_ttl_seconds": getattr(api, "_space_cache_ttl", None),
    }


def _spaces_summary(coordinator: Any) -> list[dict[str, Any]]:
    """Per-space counts (devices / video_edges / smart_locks / groups).

    No hub_id, room names or device names — those land in the redacted
    ``ajax_data`` section so we keep this summary leak-free.
    """
    if not coordinator.account:
        return []
    summary = []
    for space in coordinator.account.spaces.values():
        summary.append(
            {
                "security_state": space.security_state.value if space.security_state else None,
                "group_mode_enabled": space.group_mode_enabled,
                "devices": len(space.devices),
                "video_edges": len(space.video_edges),
                "smart_locks": len(space.smart_locks),
                "groups": len(space.groups),
                "recent_events": len(space.recent_events),
            }
        )
    return summary


TO_REDACT = {
    "email",
    "password",
    "totp_secret",
    "ajax_user_id",
    "proxy_url",
    "aws_access_key_id",
    "aws_secret_access_key",
    "queue_name",
    "api_key",
    "apiKey",
    "rtsp_username",
    "rtsp_password",
    "sessionToken",
    "refreshToken",
    "refresh_token",
    "session_token",
    "userId",
    "user_id",
    "sse_url",
    "sseUrl",
    "serial_number",
    "serialNumber",
    "hub_id",
    "hubId",
    "mac_address",
    "macAddress",
    "mac",
    "ip_address",
    "ipAddress",
    "ip",
    "address",
    "ssid",
    "gateway",
    "netmask",
    "dns",
    "networkInterface",
    "discovered_macs",
    "X-Api-Key",
    "X-Session-Token",
    "Authorization",
}


# Field names alone are not enough: NVR channel ids embed the camera MAC
# (``<token>-<MAC>-0``), so MAC addresses are also masked inside values (#282).
_MAC_IN_TEXT = re.compile(MAC_PATTERN)
_MAC_FIELDS = {"mac", "mac_address", "macaddress", "discovered_macs"}


def _collect_macs(data: Any, found: set[str]) -> None:
    """Collect the MACs held by MAC fields, to mask them wherever they reappear."""
    if isinstance(data, dict):
        for key, value in data.items():
            if str(key).lower() in _MAC_FIELDS:
                for item in value if isinstance(value, (list, tuple, set)) else [value]:
                    if isinstance(item, str) and _MAC_IN_TEXT.fullmatch(item):
                        found.add(normalize_mac(item))
            _collect_macs(value, found)
    elif isinstance(data, (list, tuple, set)):
        for item in data:
            _collect_macs(item, found)


def redact_ajax_data(data: Any) -> Any:
    """Redact sensitive fields, and MAC addresses embedded in any other value.

    Each MAC gets a stable ``**MAC_n**`` placeholder within one export, so that
    entries sharing a camera can still be matched without exposing the address.
    """
    known: set[str] = set()
    _collect_macs(data, known)
    placeholders: dict[str, str] = {}

    def placeholder(match: re.Match[str]) -> str:
        return placeholders.setdefault(normalize_mac(match.group(0)), f"**MAC_{len(placeholders) + 1}**")

    # Known MACs are matched even when glued to other hexadecimal characters.
    known_pattern = (
        re.compile("|".join("[:-]?".join(mac[i : i + 2] for i in range(0, 12, 2)) for mac in sorted(known)), re.I)
        if known
        else None
    )

    def mask(value: Any) -> Any:
        if isinstance(value, str):
            if known_pattern:
                value = known_pattern.sub(placeholder, value)
            return _MAC_IN_TEXT.sub(placeholder, value)
        if isinstance(value, dict):
            return {mask(key): mask(item) for key, item in value.items()}
        if isinstance(value, (list, tuple, set)):
            return [mask(item) for item in value]
        return value

    return mask(async_redact_data(data, TO_REDACT))


async def get_ajax_raw_data(
    hass: HomeAssistant, entry: AjaxConfigEntry, device: DeviceEntry | None = None
) -> dict[str, Any]:
    """Get fresh raw data from all devices."""

    coordinator = entry.runtime_data

    # Device identifiers are namespaced f"{entry_id}_{ajax_id}" (schema v1.3);
    # strip the prefix so it matches the bare Ajax ids compared against below.
    target_device_id = (
        next(
            (
                str(value).removeprefix(f"{coordinator.entry_id}_")
                for domain, value in device.identifiers
                if domain == DOMAIN
            ),
            None,
        )
        if device is not None
        else None
    )

    timings: dict[str, float] = {}
    if coordinator.account:
        started = time.monotonic()
        inventory = await async_collect_raw_inventory(
            coordinator,
            target_device_id,
            detail_budget=DIAGNOSTICS_DETAIL_BUDGET_SECONDS,
            total_budget=DIAGNOSTICS_TOTAL_BUDGET_SECONDS,
            # The enriched hub list is enough for the whole install; a single
            # device still gets its detail call.
            device_details=target_device_id is not None,
        )
        timings = {**inventory["timings"], "api_total": round(time.monotonic() - started, 1)}
        all_devices = inventory["devices"]
        all_cameras = inventory["cameras"]
        all_video_edges = inventory["video_edges"]
        hub_count = inventory["hub_count"]

        type_counts: dict[str, int] = {}
        for device_data in all_devices:
            dtype = device_data.get("deviceType", "unknown")
            type_counts[dtype] = type_counts.get(dtype, 0) + 1
        type_list = dict(sorted(type_counts.items()))

        summary = {
            "hubs": hub_count,
            "devices": len(all_devices),
            "cameras": len(all_cameras),
            "video_edges": len(all_video_edges),
            "device_types": type_list,
            "details_skipped": inventory["details_skipped"],
            "lists_skipped": inventory["lists_skipped"],
        }
    else:
        all_devices = []
        all_cameras = []
        all_video_edges = []
        summary = {
            "hubs": 0,
            "devices": 0,
            "cameras": 0,
            "video_edges": 0,
            "device_types": {},
            "details_skipped": 0,
            "lists_skipped": 0,
        }

    return {
        "devices": all_devices,
        "cameras": all_cameras,
        "video_edges": all_video_edges,
        "summary": summary,
        "timings": timings,
    }


def _redact_timed(ajax_data: dict[str, Any]) -> dict[str, Any]:
    """Redact the dump and add the time the redaction took to its timings."""
    started = time.monotonic()
    redacted: dict[str, Any] = redact_ajax_data(ajax_data)
    if isinstance(redacted.get("timings"), dict):
        redacted["timings"]["redaction"] = round(time.monotonic() - started, 1)
    return redacted


def _runtime_diagnostics(coordinator: Any) -> dict[str, Any]:
    """The bundle of zero-IO snapshots — the part useful for triage.

    Lives alongside the heavy ``ajax_data`` dump so the user can grab a
    cheap diag without re-hitting the Ajax API.
    """
    return {
        "runtime": _runtime_snapshot(coordinator),
        "connectivity": _connectivity_snapshot(coordinator),
        "stats": dict(coordinator.stats),
        "cache": _cache_snapshot(coordinator),
        "spaces": _spaces_summary(coordinator),
    }


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: AjaxConfigEntry) -> dict[str, Any]:
    """Return diagnostics for a config entry."""

    coordinator = entry.runtime_data
    ajax_data = await get_ajax_raw_data(hass, entry)

    return {
        "config_entry_data": async_redact_data(entry.data, TO_REDACT),
        "diagnostics": _runtime_diagnostics(coordinator),
        "ajax_data": _redact_timed(ajax_data),
    }


async def async_get_device_diagnostics(
    hass: HomeAssistant, entry: AjaxConfigEntry, device: DeviceEntry
) -> dict[str, Any]:
    """Return diagnostics for a specific device."""

    coordinator = entry.runtime_data
    device_info = {
        "manufacturer": device.manufacturer,
        "model": device.model,
        "model_id": device.model_id,
        "serial_number": device.serial_number,
        "firmware_version": device.sw_version,
        "hardware_version": device.hw_version,
    }

    ajax_data = await get_ajax_raw_data(hass, entry, device)

    return {
        "device_info": async_redact_data(device_info, TO_REDACT),
        "config_entry_data": async_redact_data(entry.data, TO_REDACT),
        "diagnostics": _runtime_diagnostics(coordinator),
        "ajax_data": _redact_timed(ajax_data),
    }
