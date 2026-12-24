from __future__ import annotations

import array
import logging
import re

from enum import IntEnum
import bleak_retry_connector

from bleak import BleakClient
from homeassistant.components import bluetooth
from homeassistant.components.light import (ATTR_BRIGHTNESS, ATTR_RGB_COLOR, ATTR_EFFECT, ColorMode, LightEntity,
                                            LightEntityFeature, ATTR_COLOR_TEMP_KELVIN)

from homeassistant.core import HomeAssistant
from homeassistant.config_entries import ConfigEntry
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.storage import Store
import homeassistant.util.color as color_util

from .const import DOMAIN
from pathlib import Path
import json
from .govee_utils import prepareMultiplePacketsData
import base64
from . import Hub
from datetime import timedelta

SCAN_INTERVAL = timedelta(seconds=30)


_LOGGER = logging.getLogger(__name__)

UUID_CONTROL_CHARACTERISTIC = '00010203-0405-0607-0809-0a0b0c0d2b11'
EFFECT_PARSE = re.compile(r"\[(\d+)/(\d+)/(\d+)/(\d+)]")
SEGMENTED_MODELS = ['H6053', 'H6072', 'H6102', 'H6199']

class LedCommand(IntEnum):
    """ A control command packet's type. """
    POWER = 0x01
    BRIGHTNESS = 0x04
    COLOR = 0x05


class LedMode(IntEnum):
    """
    The mode in which a color change happens in.
    
    Currently only manual is supported.
    """
    MANUAL = 0x02
    MICROPHONE = 0x06
    SCENES = 0x05
    SEGMENTS = 0x15


async def async_setup_entry(hass: HomeAssistant, config_entry: ConfigEntry, async_add_entities):
    if config_entry.entry_id in hass.data[DOMAIN]:
        hub: Hub = hass.data[DOMAIN][config_entry.entry_id]
    else:
        return

    if hub.devices is not None:
        devices = hub.devices
        for device in devices:
            if device['type'] == 'devices.types.light':
                _LOGGER.info("Adding device: %s", device)
                async_add_entities([GoveeAPILight(hub, device)])
    elif hub.address is not None:
        ble_device = bluetooth.async_ble_device_from_address(hass, hub.address.upper(), False)
        async_add_entities([GoveeBluetoothLight(hub, ble_device, config_entry)])


