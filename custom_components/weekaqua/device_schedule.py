"""Compile weekly schedule steps to a WEK light's daily timer."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import date, datetime, time, timedelta
import logging
from typing import TYPE_CHECKING, Any

import voluptuous as vol

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import CHANNELS, CMD_SIMPLE_SCHEDULE, MAX_LEVEL, clock_cmd, levels_cmd, limit_power

if TYPE_CHECKING:
    from .device import WeekAquaDevice

_LOGGER = logging.getLogger(__name__)
MODE_HA = "home_assistant"
MODE_DEVICE = "device"
PROFILES = ("weekdays", "weekend")
RAMP_MINUTES = (0, 30, 60, 90, 120, 150)
DEFAULT_PROFILE = {"on": "09:00", "off": "21:00", "ramp": 0, "red": 25, "green": 25, "blue": 25, "uv": 0}


def _minute(value: str) -> int:
    hour, minute = map(int, value.split(":"))
    return hour * 60 + minute


def _validate_profile(profile: dict[str, Any]) -> dict[str, Any]:
    if profile["off"] == "00:00":
        profile = {**profile, "off": "24:00"}
    if _minute(profile["on"]) >= _minute(profile["off"]):
        raise vol.Invalid("the device schedule must end after it starts on the same day")
    return profile


_TIME = vol.Match(r"(?:[01]\d|2[0-3]):[0-5]\d\Z")
PROFILE_SCHEMA = vol.All(
    vol.Schema({
        vol.Required("on"): _TIME,
        vol.Required("off"): vol.Any(_TIME, "24:00"),
        vol.Required("ramp"): vol.All(vol.Coerce(int), vol.In(RAMP_MINUTES)),
        **{vol.Required(channel): vol.All(vol.Coerce(int), vol.Range(min=0, max=100)) for channel in CHANNELS},
    }),
    _validate_profile,
)

_DAYS = vol.All([vol.All(vol.Coerce(int), vol.Range(min=0, max=6))], vol.Length(min=1, max=7), lambda days: sorted(set(days)))
_STEP = vol.Any(
    vol.Schema({
        vol.Required("action"): "on", vol.Required("time"): _TIME, vol.Required("days"): _DAYS,
        vol.Required("ramp"): vol.All(vol.Coerce(int), vol.In(RAMP_MINUTES)),
        **{vol.Required(channel): vol.All(vol.Coerce(int), vol.Range(min=0, max=100)) for channel in CHANNELS},
    }),
    vol.Schema({vol.Required("action"): "off", vol.Required("time"): vol.Any(_TIME, "24:00"), vol.Required("days"): _DAYS}),
)
_DARK_DAY = {"on": "00:00", "off": "24:00", "ramp": 0, **dict.fromkeys(CHANNELS, 0)}


def daily_profiles(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One On/Off pair per day; an empty day runs with all channels off."""
    daily = []
    for day in range(7):
        today = [step for step in steps if day in step["days"]]
        if not today:
            daily.append(dict(_DARK_DAY))
            continue
        pair = {step["action"]: step for step in today}
        if len(today) != 2 or pair.keys() != {"on", "off"}:
            raise vol.Invalid(f"Day {day + 1} needs exactly one On and one Off step")
        on, off = pair["on"], pair["off"]
        daily.append(PROFILE_SCHEMA({
            "on": on["time"], "off": off["time"], "ramp": on["ramp"],
            **{channel: on[channel] for channel in CHANNELS},
        }))
    return daily


