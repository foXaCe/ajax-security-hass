"""Shared raw-devices collection for diagnostics and the dump service.

Both ``diagnostics.get_ajax_raw_data`` and ``_services.handle_get_raw_devices``
walk the same triple loop over ``coordinator.account.spaces`` — devices,
cameras and video edges, each with a light "list" call followed by a "detail"
call per item (falling back to the light summary on failure). This module is
the single place that traversal lives; callers only differ in whether they
filter by a single device id and how they aggregate/format the result.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from functools import partial
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from .coordinator import AjaxDataCoordinator

_LOGGER = logging.getLogger(__name__)


class _DetailBudget:
    """Time left for the API calls of a diagnostics dump.

    The detail calls, which the API rate-limits, stop at the detail deadline;
    every call, list calls included, stops at the total deadline.
    """

    def __init__(self, detail_seconds: float | None, total_seconds: float | None = None) -> None:
        now = asyncio.get_running_loop().time()
        self._total = None if total_seconds is None else now + total_seconds
        detail = None if detail_seconds is None else now + detail_seconds
        deadlines = [d for d in (detail, self._total) if d is not None]
        self._detail = min(deadlines) if deadlines else None
        self.skipped = 0
        self.lists_skipped = 0

    @staticmethod
    async def _within(deadline: float | None, call: Callable[[], Awaitable[Any]]) -> tuple[bool, Any]:
        """Run ``call`` until ``deadline``; ``(False, None)`` if the time is over."""
        if deadline is not None and asyncio.get_running_loop().time() >= deadline:
            return False, None
        try:
            async with asyncio.timeout_at(deadline) as timeout:
                return True, await call()
        except TimeoutError:
            if not timeout.expired():
                raise  # the call's own timeout, handled by the caller
            return False, None

    async def fetch(self, call: Callable[[], Awaitable[dict[str, Any]]], summary: dict[str, Any]) -> dict[str, Any]:
        """Return the details, or ``summary`` once the time is over."""
        done, result = await self._within(self._detail, call)
        if not done:
            self.skipped += 1
            return summary
        return cast(dict[str, Any], result)

    async def fetch_list(self, call: Callable[[], Awaitable[list[dict[str, Any]]]]) -> list[dict[str, Any]]:
        """Return the list, or an empty one once the total time is over."""
        done, result = await self._within(self._total, call)
        if not done:
            self.lists_skipped += 1
            return []
        return cast(list[dict[str, Any]], result)


async def async_collect_raw_inventory(
    coordinator: AjaxDataCoordinator,
    target_device_id: str | None = None,
    detail_budget: float | None = None,
    total_budget: float | None = None,
    device_details: bool = True,
) -> dict[str, Any]:
    """Fetch full raw payloads for devices, cameras and video edges.

    ``target_device_id`` filters devices and cameras; video edges are always
    returned in full (parity with the historical diagnostics behaviour).

    ``detail_budget`` bounds, in seconds, the time spent on the detail calls of
    devices and cameras; past it, the light summaries are returned instead.
    ``total_budget`` bounds every API call, list calls included; a list that
    could not be fetched in time is left out and counted in ``lists_skipped``.

    ``device_details=False`` keeps the devices as the hub list returns them,
    already enriched, without one detail call per device: on an install of a
    few dozen devices those calls alone take most of the API rate limit.

    Returns ``{"devices": [...], "cameras": [...], "video_edges": [...],
    "hub_count": int, "details_skipped": int, "lists_skipped": int,
    "timings": {phase: seconds}}``.
    """
    budget = _DetailBudget(detail_budget, total_budget)
    loop = asyncio.get_running_loop()
    timings: dict[str, float] = {}
    phase_start = loop.time()

    def _phase_done(name: str) -> None:
        nonlocal phase_start
        now = loop.time()
        timings[name] = round(now - phase_start, 1)
        phase_start = now

    all_devices: list[dict[str, Any]] = []
    all_cameras: list[dict[str, Any]] = []
    all_video_edges: list[dict[str, Any]] = []
    hub_count = 0

    if not coordinator.account:
        return {
            "devices": all_devices,
            "cameras": all_cameras,
            "video_edges": all_video_edges,
            "hub_count": hub_count,
            "details_skipped": 0,
            "lists_skipped": 0,
            "timings": timings,
        }

    # Fetch video edges for each space (requires real_space_id),
    # first: one call per space, not subject to the budget
    for _space_id, space in coordinator.account.spaces.items():
        real_space_id = space.real_space_id
        if real_space_id:
            try:
                video_edges_list = await budget.fetch_list(
                    partial(coordinator.api.async_get_video_edges, real_space_id)
                )
                all_video_edges.extend(video_edges_list)
            except Exception as err:
                _LOGGER.warning(
                    "Failed to get video edges for space %s: %s",
                    real_space_id,
                    err,
                )

    _phase_done("video_edges")

    for _space_id, space in coordinator.account.spaces.items():
        hub_id = space.hub_id
        if hub_id:
            hub_count += 1
            try:
                # First get the device list (enriched)
                devices_list = await budget.fetch_list(partial(coordinator.api.async_get_devices, hub_id))
                # Then get full details for each device
                for device_summary in devices_list:
                    device_id = device_summary.get("id")
                    if target_device_id is not None and target_device_id != device_id:
                        continue
                    if device_id and not device_details:
                        all_devices.append(device_summary)
                    elif device_id:
                        try:
                            full_device = await budget.fetch(
                                partial(coordinator.api.async_get_device, hub_id, device_id), device_summary
                            )
                            all_devices.append(full_device)
                        except Exception as dev_err:
                            _LOGGER.warning(
                                "Failed to get device %s: %s",
                                device_id,
                                dev_err,
                            )
                            all_devices.append(device_summary)
            except Exception as err:
                _LOGGER.error("Failed to get devices for hub %s: %s", hub_id, err)

    _phase_done("devices")

    # Fetch cameras for each hub (same pattern as devices)
    for _space_id, space in coordinator.account.spaces.items():
        hub_id = space.hub_id
        if hub_id:
            try:
                cameras_list = await budget.fetch_list(partial(coordinator.api.async_get_cameras, hub_id))
                for camera_summary in cameras_list:
                    camera_id = camera_summary.get("id")
                    if target_device_id is not None and target_device_id != camera_id:
                        continue
                    if camera_id:
                        try:
                            full_camera = await budget.fetch(
                                partial(coordinator.api.async_get_camera, hub_id, camera_id), camera_summary
                            )
                            all_cameras.append(full_camera)
                        except Exception as cam_err:
                            _LOGGER.warning(
                                "Failed to get camera %s: %s",
                                camera_id,
                                cam_err,
                            )
                            all_cameras.append(camera_summary)
            except Exception as err:
                _LOGGER.warning("Failed to get cameras for hub %s: %s", hub_id, err)

    _phase_done("cameras")
    if budget.lists_skipped:
        _LOGGER.warning("Diagnostics: %d list call(s) skipped, out of time", budget.lists_skipped)

    return {
        "devices": all_devices,
        "cameras": all_cameras,
        "video_edges": all_video_edges,
        "hub_count": hub_count,
        "details_skipped": budget.skipped,
        "lists_skipped": budget.lists_skipped,
        "timings": timings,
    }
