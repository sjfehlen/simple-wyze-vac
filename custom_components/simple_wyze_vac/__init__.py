import logging
import voluptuous as vol
import asyncio

import ssl
import tempfile
import urllib.request

import time

from datetime import timedelta
from functools import lru_cache


import homeassistant.helpers.config_validation as cv

from homeassistant.config_entries import ConfigEntry
from homeassistant import core
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import discovery
from homeassistant.helpers import device_registry as dr

from homeassistant.const import (
    CONF_USERNAME,
    CONF_PASSWORD,
    CONF_API_KEY,
    CONF_SCAN_INTERVAL
)

from .const import (
    CONF_TOTP,
    CONF_KEY_ID,
    DOMAIN, 
    WYZE_VAC_CLIENT, 
    WYZE_VACUUMS, 
    WYZE_USERNAME, 
    WYZE_PASSWORD, 
    CONF_POLLING, 
    WYZE_SCAN_INTERVAL,
    WYZE_ACTIVE_SCAN_INTERVAL,
    CONF_ACTIVE_SCAN_INTERVAL
)


from wyze_sdk import Client
from wyze_sdk.errors import WyzeApiError, WyzeClientNotConnectedError

_LOGGER = logging.getLogger(__name__)

# List of platforms to support. There should be a matching .py file for each,
# eg <cover.py> and <sensor.py>
PLATFORMS: list[str] = ["vacuum", "switch", "camera", "sensor"]


@lru_cache(maxsize=1)
def _patch_wyze_sdk_ssl() -> str | None:
    """Point wyze_sdk's requests sessions at the system CA bundle.

    Background: api.wyzecam.com's chain is rooted at DigiCert Global Root CA
    (the original 2006 root). Mozilla scheduled that root for distrust, and
    certifi 2026.04.22 — which ships in HA Core 2026.4's Python 3.14 image —
    no longer contains it. The HAOS system CA bundle still does, so we route
    wyze_sdk's verification through that instead of certifi.

    Patches BaseServiceClient._do_request to set session.verify before send().
    Returns the bundle path used (for logging) or None if no usable bundle was
    found, in which case the SDK falls back to certifi and will fail.
    """
    import os
    import ssl
    from wyze_sdk.service import base as wyze_base

    candidates = [
        ssl.get_default_verify_paths().cafile,
        "/etc/ssl/cert.pem",
        "/etc/ssl/certs/ca-certificates.crt",
        "/etc/pki/tls/certs/ca-bundle.crt",
    ]
    bundle = next((p for p in candidates if p and os.path.exists(p)), None)
    if bundle is None:
        _LOGGER.warning(
            "No system CA bundle found; wyze_sdk will use certifi, which on "
            "HA 2026.4+ no longer trusts api.wyzecam.com's root."
        )
        return None

    cert_data = ""
    try:
        context = ssl._create_unverified_context()
        with urllib.request.urlopen("https://cacerts.digicert.com/DigiCertGlobalRootCA.crt.pem", context=context, timeout=15) as response:
            cert_data = response.read().decode('utf-8')
    except Exception as err:  # noqa: BLE001 - fall back to the plain system bundle
        _LOGGER.warning("Could not download DigiCert Global Root CA (%s); using the system bundle as is", err)

    with open(bundle, 'r') as f:
        base_bundle = f.read()

    with tempfile.NamedTemporaryFile(delete=False, mode='w', suffix='.pem') as temp_bundle:
        temp_bundle.write(base_bundle + '\n' + cert_data)
        temp_bundle_path = temp_bundle.name


    original_do_request = wyze_base.BaseServiceClient._do_request

    def _do_request_with_system_ca(self, session, request):
        session.verify = temp_bundle_path
        return original_do_request(self, session, request)

    wyze_base.BaseServiceClient._do_request = _do_request_with_system_ca
    _LOGGER.info("Routed wyze_sdk SSL verification through system CA bundle: %s", temp_bundle_path)
    return temp_bundle_path



# Wyze rate-limits /api/user/login hard (HTTP 429). Never log in more often
# than this; renew with the refresh token instead.
MIN_LOGIN_INTERVAL = 15 * 60

CONF_ACCESS_TOKEN = "access_token"
CONF_REFRESH_TOKEN = "refresh_token"