class GoveeAPILight(LightEntity, dict):
    _attr_color_mode = ColorMode.RGB

    def __init__(self, hub: Hub, device: dict) -> None:
        """Initialize an API light."""
        super().__init__()

        self.hub = hub

        self._state = None
        self._brightness = None
        self._attr_effect_list = None

        self.device_data = device
        self.sku = self.device_data["sku"]
        self.device = self.device_data["device"]

        self._attr_name = device["deviceName"]

        color_modes: set[ColorMode] = set()

        for cap in device["capabilities"]:
            if cap['instance'] == 'powerSwitch':
                color_modes.add(ColorMode.ONOFF)
            if cap['instance'] == 'brightness':
                color_modes.add(ColorMode.BRIGHTNESS)
            if cap['instance'] == 'colorTemperatureK':
                color_modes.add(ColorMode.COLOR_TEMP)
                self._attr_min_color_temp_kelvin = cap['parameters']['range']['min']
                self._attr_max_color_temp_kelvin = cap['parameters']['range']['max']
                self._attr_min_mireds = color_util.color_temperature_kelvin_to_mired(self._attr_min_color_temp_kelvin)
                self._attr_max_mireds = color_util.color_temperature_kelvin_to_mired(self._attr_max_color_temp_kelvin)
            if cap['instance'] == 'colorRgb':
                color_modes.add(ColorMode.RGB)
            if cap['instance'] == 'lightScene':
                self._attr_supported_features = LightEntityFeature(
                    LightEntityFeature.EFFECT | LightEntityFeature.FLASH | LightEntityFeature.TRANSITION
                )

        # Home Assistant rules: ONOFF/BRIGHTNESS are exclusive and cannot be combined
        # with other color modes; RGB and COLOR_TEMP may be combined.
        supported_color_modes: set[ColorMode] = set()
        if ColorMode.RGB in color_modes:
            supported_color_modes.add(ColorMode.RGB)
        if ColorMode.COLOR_TEMP in color_modes:
            supported_color_modes.add(ColorMode.COLOR_TEMP)
        if not supported_color_modes:
            if ColorMode.BRIGHTNESS in color_modes:
                supported_color_modes.add(ColorMode.BRIGHTNESS)
            elif ColorMode.ONOFF in color_modes:
                supported_color_modes.add(ColorMode.ONOFF)
        if supported_color_modes:
            self._attr_supported_color_modes = supported_color_modes

    async def async_added_to_hass(self) -> None:
        """Load the scene list once the entity (and self.hass) is available."""
        await super().async_added_to_hass()
        await self.update_scenes()

    async def async_update(self):
        """Retrieve latest state."""
        _LOGGER.info("Updating device: %s", self.device_data)

        state = await self.hub.api.get_device_state(self.sku, self.device)
        for cap in state["capabilities"]:
            if cap['instance'] == 'powerSwitch':
                self._state = cap['state']['value'] == 1
            if cap['instance'] == 'brightness':
                # The Govee API reports brightness on a 0-100 scale; HA uses 0-255.
                self._brightness = round(cap['state']['value'] * 255 / 100)
            if cap['instance'] == 'colorTemperatureK':
                value = cap['state']['value']
                if value != 0:
                    self._attr_color_temp_kelvin = value
                    self._attr_color_temp = color_util.color_temperature_kelvin_to_mired(value)
            if cap['instance'] == 'colorRgb':
                num = cap['state']['value']
                self._attr_rgb_color = ((num >> 16) & 0xFF, (num >> 8) & 0xFF, num & 0xFF)

    async def update_scenes(self):
        if LightEntityFeature.EFFECT in self.supported_features:
            if self._attr_effect_list is None or len(self._attr_effect_list) == 0:
                _LOGGER.info("Updating device effects: %s", self.device_data)

                store = Store(self.hass, 1, f"{DOMAIN}/effect_list_{self.sku}.json")
                scenes = await self.hub.api.list_scenes(self.sku, self.device)

                await store.async_save(scenes)

                self._attr_effect_list = [scene['name'] for scene in scenes]

    @property
    def name(self) -> str:
        return self._attr_name

    @property
    def unique_id(self) -> str:
        return self.device

    @property
    def brightness(self):
        return self._brightness

    @property
    def is_on(self) -> bool | None:
        return self._state

    async def async_turn_on(self, **kwargs) -> None:
        self._state = True

        if ATTR_BRIGHTNESS in kwargs:
            brightness = kwargs.get(ATTR_BRIGHTNESS, 255)
            await self.hub.api.set_brightness(self.sku, self.device, (brightness / 255) * 100)
            self._brightness = brightness

        if ATTR_RGB_COLOR in kwargs:
            red, green, blue = kwargs.get(ATTR_RGB_COLOR)
            await self.hub.api.set_color_rgb(self.sku, self.device, red, green, blue)

        if ATTR_COLOR_TEMP_KELVIN in kwargs:
            kelvin = kwargs.get(ATTR_COLOR_TEMP_KELVIN)
            await self.hub.api.set_color_temp(self.sku, self.device, kelvin)

        if ATTR_EFFECT in kwargs:
            effect_name = kwargs.get(ATTR_EFFECT)
            store = Store(self.hass, 1, f"{DOMAIN}/effect_list_{self.sku}.json")
            scenes = (
                scene for scene in await store.async_load()
                if scene['name'] == effect_name
            )
            scene = next(scenes)
            _LOGGER.info("Set scene: %s", scene)
            await self.hub.api.set_scene(self.sku, self.device, scene['value'])

        await self.hub.api.toggle_power(self.sku, self.device, 1)

    async def async_turn_off(self, **kwargs) -> None:
        await self.hub.api.toggle_power(self.sku, self.device, 0)
        self._state = False