def _validate_steps(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    daily_profiles(steps)
    return steps


STEPS_SCHEMA = vol.All([_STEP], vol.Length(max=14), _validate_steps)


def schedule_steps(settings: dict[str, Any]) -> list[dict[str, Any]]:
    if "steps" in settings:
        return settings["steps"]
    steps = []
    for name, days in zip(PROFILES, (list(range(5)), [5, 6]), strict=True):
        profile = settings[name]
        steps.extend((
            {"action": "on", "time": profile["on"], "days": days, "ramp": profile["ramp"],
             **{channel: profile[channel] for channel in CHANNELS}},
            {"action": "off", "time": profile["off"], "days": days},
        ))
    return steps


def schedule_settings(options: dict[str, Any]) -> dict[str, Any]:
    """Fill in profiles for existing entries that predate device scheduling."""
    return {
        "mode": options.get("mode", MODE_HA),
        **{name: {**DEFAULT_PROFILE, **options.get(name, {})} for name in PROFILES},
        **({"steps": options["steps"]} if "steps" in options else {}),
    }


def _window_frame(on: str, off: str, ramp: int) -> bytes:
    # Decimal clock digits are sent as BCD. The end of day is 24:00 on the wire.
    times = (int(value, 16) for stamp in (on, off) for value in stamp.split(":"))
    return bytes((0xFE, 0xF9, *times, 0, RAMP_MINUTES.index(ramp)))


def _profile_frames(profile: dict[str, Any]) -> tuple[bytes, bytes]:
    # The lamp repeats these values while unattended, so cap the power budget.
    levels = limit_power(tuple(round(profile[channel] * MAX_LEVEL / 100) for channel in CHANNELS))
    return _window_frame(profile["on"], profile["off"], profile["ramp"]), levels_cmd(levels)


class DeviceSchedule:
    """Keep the hardware timer programmed and hand control back to HA safely."""

    def __init__(self, hass: HomeAssistant, device: WeekAquaDevice, entry_id: str, options: dict[str, Any]) -> None:
        self.hass = hass
        self.device = device
        self.settings = schedule_settings(options)
        self._daily = daily_profiles(schedule_steps(self.settings))
        # Record intent before the first write, including a partial upload or restart.
        self._store = Store(hass, 1, f"weekaqua.device_schedule.{entry_id}")
        self._needs_release = False
        self._last_program = None
        self._programmed_profile: dict[str, Any] | None = None
        self._last_sync: datetime | None = None
        self._profile: str | None = None
        self._error: str | None = None
        self._task: asyncio.Task | None = None
        self._pending = False
        self._unsubscribe = None

    @property
    def blocks_ha(self) -> bool:
        return self.settings["mode"] == MODE_DEVICE or self._needs_release

    @property
    def info(self) -> dict[str, Any]:
        error = self._error if self.blocks_ha else None
        if error:
            status = "error"
        elif self._last_program is not None and self.settings["mode"] == MODE_DEVICE:
            status = "programmed"
        elif self.blocks_ha:
            status = "pending"
        else:
            status = "home_assistant"
        return {
            **self.settings,
            "steps": schedule_steps(self.settings),
            "today": self._daily[dt_util.now().weekday()],
            "status": status,
            "active_profile": self._profile if self.settings["mode"] == MODE_DEVICE and "steps" not in self.settings else None,
            "last_sync": self._last_sync.isoformat() if self._last_sync else None,
            "error": error,
        }

    async def async_load(self) -> None:
        self._needs_release = (await self._store.async_load() or {}).get("needs_release", False)

    def programmed_window(self, day: date) -> tuple[datetime, datetime] | None:
        """Use the last successful upload for today's CO₂ window."""
        if self.settings["mode"] != MODE_DEVICE:
            return None
        profile = self._programmed_profile if day == dt_util.now().date() else self._daily[day.weekday()]
        if profile is None or not any(profile[channel] for channel in CHANNELS):
            return None
        midnight = datetime.combine(day, time(), tzinfo=dt_util.get_default_time_zone())
        return midnight + timedelta(minutes=_minute(profile["on"])), midnight + timedelta(minutes=_minute(profile["off"]))

    @callback
    def start(self) -> None:
        if self._unsubscribe is not None:
            return
        self._unsubscribe = async_track_time_change(
            self.hass, self._tick, minute=list(range(0, 60, 5)), second=0
        )
        self.request_sync()

    async def async_stop(self) -> None:
        if self._unsubscribe:
            self._unsubscribe()
            self._unsubscribe = None
        if self._task:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task

    @callback
    def _tick(self, _now: datetime) -> None:
        self.request_sync()

    @callback
    def update(self, options: dict[str, Any]) -> None:
        old_mode = self.settings["mode"]
        self.settings = schedule_settings(options)
        self._daily = daily_profiles(schedule_steps(self.settings))
        if old_mode != self.settings["mode"] and self.blocks_ha and not self.device.scheduler.override:
            self.device.cancel_fade()
        self.request_sync()

    async def async_force_sync(self) -> None:
        """Explicitly upload the profile, or take control from the lamp's timer."""
        if self.settings["mode"] == MODE_HA and not self._needs_release:
            await self._store.async_save({"needs_release": True})
            self._needs_release = True
            if not self.device.scheduler.override:
                self.device.cancel_fade()
            self.device.scheduler.notify_changed()
        self.request_sync(force=True)

    @callback
    def request_sync(self, *, force: bool = False) -> None:
        if force:
            self._last_program = None
        running = self._task is not None and not self._task.done()
        if self._unsubscribe is None or (not self.blocks_ha and not running):
            return
        self._pending = True
        if not running:
            self._task = self.hass.async_create_background_task(self._run(), f"weekaqua device schedule {self.device.address}")

    async def _run(self) -> None:
        while self._pending:
            self._pending = False
            previous = self.info
            try:
                await self._sync(dt_util.now())
            except (HomeAssistantError, OSError) as err:
                self._error = str(err) or type(err).__name__
                if self._error != previous["error"]:
                    _LOGGER.warning("Could not program the schedule on %s: %s", self.device.name, err)
            if self.info != previous:
                self.device.scheduler.notify_changed()

    async def _sync(self, now: datetime) -> None:
        scheduler = self.device.scheduler
        async with scheduler.light_step_lock:
            if scheduler.override:
                return  # Wait for the maintenance, photo or feeding mode to end.
            native = self.settings["mode"] == MODE_DEVICE
            if native:
                self._profile = "weekdays" if now.weekday() < 5 else "weekend"
                profile = self._daily[now.weekday()]
                window, levels = _profile_frames(profile)
                program = (window, levels, now.date(), now.utcoffset())
                if self._last_program == program:
                    return
                if not self._needs_release:
                    await self._store.async_save({"needs_release": True})
                    self._needs_release = True
                self._last_program = None
                self._programmed_profile = None
                self.device.cancel_fade()
                await self.device.send(clock_cmd(now.hour, now.minute, now.second), CMD_SIMPLE_SCHEDULE, window, levels)
                self._last_program = program
                self._programmed_profile = profile
            elif self._needs_release:
                # Keep HA's scheduler paused until the device's window has been cleared.
                self.device.cancel_fade()
                await self.device.send(
                    clock_cmd(now.hour, now.minute, now.second), CMD_SIMPLE_SCHEDULE,
                    _window_frame("00:00", "24:00", 0), levels_cmd(self.device.levels),
                )
                await self._store.async_save({"needs_release": False})
                self._needs_release = False
                self._last_program = None
                self._programmed_profile = None
            else:
                return
        self._last_sync = dt_util.now()
        self._error = None
        if native:
            if scheduler.co2_control is not None:
                await scheduler.co2_control.catch_up()
        else:
            try:
                await scheduler.apply_current()
            except HomeAssistantError as err:
                _LOGGER.warning("Returned %s to Home Assistant but could not apply the current step: %s", self.device.name, err)