class WyzeLoginThrottled(Exception):
    """A full login was skipped because the last one was too recent."""


class WyzeSession:
    """The one Wyze client of a config entry, renewed without hammering login.

    Recovery order: refresh token first (separate endpoint, not the one Wyze
    rate-limits), full login only if that fails and the last login is at least
    MIN_LOGIN_INTERVAL old. Tokens are stored in the config entry so a restart
    reuses them instead of logging in again.
    """

    def __init__(self, hass, entry, username, password, key_id, api_key, totp):
        self.hass = hass
        self.entry = entry
        self._creds = dict(email=username, password=password, key_id=key_id, api_key=api_key, totp_key=totp)
        self._lock = asyncio.Lock()
        self._last_login = 0.0
        self.client = None

    def _client_from_tokens(self):
        token = self.entry.data.get(CONF_ACCESS_TOKEN)
        refresh = self.entry.data.get(CONF_REFRESH_TOKEN)
        if not token or not refresh:
            return None
        return Client(token=token, refresh_token=refresh, **self._creds)

    def _save_tokens(self):
        data = {
            **self.entry.data,
            CONF_ACCESS_TOKEN: self.client._token,
            CONF_REFRESH_TOKEN: self.client._refresh_token,
        }
        if data != dict(self.entry.data):
            self.hass.config_entries.async_update_entry(self.entry, data=data)

    async def _login(self):
        since = time.monotonic() - self._last_login
        if self._last_login and since < MIN_LOGIN_INTERVAL:
            raise WyzeLoginThrottled(
                f"last Wyze login was {int(since)}s ago; waiting {MIN_LOGIN_INTERVAL}s between logins"
            )
        self._last_login = time.monotonic()
        _LOGGER.warning("Logging in to Wyze with email and password")
        self.client = await self.hass.async_add_executor_job(lambda: Client(**self._creds))
        self._save_tokens()

    async def async_start(self):
        """Connect at setup: stored tokens if there are any, login otherwise."""
        self.client = await self.hass.async_add_executor_job(self._client_from_tokens)
        if self.client is None:
            await self._login()

    async def async_recover(self, failed_client=None):
        """Renew the session after an API error and return the new client."""
        async with self._lock:
            # Another entity already renewed it while we waited for the lock.
            if failed_client is not None and self.client is not failed_client:
                return self.client
            try:
                await self.hass.async_add_executor_job(self.client.refresh_token)
                _LOGGER.info("Refreshed the Wyze access token")
                self._save_tokens()
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Wyze token refresh failed (%s); falling back to a full login", err)
                await self._login()
            return self.client

    async def async_call(self, func):
        """Run func(client) in the executor, renewing the session once on an auth error."""
        client = self.client
        try:
            return await self.hass.async_add_executor_job(func, client)
        except (WyzeApiError, WyzeClientNotConnectedError) as err:
            _LOGGER.info("Wyze API error (%s); renewing the session", err)
            client = await self.async_recover(client)
            return await self.hass.async_add_executor_job(func, client)


def _safe_remaining(supply):
    """Return remaining hours, or None if the vacuum reports no usage data."""
    try:
        return supply.remaining
    except TypeError:
        return None

