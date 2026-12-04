"""Test custom entities against real Home Assistant entity classes."""

import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.components.climate import HVACMode
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util.unit_system import METRIC_SYSTEM, US_CUSTOMARY_SYSTEM

from custom_components.coolmaster._vendor import (
    CoolMasterNet,
    CoolMasterNetCommandError,
)
from custom_components.coolmaster._vendor.coolmasternet import CoolMasterNetUnit
from custom_components.coolmaster.binary_sensor import (
    CoolmasterCleanFilter,
    CoolmasterDemand,
)
from custom_components.coolmaster.button import BUTTONS, CoolmasterButton
from custom_components.coolmaster.climate import CoolmasterClimate
from custom_components.coolmaster.climate import (
    async_setup_entry as setup_climate_entry,
)
from custom_components.coolmaster.entity import CoolmasterEntity
from custom_components.coolmaster.sensor import CoolmasterCleanFilter as ErrorSensor
from custom_components.coolmaster.switch import LOCKS, CoolmasterLock


def make_unit(raw="L1.001 ON 23.0C 24.0C Med Cool OK - 1"):
    bridge = CoolMasterNet("unused")
    bridge._make_request = AsyncMock(return_value="")
    return CoolMasterNetUnit(bridge, "L1.001", raw, "", "ls2")


@pytest.fixture
def coordinator():
    return SimpleNamespace(
        data={"L1.001": make_unit()},
        info={"version": "test"},
        last_update_success=True,
        config_entry=None,
        async_set_unit_data=MagicMock(),
        async_refresh=AsyncMock(),
    )


@pytest.mark.parametrize(
    "key,command",
    [("reset_filter", "filt L1.001")],
)
async def test_buttons_preserve_ids_and_publish_single_refresh(
    coordinator, key, command
):
    description = next(d for d in BUTTONS if d.key == key)
    unit = coordinator.data["L1.001"]
    updated = make_unit()
    unit.refresh = AsyncMock(return_value=updated)
    entity = CoolmasterButton(coordinator, "L1.001", description)
    assert entity.unique_id == f"L1.001-{key}"
    await entity.async_press()
    unit._bridge._make_request.assert_awaited_once_with(command)
    unit.refresh.assert_awaited_once()
    coordinator.async_set_unit_data.assert_called_once_with(updated)
    coordinator.async_refresh.assert_not_awaited()


async def test_button_error_is_actionable(coordinator):
    unit = coordinator.data["L1.001"]
    unit._bridge._make_request.side_effect = CoolMasterNetCommandError(
        "unsupported lock"
    )
    entity = CoolmasterButton(coordinator, "L1.001", BUTTONS[0])
    with pytest.raises(HomeAssistantError, match="unsupported lock"):
        await entity.async_press()
    coordinator.async_set_unit_data.assert_not_called()


@pytest.mark.parametrize(
    "key,flag", [("lock_on", "o"), ("lock_temp", "t"), ("lock_mode", "m")]
)
@pytest.mark.parametrize("enabled", [True, False])
async def test_lock_switch_reads_back_after_command(coordinator, key, flag, enabled):
    description = next(d for d in LOCKS if d.key == key)
    unit = coordinator.data["L1.001"]
    updated = make_unit()
    updated._locks[flag] = enabled
    unit.refresh = AsyncMock(return_value=updated)
    entity = CoolmasterLock(coordinator, "L1.001", description)
    entity.async_write_ha_state = MagicMock()
    assert entity.unique_id == f"L1.001-{key}"
    assert not entity.available
    if enabled:
        await entity.async_turn_on()
    else:
        await entity.async_turn_off()
    unit._bridge._make_request.assert_awaited_once_with(
        f"lock L1.001 {'+' if enabled else '-'}{flag}"
    )
    coordinator.async_set_unit_data.assert_called_once_with(updated)
    coordinator.data["L1.001"] = updated
    entity._handle_coordinator_update()
    assert entity.available
    assert entity.is_on is enabled


async def test_lock_switch_error_preserves_state(coordinator):
    unit = coordinator.data["L1.001"]
    unit._bridge._make_request.side_effect = CoolMasterNetCommandError("unsupported")
    entity = CoolmasterLock(coordinator, "L1.001", LOCKS[0])
    with pytest.raises(HomeAssistantError, match="unsupported"):
        await entity.async_turn_on()
    coordinator.async_set_unit_data.assert_not_called()


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("L1.001 ON 23.0C 24.0C Med Cool OK - 1", True),
        ("L1.001 ON 23.0C 24.0C Med Cool OK - 0", False),
        ("L1.001 ON 23.0C 24.0C Med Cool OK -", None),
    ],
)
def test_demand_uses_public_property_and_can_be_unknown(coordinator, raw, expected):
    coordinator.data["L1.001"] = make_unit(raw)
    entity = CoolmasterDemand(coordinator, "L1.001")
    assert entity.unique_id == "L1.001-demand"
    assert entity.is_on is expected


