"""Arming state of cameras, NVR channels and hub detectors (#293)."""

from __future__ import annotations

from typing import Any

import pytest

from custom_components.ajax._camera_arming import (
    arm_in_night_mode,
    channel_group_name,
    device_group_name,
    is_channel_armed,
    is_device_armed,
    security_mode,
)
from custom_components.ajax.devices import get_device_handler
from custom_components.ajax.devices.video_edge import VideoEdgeHandler
from custom_components.ajax.models import (
    AjaxDevice,
    AjaxGroup,
    AjaxSpace,
    AjaxVideoEdge,
    DeviceType,
    GroupState,
    SecurityState,
    VideoEdgeType,
)


def _channel(
    channel_id: str = "ch-0",
    night: bool | None = True,
    group_id: str | None = None,
    source_ve: str | None = None,
) -> dict[str, Any]:
    channel: dict[str, Any] = {"id": channel_id, "name": channel_id}
    settings: dict[str, Any] = {"roomId": "room-1"}
    if night is not None:
        settings["armInNightMode"] = night
    if group_id:
        settings["groupId"] = group_id
    channel["spaceSettings"] = settings
    if source_ve:
        channel["sourceAliases"] = {
            "sources": [{"sourceType": "PRIMARY", "type": "NVR", "videoEdgeId": source_ve, "channelId": channel_id}]
        }
    return channel


def _space(state: SecurityState, hub_state: str = "") -> AjaxSpace:
    space = AjaxSpace(id="s1", name="Home", security_state=state)
    space.hub_details = {"state": hub_state} if hub_state else {}
    return space


@pytest.mark.parametrize(
    ("state", "hub_state", "night", "expected"),
    [
        (SecurityState.ARMED, "ARMED", False, True),
        (SecurityState.DISARMED, "DISARMED", True, False),
        (SecurityState.NIGHT_MODE, "DISARMED_NIGHT_MODE_ON", True, True),
        # The reporter's case: a camera left out of night mode is not armed at night.
        (SecurityState.NIGHT_MODE, "DISARMED_NIGHT_MODE_ON", False, False),
        # Night mode on top of a full arming arms every camera.
        (SecurityState.NIGHT_MODE, "ARMED_NIGHT_MODE_ON", False, True),
        (SecurityState.NONE, "", True, None),
    ],
)
def test_channel_follows_the_space_and_its_night_mode_setting(
    state: SecurityState, hub_state: str, night: bool, expected: bool | None
) -> None:
    assert is_channel_armed(_space(state, hub_state), _channel(night=night)) is expected


def test_channel_of_an_armed_group_is_armed_when_the_space_is_partially_armed() -> None:
    space = _space(SecurityState.PARTIALLY_ARMED, "PARTIALLY_ARMED")
    space.groups["g1"] = AjaxGroup(id="g1", name="Garden", space_id="s1", state=GroupState.ARMED)
    space.groups["g2"] = AjaxGroup(id="g2", name="House", space_id="s1", state=GroupState.DISARMED)
    assert is_channel_armed(space, _channel(night=False, group_id="g1")) is True
    assert is_channel_armed(space, _channel(night=False, group_id="g2")) is False
    assert channel_group_name(space, _channel(group_id="g1")) == "Garden"
    assert security_mode(space) == "partially_armed"


def test_security_mode_names_the_mode_in_force() -> None:
    assert security_mode(_space(SecurityState.ARMED)) == "armed"
    assert security_mode(_space(SecurityState.NIGHT_MODE, "DISARMED_NIGHT_MODE_ON")) == "night_mode"
    assert security_mode(_space(SecurityState.NIGHT_MODE, "ARMED_NIGHT_MODE_ON")) == "armed"
    assert security_mode(_space(SecurityState.DISARMED)) == "disarmed"
    assert security_mode(_space(SecurityState.NONE)) is None


def test_missing_or_malformed_settings_are_not_guessed() -> None:
    assert arm_in_night_mode({"id": "c"}) is None
    assert arm_in_night_mode({"spaceSettings": {"armInNightMode": "yes"}}) is None
    assert arm_in_night_mode(None) is None


def _sensors(ve: AjaxVideoEdge, space: AjaxSpace) -> dict[str, dict[str, Any]]:
    return {s["key"]: s for s in VideoEdgeHandler(ve, space.video_edges).get_binary_sensors()}


def test_a_camera_gets_its_armed_and_night_mode_sensors() -> None:
    cam = AjaxVideoEdge("cam1", "Terrace", "s1", VideoEdgeType.MINIDOME, connection_state="ONLINE")
    cam.channels = [_channel(night=False)]
    space = _space(SecurityState.NIGHT_MODE, "DISARMED_NIGHT_MODE_ON")
    space.video_edges["cam1"] = cam

    sensors = _sensors(cam, space)
    assert sensors["armed"]["space_value_fn"](space) is False
    assert sensors["armed"]["space_attributes_fn"](space) == {"security_mode": "night_mode", "group": None}
    assert sensors["armed_in_night_mode"]["value_fn"]() is False
    assert sensors["armed_in_night_mode"]["entity_category"] == "diagnostic"

    # The value follows the channel data refreshed by the coordinator.
    cam.channels = [_channel(night=True)]
    assert sensors["armed"]["space_value_fn"](space) is True


def test_no_arming_sensor_without_the_setting() -> None:
    cam = AjaxVideoEdge("cam1", "Terrace", "s1", VideoEdgeType.MINIDOME)
    cam.channels = [_channel(night=None)]
    space = _space(SecurityState.ARMED)
    space.video_edges["cam1"] = cam
    assert not {"armed", "armed_in_night_mode"} & set(_sensors(cam, space))


