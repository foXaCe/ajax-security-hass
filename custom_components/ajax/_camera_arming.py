"""Arming state of a video channel (Ajax camera or NVR channel).

The API gives each channel a ``spaceSettings`` block with its security group
and whether it is armed in night mode (``armInNightMode``), but no arming
state of its own: it follows the space, like a hub detector. These pure
helpers derive it from the space state, so a camera left out of night mode
no longer reads as armed at night (Issue #293).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .models import GroupState, SecurityState

if TYPE_CHECKING:
    from .models import AjaxSpace

MODE_ARMED = "armed"
MODE_NIGHT = "night_mode"
MODE_PARTIALLY_ARMED = "partially_armed"
MODE_DISARMED = "disarmed"


def channel_space_settings(channel: Any) -> dict[str, Any]:
    """Return the channel's ``spaceSettings``, or an empty dict."""
    if not isinstance(channel, dict):
        return {}
    settings = channel.get("spaceSettings")
    return settings if isinstance(settings, dict) else {}


def arm_in_night_mode(channel: Any) -> bool | None:
    """Return the channel's "armed in night mode" setting, None if not reported."""
    value = channel_space_settings(channel).get("armInNightMode")
    return value if isinstance(value, bool) else None


def channel_group_id(channel: Any) -> str | None:
    """Return the security group the channel belongs to, if any."""
    value = channel_space_settings(channel).get("groupId")
    return value if isinstance(value, str) and value else None


def _fully_armed(space: AjaxSpace) -> bool:
    if space.security_state == SecurityState.ARMED:
        return True
    # Night mode on top of a full arming is reported as NIGHT_MODE; the raw hub
    # state still starts with ARMED in that case.
    hub_state = str(space.hub_details.get("state") or "").upper()
    return space.security_state == SecurityState.NIGHT_MODE and hub_state.startswith("ARMED")


def security_mode(space: AjaxSpace) -> str | None:
    """Return the security mode in force: armed, night_mode, partially_armed or disarmed."""
    if _fully_armed(space):
        return MODE_ARMED
    if space.security_state == SecurityState.NIGHT_MODE:
        return MODE_NIGHT
    if space.security_state == SecurityState.PARTIALLY_ARMED:
        return MODE_PARTIALLY_ARMED
    if space.security_state == SecurityState.DISARMED:
        return MODE_DISARMED
    return None


def is_channel_armed(space: AjaxSpace, channel: Any) -> bool | None:
    """Return whether the channel is armed now, None while the space state is unknown."""
    mode = security_mode(space)
    group_id = channel_group_id(channel)
    group = space.groups.get(group_id) if group_id else None
    if group is not None and group.state == GroupState.ARMED:
        return True
    if mode == MODE_ARMED:
        return True
    if mode == MODE_NIGHT:
        return arm_in_night_mode(channel) is True
    if mode is None:
        return None
    return False


def channel_group_name(space: AjaxSpace, channel: Any) -> str | None:
    """Return the name of the channel's security group, if known."""
    group_id = channel_group_id(channel)
    group = space.groups.get(group_id) if group_id else None
    return group.name if group is not None else None