def test_existing_entity_and_device_identifiers(coordinator):
    climate = CoolmasterClimate(coordinator, "L1.001", [HVACMode.OFF, HVACMode.COOL])
    assert climate.unique_id == "L1.001"
    assert climate.device_info.identifiers == {("coolmaster", "L1.001")}
    assert (
        CoolmasterCleanFilter(coordinator, "L1.001").unique_id == "L1.001-clean_filter"
    )
    assert ErrorSensor(coordinator, "L1.001").unique_id == "L1.001-error_code"


@pytest.mark.parametrize(
    "raw,native_unit,native_current,native_target",
    [
        (
            "L1.001 ON 20.0C 25.0C Med Cool OK - 1",
            UnitOfTemperature.CELSIUS,
            25.0,
            20.0,
        ),
        (
            "L1.001 ON 68.0F 77.0F Med Cool OK - 1",
            UnitOfTemperature.FAHRENHEIT,
            77.0,
            68.0,
        ),
    ],
)
@pytest.mark.parametrize(
    "units,display_current,display_target",
    [(METRIC_SYSTEM, 25.0, 20.0), (US_CUSTOMARY_SYSTEM, 77.0, 68.0)],
)
async def test_native_temperatures_and_ha_display_conversion(
    coordinator,
    tmp_path,
    caplog,
    raw,
    native_unit,
    native_current,
    native_target,
    units,
    display_current,
    display_target,
):
    """Exercise HA's native API and display conversion with both bridge units."""
    hass = HomeAssistant(str(tmp_path))
    hass.config.units = units
    coordinator.data["L1.001"] = make_unit(raw)
    entity = CoolmasterClimate(coordinator, "L1.001", [HVACMode.COOL])
    entity.hass = hass
    try:
        assert entity.native_temperature_unit == native_unit
        assert entity.native_current_temperature == native_current
        assert entity.native_target_temperature == native_target
        assert entity.state == "cool"
        assert entity.state_attributes["current_temperature"] == display_current
        assert entity.state_attributes["temperature"] == display_target
        # HA 2026.11 exposes the unit in state attributes; 2026.12 moves it
        # to capability attributes. Both are published on the entity state.
        attributes = entity.capability_attributes | entity.state_attributes
        assert attributes["temperature_unit"] == units.temperature_unit
        assert not [
            record.message
            for record in caplog.records
            if "deprecated" in record.message.lower()
            and "coolmaster" in record.message.lower()
        ]
    finally:
        await hass.async_stop()


def test_daikin_fan_modes_only_show_low_and_high(coordinator):
    entity = CoolmasterClimate(coordinator, "L1.001", [HVACMode.COOL], ["low", "high"])
    assert entity.fan_modes == ["low", "high"]
    assert entity.unique_id == "L1.001"


@pytest.mark.parametrize(
    "stored,expected",
    [(["low", "high"], ["low", "high"]), (None, ["low", "med", "high", "auto"])],
)
async def test_fan_mode_choice_is_applied_to_every_unit(coordinator, stored, expected):
    coordinator.data["L1.002"] = make_unit()
    config_data = {"supported_modes": ["cool"]}
    if stored is not None:
        config_data["fan_modes"] = stored
    entry = SimpleNamespace(runtime_data=coordinator, data=config_data)
    entities = []
    await setup_climate_entry(MagicMock(), entry, entities.extend)
    assert [entity.unique_id for entity in entities] == ["L1.001", "L1.002"]
    assert all(entity.fan_modes == expected for entity in entities)


@pytest.mark.parametrize(
    "fan_mode,wire_value",
    [("low", "l"), ("med", "m"), ("high", "h"), ("auto", "a")],
)
async def test_fan_mode_maps_to_documented_wire_protocol(
    coordinator, fan_mode, wire_value
):
    entity = CoolmasterClimate(coordinator, "L1.001", [HVACMode.COOL])
    entity.async_write_ha_state = MagicMock()
    unit = coordinator.data["L1.001"]
    unit.refresh = AsyncMock(return_value=unit)
    assert entity.fan_mode == "med"
    assert entity.fan_modes == ["low", "med", "high", "auto"]
    await entity.async_handle_set_fan_mode_service(fan_mode)
    unit._bridge._make_request.assert_awaited_once_with(f"fspeed L1.001 {wire_value}")


def test_climate_import_does_not_log_deprecated_temperature_api():
    """HA logs legacy property warnings at class creation, before test collection."""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import logging; logging.basicConfig(level=logging.WARNING); "
            "import custom_components.coolmaster.climate",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "provides the deprecated" not in result.stderr


def test_disappearing_unit_becomes_unavailable_and_recovers(coordinator):
    entity = CoolmasterEntity(coordinator, "L1.001")
    entity.async_write_ha_state = MagicMock()
    assert entity.available
    coordinator.data = {}
    entity._handle_coordinator_update()
    assert not entity.available
    new_unit = make_unit()
    coordinator.data = {"L1.001": new_unit}
    entity._handle_coordinator_update()
    assert entity.available
    assert entity._unit is new_unit