async def async_setup_entry(hass: core.HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Hello World from a config entry."""
    await hass.async_add_executor_job(_patch_wyze_sdk_ssl)

    # Store an instance of the "connecting" class that does the work of speaking
    # with your actual devices.
    username = entry.data.get(CONF_USERNAME)
    password = entry.data.get(CONF_PASSWORD)
    key_id = entry.data.get(CONF_KEY_ID)
    api_key = entry.data.get(CONF_API_KEY)
    totp = entry.data.get(CONF_TOTP) if entry.data.get(CONF_TOTP) else None

    session = WyzeSession(hass, entry, username, password, key_id, api_key, totp)
    try:
        await session.async_start()
        # Also proves stored tokens still work (renews them if not).
        device_list = await session.async_call(lambda c: c.vacuums.list())
    except Exception as err:  # noqa: BLE001
        # ConfigEntryNotReady makes HA retry setup with backoff, instead of
        # leaving the entry dead in setup_error until someone reloads it.
        raise ConfigEntryNotReady(f"Could not reach Wyze: {err}") from err
    client = session.client

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = session
    hass.data.setdefault(f"{DOMAIN}_options", {})[entry.entry_id] = dict(entry.options)

    hass.data[WYZE_VACUUMS] = []

    hass.data[WYZE_USERNAME] = username
    hass.data[WYZE_PASSWORD] = password
    hass.data[CONF_KEY_ID] = key_id
    hass.data[CONF_API_KEY] = api_key
    hass.data[CONF_TOTP] = totp
    hass.data[CONF_POLLING] = entry.options.get(CONF_POLLING)
    hass.data[WYZE_SCAN_INTERVAL] = entry.options.get(CONF_SCAN_INTERVAL)
    hass.data[WYZE_ACTIVE_SCAN_INTERVAL] = entry.options.get(CONF_ACTIVE_SCAN_INTERVAL)

    for device in device_list:
        _LOGGER.info(
            "Discovered Wyze device on account: %s with ID %s",
            username,
            device.mac,
        )

        vac_info = await session.async_call(lambda c: c.vacuums.info(device_mac=device.mac))

        try:
            rooms = []
            maps = await hass.async_add_executor_job(lambda: client.vacuums.get_maps(device_mac=device.mac))
            room_manager = SWVRoomManager({})
            for map in maps:
                if map.rooms:
                    rooms = rooms + map.rooms
            room_manager = SWVRoomManager(rooms)
                    
        except Exception as err:
            _LOGGER.warn("Failed to query vacuum rooms. If your firmware is higher than 1.6.113, rooms is currently not supported. Exception: " +  str(err))
            room_manager = SWVRoomManager({})

        payload = {
            "mac": device.mac,
            "model": device.product.model,
            "name": device.nickname,
            "suction": vac_info.clean_level.describe(),
            "filter": _safe_remaining(vac_info.supplies.filter),
            "main_brush": _safe_remaining(vac_info.supplies.main_brush),
            "side_brush": _safe_remaining(vac_info.supplies.side_brush),
            "room_manager": room_manager,
            "battery": WyzeBattery(vac_info.voltage)
        }

        hass.data[WYZE_VACUUMS].append(payload)

    # This creates each HA object for each platform your device requires.
    # It's done by calling the `async_setup_entry` function in each platform module.
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Drop devices this entry no longer creates, such as the separate
    # "<name>_battery" device the battery sensor made before it moved onto
    # the vacuum's device.
    current = {(DOMAIN, pl["name"]) for pl in hass.data[WYZE_VACUUMS]}
    registry = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(registry, entry.entry_id):
        if not device.identifiers & current:
            _LOGGER.info("Removing stale device %s", device.name)
            registry.async_update_device(device.id, remove_config_entry_id=entry.entry_id)

    entry.async_on_unload(entry.add_update_listener(update_listener))
    return True

async def async_unload_entry(hass: core.HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    # This is called when an entry/configured device is to be removed. The class
    # needs to unload itself, and remove callbacks. See the classes for further
    # details
    unload_ok = all(
        await asyncio.gather(
            *[
                hass.config_entries.async_forward_entry_unload(entry, component)
                for component in PLATFORMS
            ]
        )
    )
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id)

    return unload_ok

async def async_remove_config_entry_device(hass, entry, device) -> bool:
    """Let the UI delete a device, unless it is a vacuum still on the account."""
    current = {(DOMAIN, pl["name"]) for pl in hass.data.get(WYZE_VACUUMS, [])}
    return not device.identifiers & current


async def update_listener(hass, entry):
    """Handle options update.

    Also fires when WyzeSession stores renewed tokens in entry.data; only an
    options change needs a reload.
    """
    seen = hass.data.setdefault(f"{DOMAIN}_options", {})
    if seen.get(entry.entry_id) == dict(entry.options):
        return
    await hass.config_entries.async_reload(entry.entry_id)

class SWVRoomManager:
    def __init__(self, rooms):
        self._rooms = {}
        for room in rooms:
            self._rooms[room.name] = True
    
    @property
    def rooms(self):
        return self._rooms

    def set(self, room_name):
        self._rooms[room_name] = True

    def clear(self, room_name):
        self._rooms[room_name] = False

class WyzeBattery:

    def __init__(self, value=0):
        self.value = value
    