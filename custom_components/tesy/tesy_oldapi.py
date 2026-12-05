"""Tesy integration."""

from __future__ import annotations

import logging
import time
from typing import Any
from urllib.parse import urlencode, urlparse

import requests

from .const import (
    ATTR_API,
    ATTR_BOOST,
    ATTR_CHILD_LOCK,
    ATTR_CURRENT_TARGET_TEMP,
    ATTR_CURRENT_TEMP,
    ATTR_DEVICE_ID,
    ATTR_ENERGY_RESETTABLE,
    ATTR_ERROR,
    ATTR_IS_HEATING,
    ATTR_MAC,
    ATTR_MODE,
    ATTR_POWER,
    ATTR_SOFTWARE,
    ATTR_TARGET_TEMP,
    ATTR_VACATION,
    HEATER_POWER,
    HTTP_TIMEOUT,
    IP_ADDRESS,
)

_LOGGER = logging.getLogger(__name__)

# Old API mode number for a holiday (Vacation in the MyTESY app's mode table)
OLD_API_VACATION_MODE = "9"


class TesyOldApi:
    """Tesy Old API instance."""

    def __init__(self, data: dict[str, Any]) -> None:
        """Init Tesy."""
        self._ip_address = data[IP_ADDRESS]

        self._heater_power = 2400
        if HEATER_POWER in data:
            self._heater_power = data[HEATER_POWER]

        # ponytail: cache calcRes separately — energy counter changes slowly, and
        # the Atheros chip chokes when polled for all 3 endpoints every 30 s.
        self._calc_res_cache = None
        self._calc_res_fetched_at = 0.0
        # Bumped by a reset: a calcRes read started before it must not be cached.
        self._calc_res_generation = 0

    def get_data(self) -> dict[str, Any]:
        """Get data for Tesy component."""

        data = {
            "status": self._get_request(cmd="status").json(),
            "devstat": self._get_request(cmd="devstat").json(),
        }

        # Cache calcRes — energy counter changes slowly (~10 min granularity is
        # fine).  The Atheros web-server drops requests when hammered with 3
        # rapid-fire HTTP calls every 30 s; skipping this one cuts normal poll
        # traffic by a third and setter bursts by two-thirds.
        now = time.time()
        if self._calc_res_cache is not None and (now - self._calc_res_fetched_at) < 600:
            data["calcRes"] = self._calc_res_cache
        else:
            generation = self._calc_res_generation
            try:
                calc_res = self._get_request(cmd="calcRes").json()
                data["calcRes"] = calc_res
                if generation == self._calc_res_generation:
                    self._calc_res_cache = calc_res
                    self._calc_res_fetched_at = now
            except (ConnectionError, ValueError):
                _LOGGER.debug("Energy counter is not available from the old API")

        return self._convert_api(data)

    def get_status_data(self) -> dict[str, Any]:
        """Read the current controls in one request after a command."""
        status = self._get_request(cmd="status").json()
        if not isinstance(status, dict) or status.get("power_sw", "on") not in (
            "on",
            "off",
        ):
            raise ValueError("Invalid Tesy status response")
        return self._convert_status(status)

    def _convert_status(self, status: dict[str, Any]) -> dict[str, Any]:
        onoff = {"on": "1", "off": "0"}
        mode = self._coerce_mode(status.get("mode"))

        o = dict()
        o.update(
            {
                ATTR_MODE: mode,
                # The old API reports a holiday as its own mode
                ATTR_VACATION: (
                    "1"
                    if str(status.get("mode", "")).strip() == OLD_API_VACATION_MODE
                    else "0"
                ),
                ATTR_ERROR: status.get("err_flag", "0"),
                ATTR_CURRENT_TEMP: status.get("gradus", "0"),
                ATTR_TARGET_TEMP: status.get("ref_gradus", "0"),
                ATTR_CURRENT_TARGET_TEMP: status.get("ref_gradus", "0"),
                ATTR_BOOST: str(status.get("boost", "0")),
                ATTR_POWER: onoff.get(status.get("power_sw", "on"), "0"),
                ATTR_IS_HEATING: (
                    "1"
                    if str(status.get("heater_state", "")).upper() == "HEATING"
                    else "0"
                ),
            }
        )

        # Not every firmware reports lockB (#71); without it there's no switch
        if "lockB" in status:
            o[ATTR_CHILD_LOCK] = onoff.get(status["lockB"], "0")

        return o

    def _convert_api(self, data: dict[str, Any]) -> dict[str, Any]:
        status = data["status"]
        o = self._convert_status(status)
        o.update(
            {
                ATTR_API: "OK",
                ATTR_SOFTWARE: data["devstat"]["devid"],
                ATTR_MAC: data["devstat"]["macaddr"],
                ATTR_DEVICE_ID: data["devstat"]["devid"].split("-")[0],
            }
        )

        calc_result = data.get("calcRes", {})
        energy_counter = calc_result.get("sum")
        try:
            if int(energy_counter) >= 0:
                o[ATTR_ENERGY_RESETTABLE] = dict(utc=str(energy_counter))
        except (TypeError, ValueError):
            _LOGGER.debug("Invalid old API energy counter: %r", energy_counter)

        reported_power = calc_result.get("watt", status.get("watts"))
        try:
            reported_power = int(reported_power)
            if reported_power > 0:
                self._heater_power = reported_power
        except (TypeError, ValueError):
            _LOGGER.debug("Invalid old API heater power: %r", reported_power)

        _LOGGER.debug(f"converted API: {o!s}")
        return o

    def _convert_setter_api(self, ack: dict[str, Any]) -> dict[str, Any]:
        """Old API setters only ack the request; no refetch needed."""
        if ack.get("stat") != "ok":
            return {ATTR_API: "ERROR"}
        return {ATTR_API: "OK"}

    def set_target_temperature(self, val: int) -> dict[str, Any]:
        """Set target temperature for Tesy component."""
        return self._convert_setter_api(self._get_request("setTemp", val=val).json())

    def set_power(self, val: str) -> dict[str, Any]:
        """Set power for Tesy component."""
        if val == "0":
            _val = "off"
        elif val == "1":
            _val = "on"
        else:
            raise ValueError
        return self._convert_setter_api(self._get_request("power", val=_val).json())

    def set_boost(self, val: str) -> dict[str, Any]:
        """Set boost for Tesy component."""
        return self._convert_setter_api(self._get_request("boostSW", mode=val).json())

    def set_operation_mode(self, val: str) -> dict[str, Any]:
        """Set mode for Tesy component."""
        return self._convert_setter_api(
            self._get_request("modeSW", mode=int(val) + 1).json()
        )

    def set_child_lock(self, val: str) -> dict[str, Any]:
        """Set child lock for Tesy component. Not supported on old API."""
        _LOGGER.warning("set_child_lock is not supported on the old API")
        return {ATTR_API: "OK"}

    def reset_energy_counter(self) -> dict[str, Any]:
        """Reset the resettable energy counter."""
        resp = self._get_request(cmd="resetPow").json()
        _LOGGER.debug("Reset response: %s", resp)
        if str(resp.get("err", 0)) != "0":
            return {ATTR_API: "ERROR"}
        # The counter changed: read it on the next get_data() instead of
        # serving the cached pre-reset value for up to 10 minutes.
        self._calc_res_cache = None
        self._calc_res_generation += 1
        return {ATTR_API: "OK"}

    def _coerce_mode(self, mode: Any) -> str:
        """Convert mode reported by the old API into the numeric string the integration expects."""
        if mode is None:
            return "0"

        try:
            return str(int(mode) - 1)
        except (TypeError, ValueError):
            pass

        if isinstance(mode, str):
            key = mode.strip().lower().replace("_", "").replace(" ", "")
            mapping = {
                "manual": "0",
                "p1": "1",
                "auto": "1",
                "p2": "2",
                "p3": "3",
                "eco": "4",
                "ec2": "5",
                "ec3": "6",
                "ecoconfort": "5",
                "ecocomfort": "5",
                "econight": "6",
            }
            if key in mapping:
                return mapping[key]

        _LOGGER.warning("Unknown mode value from old API: %r", mode)
        return "0"

    def _get_request(self, cmd, **kwargs) -> requests.Response:
        """Make GET request to the Tesy API."""
        url = urlparse(f"http://{self._ip_address}/{cmd}")
        url = url._replace(query=urlencode(kwargs))

        _LOGGER.debug(f"Tesy request: GET {url.geturl()}")
        try:
            r = requests.get(url.geturl(), timeout=HTTP_TIMEOUT)
            r.raise_for_status()
            _LOGGER.debug(f"Tesy status: {r.status_code}")
            _LOGGER.debug(f"Tesy response: {r.text}")

            return r
        except (TimeoutError, requests.exceptions.RequestException) as err:
            raise ConnectionError from err