def test_nvr_only_gets_sensors_for_its_third_party_channels() -> None:
    nvr = AjaxVideoEdge("nvr1", "NVR", "s1", VideoEdgeType.NVR)
    nvr.channels = [
        _channel("cam-ch", night=True, source_ve="cam1"),  # Ajax camera: has its own sensors
        _channel("third-ch", night=False, source_ve="nvr1"),
    ]
    space = _space(SecurityState.ARMED)
    space.video_edges["nvr1"] = nvr
    keys = set(_sensors(nvr, space))
    assert {"armed_third-ch", "armed_in_night_mode_third-ch"} <= keys
    assert not {"armed_cam-ch", "armed_in_night_mode_cam-ch"} & keys


def test_entity_reads_the_space_for_the_arming_state() -> None:
    from unittest.mock import MagicMock

    from homeassistant.const import EntityCategory

    from custom_components.ajax.binary_sensor import AjaxVideoEdgeBinarySensor

    cam = AjaxVideoEdge("cam1", "Terrace", "s1", VideoEdgeType.MINIDOME, connection_state="ONLINE")
    cam.channels = [_channel(night=False)]
    space = _space(SecurityState.ARMED, "ARMED")
    space.video_edges["cam1"] = cam
    coord = MagicMock()
    coord.entry_id = "entry"
    coord.get_space.return_value = space
    sensors = _sensors(cam, space)

    armed = AjaxVideoEdgeBinarySensor(coord, "s1", "cam1", "armed", sensors["armed"])
    armed._get_video_edge = lambda: cam  # type: ignore[method-assign]
    assert armed.is_on is True
    assert armed.extra_state_attributes == {"security_mode": "armed", "group": None}
    coord.get_space.return_value = None
    assert armed.is_on is None

    night = AjaxVideoEdgeBinarySensor(coord, "s1", "cam1", "armed_in_night_mode", sensors["armed_in_night_mode"])
    assert night._attr_entity_category is EntityCategory.DIAGNOSTIC


# Hub detectors (motion, opening...) follow the same rules, plus their own
# bypass and "always active" settings.


def _detector(
    night: bool = False, always_active: bool = False, bypassed: bool = False, group_id: str | None = None
) -> AjaxDevice:
    device = AjaxDevice(
        id="d1", name="Hall", type=DeviceType.MOTION_DETECTOR, space_id="s1", hub_id="h1", group_id=group_id
    )
    device.bypassed = bypassed
    device.attributes.update({"night_mode_arm": night, "always_active": always_active})
    return device


def _detector_sensors(device: AjaxDevice) -> dict[str, dict[str, Any]]:
    handler_class = get_device_handler(device)
    assert handler_class is not None
    return {s["key"]: s for s in handler_class(device).get_binary_sensors()}


@pytest.mark.parametrize(
    ("state", "hub_state", "detector", "expected"),
    [
        (SecurityState.ARMED, "ARMED", {}, True),
        (SecurityState.DISARMED, "DISARMED", {"night": True}, False),
        (SecurityState.NIGHT_MODE, "DISARMED_NIGHT_MODE_ON", {"night": True}, True),
        (SecurityState.NIGHT_MODE, "DISARMED_NIGHT_MODE_ON", {"night": False}, False),
        (SecurityState.DISARMED, "DISARMED", {"always_active": True}, True),
        (SecurityState.ARMED, "ARMED", {"bypassed": True}, False),
        (SecurityState.NONE, "", {}, None),
    ],
)
def test_detector_follows_the_space_and_its_own_settings(
    state: SecurityState, hub_state: str, detector: dict[str, bool], expected: bool | None
) -> None:
    assert is_device_armed(_space(state, hub_state), _detector(**detector)) is expected


def test_detector_of_an_armed_group_is_armed() -> None:
    space = _space(SecurityState.PARTIALLY_ARMED, "PARTIALLY_ARMED")
    space.groups["g1"] = AjaxGroup(id="g1", name="Garage", space_id="s1", state=GroupState.ARMED)
    space.groups["g2"] = AjaxGroup(id="g2", name="House", space_id="s1", state=GroupState.DISARMED)
    assert is_device_armed(space, _detector(group_id="g1")) is True
    assert is_device_armed(space, _detector(group_id="g2")) is False
    assert device_group_name(space, _detector(group_id="g1")) == "Garage"


def test_detector_gets_an_armed_sensor_that_reads_the_space() -> None:
    device = _detector(night=False)
    space = _space(SecurityState.NIGHT_MODE, "DISARMED_NIGHT_MODE_ON")
    space.devices["d1"] = device
    armed = _detector_sensors(device)["armed"]
    assert armed["space_value_fn"](space) is False
    assert armed["space_attributes_fn"](space) == {"security_mode": "night_mode", "group": None}
    device.attributes["night_mode_arm"] = True
    assert armed["space_value_fn"](space) is True


def test_no_armed_sensor_for_a_detector_without_the_night_setting() -> None:
    device = _detector()
    del device.attributes["night_mode_arm"]
    assert "armed" not in _detector_sensors(device)


def test_detector_entity_reads_the_space_for_the_arming_state() -> None:
    from unittest.mock import MagicMock

    from custom_components.ajax.binary_sensor import AjaxBinarySensor

    device = _detector()
    space = _space(SecurityState.ARMED, "ARMED")
    space.devices["d1"] = device
    coord = MagicMock()
    coord.entry_id = "entry"
    coord.get_space.return_value = space
    entity = AjaxBinarySensor(coord, "s1", "d1", "armed", _detector_sensors(device)["armed"])
    assert entity.is_on is True
    assert entity.extra_state_attributes == {"security_mode": "armed", "group": None}