class GoveeBluetoothLight(RestoreEntity, LightEntity):
    _attr_color_mode = ColorMode.RGB
    _attr_supported_color_modes = {ColorMode.RGB}
    _attr_supported_features = LightEntityFeature(
        LightEntityFeature.EFFECT | LightEntityFeature.FLASH | LightEntityFeature.TRANSITION)

    def __init__(self, hub: Hub, ble_device, config_entry: ConfigEntry) -> None:
        """Initialize an bluetooth light."""
        self._mac = hub.address
        self._model = config_entry.data["model"]
        self._is_segmented = self._model in SEGMENTED_MODELS
        self._ble_device = ble_device
        self._state = None
        self._brightness = None
        self._model_json: dict | None = None
        self._effect_list: list[str] | None = None

    def _load_model_json(self) -> None:
        """Read and parse the model JSON (runs in the executor) and cache the effect list."""
        path = Path(__file__).parent / "jsons" / (self._model + ".json")
        try:
            self._model_json = json.loads(path.read_text())
        except (OSError, ValueError) as err:
            _LOGGER.warning("Could not load Govee model JSON %s: %s", path, err)
            self._model_json = None
            self._effect_list = []
            return

        effect_list: list[str] = []
        try:
            for categoryIdx, category in enumerate(self._model_json['data']['categories']):
                for sceneIdx, scene in enumerate(category['scenes']):
                    for leffectIdx, lightEffect in enumerate(scene['lightEffects']):
                        for seffectIxd, specialEffect in enumerate(lightEffect['specialEffect']):
                            # if 'supportSku' not in specialEffect or self._model in specialEffect['supportSku']:
                            # Workaround cause we need to store some metadata in effect (effect names not unique)
                            indexes = str(categoryIdx) + "/" + str(sceneIdx) + "/" + str(leffectIdx) + "/" + str(
                                seffectIxd)
                            effect_list.append(
                                category['categoryName'] + " - " + scene['sceneName'] + ' - ' + lightEffect[
                                    'scenceName'] + " [" + indexes + "]")
        except (KeyError, TypeError) as err:
            _LOGGER.warning("Unexpected Govee model JSON format in %s: %s", path, err)
            effect_list = []
        self._effect_list = effect_list

    async def async_added_to_hass(self) -> None:
        """Cache the model JSON off the event loop and restore the last known state."""
        await super().async_added_to_hass()
        await self.hass.async_add_executor_job(self._load_model_json)

        last_state = await self.async_get_last_state()
        if last_state is not None and last_state.state in ("on", "off"):
            self._state = last_state.state == "on"
            brightness = last_state.attributes.get(ATTR_BRIGHTNESS)
            if brightness is not None:
                self._brightness = brightness

    @property
    def effect_list(self) -> list[str] | None:
        return self._effect_list

    @property
    def name(self) -> str:
        """Return the name of the switch."""
        return "GOVEE Light"

    @property
    def unique_id(self) -> str:
        """Return a unique, Home Assistant friendly identifier for this entity."""
        return self._mac.replace(":", "")

    @property
    def brightness(self):
        return self._brightness

    @property
    def is_on(self) -> bool | None:
        """Return true if light is on."""
        return self._state

    async def _async_write_commands(self, commands: list[bytes]) -> None:
        """Write all commands over a single BLE connection and always disconnect."""
        client = await self._connectBluetooth()
        try:
            for command in commands:
                await client.write_gatt_char(UUID_CONTROL_CHARACTERISTIC, command, False)
        finally:
            await self._async_disconnect(client)

    @staticmethod
    async def _async_disconnect(client) -> None:
        if client is not None and client.is_connected:
            try:
                await client.disconnect()
            except Exception as err:  # noqa: BLE001 - never mask the command result
                _LOGGER.debug("Error disconnecting from Govee BLE light: %s", err)

    async def async_turn_on(self, **kwargs) -> None:
        if ATTR_BRIGHTNESS in kwargs and kwargs.get(ATTR_BRIGHTNESS) == 0:
            await self.async_turn_off()
            return

        commands = [self._prepareSinglePacketData(LedCommand.POWER, [0x1])]

        brightness = None
        if ATTR_BRIGHTNESS in kwargs:
            brightness = kwargs.get(ATTR_BRIGHTNESS, 255)
            # Home Assistant uses 0-255; Govee BLE expects 1-100.
            ble_brightness = max(1, min(100, round(brightness * 100 / 255)))
            commands.append(self._prepareSinglePacketData(LedCommand.BRIGHTNESS, [ble_brightness]))

        if ATTR_RGB_COLOR in kwargs:
            red, green, blue = kwargs.get(ATTR_RGB_COLOR)

            if self._is_segmented:
                commands.append(self._prepareSinglePacketData(LedCommand.COLOR,
                                                              [LedMode.SEGMENTS, 0x01, red, green, blue, 0x00, 0x00, 0x00,
                                                               0x00, 0x00, 0xFF, 0x7F]))
            else:
                commands.append(self._prepareSinglePacketData(LedCommand.COLOR, [LedMode.MANUAL, red, green, blue]))
        if ATTR_EFFECT in kwargs:
            effect = kwargs.get(ATTR_EFFECT)
            if len(effect) > 0:
                search = EFFECT_PARSE.search(effect)

                # Parse effect indexes
                categoryIndex = int(search.group(1))
                sceneIndex = int(search.group(2))
                lightEffectIndex = int(search.group(3))
                specialEffectIndex = int(search.group(4))

                if self._model_json is None:
                    await self.hass.async_add_executor_job(self._load_model_json)
                if self._model_json is None:
                    _LOGGER.warning("Skipping effect %s: no model JSON for %s", effect, self._model)
                else:
                    try:
                        category = self._model_json['data']['categories'][categoryIndex]
                        scene = category['scenes'][sceneIndex]
                        lightEffect = scene['lightEffects'][lightEffectIndex]
                        specialEffect = lightEffect['specialEffect'][specialEffectIndex]
                        scene_param = base64.b64decode(specialEffect['scenceParam'])
                    except (KeyError, IndexError, TypeError, ValueError) as err:
                        _LOGGER.warning("Skipping unknown effect %s for %s: %s", effect, self._model, err)
                    else:
                        # Prepare packets to send big payload in separated chunks
                        for command in prepareMultiplePacketsData(0xa3,
                                                                  array.array('B', [0x02]),
                                                                  array.array('B', scene_param)):
                            commands.append(command)

        await self._async_write_commands(commands)

        # Only update the cached state after every write succeeded.
        self._state = True
        if brightness is not None:
            self._brightness = brightness

    async def async_turn_off(self, **kwargs) -> None:
        await self._async_write_commands([self._prepareSinglePacketData(LedCommand.POWER, [0x0])])
        self._state = False

    async def _connectBluetooth(self) -> BleakClient:
        ble_device = None
        if self.hass is not None:
            # Refresh the BLEDevice so the connection uses the currently reachable
            # adapter / proxy instead of a stale handle captured at startup.
            ble_device = bluetooth.async_ble_device_from_address(self.hass, self._mac.upper(), connectable=True)
        if ble_device is None:
            ble_device = self._ble_device

        last_err: Exception | None = None
        for _ in range(3):
            try:
                return await bleak_retry_connector.establish_connection(BleakClient, ble_device, self.unique_id)
            except Exception as err:  # noqa: BLE001
                last_err = err
                _LOGGER.debug("Failed to connect to Govee BLE light %s: %s", self._mac, err)

        raise HomeAssistantError(f"Failed to connect to Govee BLE light {self._mac}") from last_err

    def _prepareSinglePacketData(self, cmd, payload):
        if not isinstance(cmd, int):
            raise ValueError('Invalid command')
        if not isinstance(payload, bytes) and not (
                isinstance(payload, list) and all(isinstance(x, int) for x in payload)):
            raise ValueError('Invalid payload')
        if len(payload) > 17:
            raise ValueError('Payload too long')

        cmd = cmd & 0xFF
        payload = bytes(payload)

        frame = bytes([0x33, cmd]) + bytes(payload)
        # pad frame data to 19 bytes (plus checksum)
        frame += bytes([0] * (19 - len(frame)))

        # The checksum is calculated by XORing all data bytes
        checksum = 0
        for b in frame:
            checksum ^= b

        frame += bytes([checksum & 0xFF])
        return frame
