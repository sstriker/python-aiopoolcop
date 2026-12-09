"""Tests for the PoolCop Client API client."""

import re
import socket

import pytest
from aiohttp import ClientError
from aioresponses import aioresponses

from aiopoolcop import (
    FiltrationTimer,
    PoolCopClientAccessExpiredError,
    PoolCopClientAPI,
    PoolCopClientAuthError,
    PoolCopClientConnectionError,
    PoolCopClientError,
    PoolCopClientNotFoundError,
    PoolCopClientRateLimitError,
    RGBWColor,
    parse_units,
)

from .conftest import (
    BASE_URL,
    COMMANDS_RESPONSE,
    DEVICE_RESPONSE,
    POOL_RESPONSE,
    POOLS_RESPONSE,
)

URL_PATTERN = re.compile(rf"^{re.escape(BASE_URL)}/.*$")


def _sent(mock_api: aioresponses, method: str, path: str):
    """Return the single request sent to ``path`` (query string ignored)."""
    calls = [
        call
        for (m, url), sent in mock_api.requests.items()
        if m == method and url.path == path
        for call in sent
    ]
    assert len(calls) == 1
    return calls[0]


# ---------------------------------------------------------------------------
# Connection & error handling
# ---------------------------------------------------------------------------


class TestErrorHandling:
    """Test HTTP error handling."""

    async def test_timeout(self, api: PoolCopClientAPI, mock_api: aioresponses):
        mock_api.get(URL_PATTERN, timeout=True)
        with pytest.raises(PoolCopClientConnectionError):
            await api.get_pools()

    async def test_client_error(self, api: PoolCopClientAPI, mock_api: aioresponses):
        mock_api.get(URL_PATTERN, exception=ClientError())
        with pytest.raises(PoolCopClientConnectionError):
            await api.get_pools()

    async def test_dns_error(self, api: PoolCopClientAPI, mock_api: aioresponses):
        mock_api.get(URL_PATTERN, exception=socket.gaierror())
        with pytest.raises(PoolCopClientConnectionError):
            await api.get_pools()

    async def test_401_auth_error(self, api: PoolCopClientAPI, mock_api: aioresponses):
        mock_api.get(URL_PATTERN, status=401)
        with pytest.raises(PoolCopClientAuthError):
            await api.get_pools()

    async def test_403_auth_error(self, api: PoolCopClientAPI, mock_api: aioresponses):
        mock_api.get(URL_PATTERN, status=403)
        with pytest.raises(PoolCopClientAuthError):
            await api.get_pools()

    async def test_auth_error_includes_body(
        self, api: PoolCopClientAPI, mock_api: aioresponses
    ):
        mock_api.get(
            URL_PATTERN, status=403, body='{"message":"Missing or invalid API key."}'
        )
        with pytest.raises(
            PoolCopClientAuthError, match=r"\(403\): .*Missing or invalid API key"
        ):
            await api.get_pools()

    async def test_404_not_found(self, api: PoolCopClientAPI, mock_api: aioresponses):
        mock_api.get(URL_PATTERN, status=404)
        with pytest.raises(PoolCopClientNotFoundError):
            await api.get_device(9999)

    async def test_429_rate_limit(self, api: PoolCopClientAPI, mock_api: aioresponses):
        mock_api.get(
            URL_PATTERN,
            status=429,
            headers={"Retry-After": "10"},
        )
        with pytest.raises(PoolCopClientRateLimitError) as exc_info:
            await api.get_pools()
        assert exc_info.value.retry_after == 10

    async def test_429_retry_after_ms(
        self, api: PoolCopClientAPI, mock_api: aioresponses
    ):
        mock_api.get(
            URL_PATTERN,
            status=429,
            payload={
                "error": "entity_rate_limit_exceeded",
                "message": "Too many requests on this device.",
                "retryAfterMs": 1872,
                "entityType": "Device",
                "entityId": 2478,
            },
        )
        with pytest.raises(PoolCopClientRateLimitError) as exc_info:
            await api.get_device(2478)
        assert exc_info.value.retry_after == 1.872

    async def test_429_longest_wait_wins(
        self, api: PoolCopClientAPI, mock_api: aioresponses
    ):
        mock_api.get(
            URL_PATTERN,
            status=429,
            headers={"Retry-After": "1"},
            payload={"retryAfterMs": 1872},
        )
        with pytest.raises(PoolCopClientRateLimitError) as exc_info:
            await api.get_device(2478)
        assert exc_info.value.retry_after == 1.872

        mock_api.get(
            URL_PATTERN,
            status=429,
            headers={"Retry-After": "2"},
            payload={"retryAfterMs": 1872},
        )
        with pytest.raises(PoolCopClientRateLimitError) as exc_info:
            await api.get_device(2478)
        assert exc_info.value.retry_after == 2

    async def test_429_without_wait(
        self, api: PoolCopClientAPI, mock_api: aioresponses
    ):
        mock_api.get(URL_PATTERN, status=429, body="slow down")
        with pytest.raises(PoolCopClientRateLimitError) as exc_info:
            await api.get_pools()
        assert exc_info.value.retry_after is None

    async def test_402_access_expired(
        self, api: PoolCopClientAPI, mock_api: aioresponses
    ):
        mock_api.get(URL_PATTERN, status=402)
        with pytest.raises(PoolCopClientAccessExpiredError):
            await api.get_device(2478)

    async def test_400_includes_detail(
        self, api: PoolCopClientAPI, mock_api: aioresponses
    ):
        mock_api.post(URL_PATTERN, status=400, body="filtrationMode is invalid")
        with pytest.raises(PoolCopClientError, match=r"400.*filtrationMode is invalid"):
            await api.set_filtration_timer(2478, "Bogus")

    async def test_502_command_failed(
        self, api: PoolCopClientAPI, mock_api: aioresponses
    ):
        mock_api.post(URL_PATTERN, status=502)
        with pytest.raises(PoolCopClientError, match="command failed"):
            await api.stop_backwash(2478)

    async def test_500_server_error(
        self, api: PoolCopClientAPI, mock_api: aioresponses
    ):
        mock_api.get(URL_PATTERN, status=500)
        with pytest.raises(PoolCopClientError):
            await api.get_pools()

    async def test_non_json_response(
        self, api: PoolCopClientAPI, mock_api: aioresponses
    ):
        mock_api.get(
            URL_PATTERN,
            body="not json",
            content_type="text/plain",
        )
        with pytest.raises(PoolCopClientError, match="Unexpected content type"):
            await api.get_pools()


# ---------------------------------------------------------------------------
# Session management
# ---------------------------------------------------------------------------


class TestSession:
    """Test session lifecycle."""

    async def test_creates_session_if_none(self, mock_api: aioresponses):
        api = PoolCopClientAPI(api_key="test-key")
        mock_api.get(URL_PATTERN, payload=POOLS_RESPONSE)
        await api.get_pools()
        assert api.session is not None
        await api.close()

    async def test_api_key_in_headers(
        self, api: PoolCopClientAPI, mock_api: aioresponses
    ):
        mock_api.get(URL_PATTERN, payload=POOLS_RESPONSE)
        await api.get_pools()
        # Find the request that was made and check headers
        for key, calls in mock_api.requests.items():
            if key[0] == "GET":
                assert calls[0].kwargs["headers"]["x-api-key"] == "test-api-key"
                break
        else:
            pytest.fail("No GET request found")

    async def test_requests_are_spaced(self, mock_api: aioresponses, monkeypatch):
        clock = [100.0]
        sleeps: list[float] = []

        async def fake_sleep(delay: float) -> None:
            sleeps.append(delay)
            clock[0] += delay

        monkeypatch.setattr("aiopoolcop.client.time.monotonic", lambda: clock[0])
        monkeypatch.setattr("aiopoolcop.client.asyncio.sleep", fake_sleep)
        mock_api.get(URL_PATTERN, payload=POOLS_RESPONSE, repeat=True)
        api = PoolCopClientAPI(api_key="k", min_request_interval=1.0)
        await api.get_pools()
        clock[0] += 0.25
        await api.get_pools()
        clock[0] += 5
        await api.get_pools()
        await api.close()
        assert sleeps == [0.75]

    async def test_context_manager(self, mock_api: aioresponses):
        mock_api.get(URL_PATTERN, payload=POOLS_RESPONSE)
        async with PoolCopClientAPI(api_key="test-key") as api:
            await api.get_pools()
            assert api.session is not None


class TestHealth:
    """GET /health: public, so no key and no spacing."""

    async def test_healthy(self, mock_api: aioresponses, monkeypatch):
        async def no_sleep(_delay: float) -> None:
            pytest.fail("check_health must not wait for a request slot")

        monkeypatch.setattr("aiopoolcop.client.asyncio.sleep", no_sleep)
        mock_api.get(f"{BASE_URL}/health", payload={"status": "ok"})
        api = PoolCopClientAPI(api_key="secret", min_request_interval=60)
        api._last_request = 1e12  # just made a request
        assert await api.check_health() is True
        call = _sent(mock_api, "GET", "/health")
        assert "x-api-key" not in call.kwargs["headers"]
        await api.close()

    @pytest.mark.parametrize(
        ("status", "payload"),
        [
            (503, {"status": "error"}),
            (200, {"status": "error"}),
            (200, ["ok"]),
        ],
    )
    async def test_unhealthy(
        self, api: PoolCopClientAPI, mock_api: aioresponses, status, payload
    ):
        mock_api.get(f"{BASE_URL}/health", status=status, payload=payload)
        assert await api.check_health() is False

    async def test_not_json(self, api: PoolCopClientAPI, mock_api: aioresponses):
        mock_api.get(f"{BASE_URL}/health", body="<html>")
        assert await api.check_health() is False

    @pytest.mark.parametrize(
        "exception", [TimeoutError(), ClientError(), socket.gaierror()]
    )
    async def test_unreachable(
        self, api: PoolCopClientAPI, mock_api: aioresponses, exception
    ):
        mock_api.get(f"{BASE_URL}/health", exception=exception)
        assert await api.check_health() is False


# ---------------------------------------------------------------------------
# Pool endpoints
# ---------------------------------------------------------------------------


class TestPools:
    """Test pool endpoints."""

    async def test_get_pools(self, api: PoolCopClientAPI, mock_api: aioresponses):
        mock_api.get(f"{BASE_URL}/pools?page=1", payload=POOLS_RESPONSE)
        pools = await api.get_pools()
        assert len(pools) == 1
        assert pools[0].id == 97138
        assert pools[0].nickname == "Striker"
        assert pools[0].latitude == 52.165958
        assert len(pools[0].devices) == 1
        assert pools[0].devices[0].id == 2478

    async def test_get_pools_all_pages(
        self, api: PoolCopClientAPI, mock_api: aioresponses
    ):
        pool = POOLS_RESPONSE["data"][0]
        mock_api.get(
            f"{BASE_URL}/pools?page=1",
            payload={**POOLS_RESPONSE, "hasNextPage": True, "totalPages": 2},
        )
        mock_api.get(
            f"{BASE_URL}/pools?page=2",
            payload={
                **POOLS_RESPONSE,
                "currentPage": 2,
                "totalPages": 2,
                "hasPreviousPage": True,
                "data": [{**pool, "id": 97139}],
            },
        )
        pools = await api.get_pools()
        assert [p.id for p in pools] == [97138, 97139]

    async def test_get_pools_single_page(
        self, api: PoolCopClientAPI, mock_api: aioresponses
    ):
        mock_api.get(
            f"{BASE_URL}/pools?page=3",
            payload={**POOLS_RESPONSE, "currentPage": 3, "hasNextPage": True},
        )
        pools = await api.get_pools(page=3)
        assert [p.id for p in pools] == [97138]

    async def test_get_pools_stops_at_max_pages(
        self, api: PoolCopClientAPI, mock_api: aioresponses, monkeypatch
    ):
        monkeypatch.setattr("aiopoolcop.client.MAX_PAGES", 3)
        mock_api.get(
            re.compile(rf"^{re.escape(BASE_URL)}/pools\?page=\d+$"),
            payload={**POOLS_RESPONSE, "hasNextPage": True},
            repeat=True,
        )
        pools = await api.get_pools()
        assert len(pools) == 3

    async def test_get_pools_non_dict_response(
        self, api: PoolCopClientAPI, mock_api: aioresponses
    ):
        mock_api.get(f"{BASE_URL}/pools?page=1", payload=[])
        assert await api.get_pools() == []
        mock_api.get(f"{BASE_URL}/pools?page=2", payload=[])
        assert await api.get_pools(page=2) == []

    async def test_get_pool(self, api: PoolCopClientAPI, mock_api: aioresponses):
        mock_api.get(f"{BASE_URL}/pools/97138", payload=POOL_RESPONSE)
        pool = await api.get_pool(97138)
        assert pool.id == 97138
        assert pool.city == "TestCity"
        assert pool.timezone == "Europe/Amsterdam"


# ---------------------------------------------------------------------------
# Device endpoints
# ---------------------------------------------------------------------------


class TestDevice:
    """Test device endpoints."""

    async def test_get_devices(self, api: PoolCopClientAPI, mock_api: aioresponses):
        paginated = {
            "currentPage": 1,
            "pageSize": 100,
            "totalCount": 1,
            "totalPages": 1,
            "hasPreviousPage": False,
            "hasNextPage": False,
            "data": [DEVICE_RESPONSE],
        }
        mock_api.get(
            re.compile(rf"{re.escape(BASE_URL)}/devices(\?.*)?$"),
            payload=paginated,
        )
        devices = await api.get_devices()
        assert len(devices) == 1
        assert devices[0].id == 2478

    async def test_get_devices_page(
        self, api: PoolCopClientAPI, mock_api: aioresponses
    ):
        mock_api.get(
            f"{BASE_URL}/devices?page=2",
            payload={"hasNextPage": False, "data": [DEVICE_RESPONSE]},
        )
        devices = await api.get_devices(page=2)
        assert [d.id for d in devices] == [2478]

    async def test_units_header(self, api: PoolCopClientAPI, mock_api: aioresponses):
        assert api.units == {}
        mock_api.get(
            f"{BASE_URL}/devices/2478",
            payload=DEVICE_RESPONSE,
            headers={"units": "temperature=[degF],pressure=[psi],volume=[gal_us]"},
        )
        await api.get_device(2478)
        assert api.units == {
            "temperature": "[degF]",
            "pressure": "[psi]",
            "volume": "[gal_us]",
        }

    async def test_get_alarms(self, api: PoolCopClientAPI, mock_api: aioresponses):
        mock_api.get(
            f"{BASE_URL}/alarms",
            payload={
                "older": [
                    {
                        "code": "ORPLow",
                        "severity": "Warning",
                        "label": "ORP low",
                        "description": "The ORP value is below the low threshold.",
                    },
                    {"code": "", "severity": "Remind", "label": "", "description": ""},
                ],
                "poolCopInfinityPoolCopCoreOrSpaceProSpaceSatellite": [
                    {
                        "code": "ORPLow",
                        "severity": "Error",
                        "label": "ORP too low",
                        "description": "",
                    },
                    {
                        "code": "WaterLevelLow",
                        "severity": "Failure",
                        "label": "Water level low",
                        "description": "",
                    },
                ],
            },
        )
        catalog = await api.get_alarms()
        assert [a.code for a in catalog.older] == ["ORPLow"]
        assert catalog.older[0].severity == "Warning"
        assert catalog.older[0].description.startswith("The ORP value")

        older = catalog.for_model("PoolCop Evolution / SPACE Evolution")
        assert older["ORPLow"].label == "ORP low"
        # Codes missing from the family fall back to the other one
        assert older["WaterLevelLow"].severity == "Failure"

        newer = catalog.for_model(
            "PoolCop Infinity - PoolCop Core / SPACE Pro - SPACE Satellite"
        )
        assert newer["ORPLow"].label == "ORP too low"

    async def test_get_alarms_empty(
        self, api: PoolCopClientAPI, mock_api: aioresponses
    ):
        mock_api.get(f"{BASE_URL}/alarms", payload=[])
        catalog = await api.get_alarms()
        assert catalog.for_model("") == {}

    async def test_get_device(self, api: PoolCopClientAPI, mock_api: aioresponses):
        mock_api.get(f"{BASE_URL}/devices/2478", payload=DEVICE_RESPONSE)
        device = await api.get_device(2478)
        assert device.id == 2478
        assert device.timezone == "Europe/Amsterdam"
        assert device.nickname == "Striker"
        assert device.is_fully_connected is True

        # State
        assert device.state.ph == 7.5
        assert device.state.orp == 810
        assert device.state.water_temperature == 27.2
        assert device.state.mains_voltage == 187
        assert device.state.service_mode is False
        assert device.state.ph_dosing is False
        assert device.state.alarms == ["PressureLowPump1"]

        # Pumps
        assert len(device.state.pumps) == 1
        pump = device.state.pumps[0]
        assert pump.running_status == "TimerMode"
        assert pump.filtration_mode == "Timer"
        assert pump.number_of_speeds == "Speed3"
        assert pump.pump_state is True
        assert pump.current_speed == "Speed1"
        assert pump.pressure == 76.5

        # Settings
        assert device.settings.pool.volume == 77
        assert device.settings.pool.type == "RimflowTypeB"
        assert device.settings.ph.set_point == 7.5
        assert device.settings.ph.mode == "phMinus"
        assert device.settings.disinfection.orp.set_point == 770
        assert len(device.settings.filtrations) == 1
        assert len(device.settings.filtrations[0].timers) == 2
        assert device.settings.filtrations[0].pump_type == "BaduEcoTouch"

        # Aux settings
        assert len(device.settings.auxs) == 1
        assert device.settings.auxs[0].label == "TransferPump"
        assert device.settings.auxs[0].friendly_name == "Apf"

        # Equipments
        assert device.equipments_info.has_ph_sensor is True
        assert device.equipments_info.has_jet_stream is False

        # History
        assert device.history.last_backwash_date == "2026-05-16T11:03:00"

        # Version
        assert device.version_info.poolcop_version == "44.9.0"
        assert device.version_info.model == "Evolution"

    async def test_get_commands(self, api: PoolCopClientAPI, mock_api: aioresponses):
        mock_api.get(
            f"{BASE_URL}/devices/2478/commands?page=1", payload=COMMANDS_RESPONSE
        )
        commands = await api.get_commands(2478)
        assert len(commands) == 1
        assert commands[0].id == 7779477
        assert commands[0].user == "Test User"
        assert commands[0].is_delivered is True


# ---------------------------------------------------------------------------
# Interaction endpoints
# ---------------------------------------------------------------------------


class TestInteractions:
    """Test device interaction endpoints."""

    async def test_set_pump(self, api: PoolCopClientAPI, mock_api: aioresponses):
        mock_api.post(
            re.compile(rf"{re.escape(BASE_URL)}/devices/2478/interactions/pumpstate"),
            status=202,
        )
        await api.set_pump(2478, on=True)

    async def test_set_pump_speed(self, api: PoolCopClientAPI, mock_api: aioresponses):
        mock_api.post(
            re.compile(rf"{re.escape(BASE_URL)}/devices/2478/interactions/pumpspeed"),
            status=202,
        )
        await api.set_pump_speed(2478, "Speed2")

    async def test_set_pump_forced(self, api: PoolCopClientAPI, mock_api: aioresponses):
        mock_api.post(
            re.compile(rf"{re.escape(BASE_URL)}/devices/2478/interactions/pumpforced"),
            status=202,
        )
        await api.set_pump_forced(2478, "Forced24H")

    async def test_set_valve_position(
        self, api: PoolCopClientAPI, mock_api: aioresponses
    ):
        mock_api.post(
            re.compile(
                rf"{re.escape(BASE_URL)}/devices/2478/interactions/valveposition"
            ),
            status=202,
        )
        await api.set_valve_position(2478, "Backwash")

    async def test_stop_backwash(self, api: PoolCopClientAPI, mock_api: aioresponses):
        url = f"{BASE_URL}/devices/2478/interactions/stopbackwash"
        mock_api.post(url, status=202)
        await api.stop_backwash(2478)
        _sent(mock_api, "POST", "/devices/2478/interactions/stopbackwash")

    @pytest.mark.parametrize(
        ("open_valve", "state"), [(True, "true"), (False, "false")]
    )
    async def test_set_water_valve(
        self, api: PoolCopClientAPI, mock_api: aioresponses, open_valve, state
    ):
        mock_api.post(
            f"{BASE_URL}/devices/2478/interactions/watervalve?state={state}",
            status=202,
        )
        await api.set_water_valve(2478, open_valve=open_valve)
        _sent(mock_api, "POST", "/devices/2478/interactions/watervalve")

    async def test_get_water_valve_options(
        self, api: PoolCopClientAPI, mock_api: aioresponses
    ):
        mock_api.add(
            f"{BASE_URL}/devices/2478/interactions/watervalve",
            "OPTIONS",
            payload={
                "canOpen": False,
                "openBlockedReason": "A water level alarm is active.",
                "canClose": True,
            },
        )
        options = await api.get_water_valve_options(2478)
        assert options.can_open is False
        assert options.open_blocked_reason == "A water level alarm is active."
        assert options.can_close is True
        assert options.close_blocked_reason is None

    async def test_get_water_valve_options_empty(
        self, api: PoolCopClientAPI, mock_api: aioresponses
    ):
        mock_api.add(
            f"{BASE_URL}/devices/2478/interactions/watervalve", "OPTIONS", payload=[]
        )
        options = await api.get_water_valve_options(2478)
        assert options.can_open is False
        assert options.can_close is False

    async def test_set_dmx_static_color(
        self, api: PoolCopClientAPI, mock_api: aioresponses
    ):
        mock_api.post(
            re.compile(rf"{re.escape(BASE_URL)}/devices/2478/interactions/dmx"),
            status=202,
        )
        await api.set_dmx(
            2478,
            on=True,
            mode="StaticColor",
            brightness=80,
            color=RGBWColor(red=255, blue=128),
        )
        call = _sent(mock_api, "POST", "/devices/2478/interactions/dmx")
        assert call.kwargs["params"] == {
            "state": "true",
            "mode": "StaticColor",
            "brightness": 80,
        }
        assert call.kwargs["json"] == {"red": 255, "green": 0, "blue": 128, "white": 0}

    async def test_set_dmx_rainbow(self, api: PoolCopClientAPI, mock_api: aioresponses):
        mock_api.post(
            re.compile(rf"{re.escape(BASE_URL)}/devices/2478/interactions/dmx"),
            status=202,
        )
        await api.set_dmx(
            2478, on=True, mode="RainbowSynced", brightness=50, cycle_duration="Slow"
        )
        call = _sent(mock_api, "POST", "/devices/2478/interactions/dmx")
        assert call.kwargs["params"] == {
            "state": "true",
            "mode": "RainbowSynced",
            "brightness": 50,
            "cycleDuration": "Slow",
        }
        assert call.kwargs["json"] is None

    async def test_set_dmx_off_ignores_the_rest(
        self, api: PoolCopClientAPI, mock_api: aioresponses
    ):
        mock_api.post(
            re.compile(rf"{re.escape(BASE_URL)}/devices/2478/interactions/dmx"),
            status=202,
        )
        await api.set_dmx(
            2478, on=False, mode="StaticColor", brightness=80, color=RGBWColor()
        )
        call = _sent(mock_api, "POST", "/devices/2478/interactions/dmx")
        assert call.kwargs["params"] == {"state": "false"}
        assert call.kwargs["json"] is None

    async def test_set_filtration_timer_mode_only(
        self, api: PoolCopClientAPI, mock_api: aioresponses
    ):
        url = f"{BASE_URL}/devices/2478/interactions/filtrationtimer?filtrationMode=EcoPlus"
        mock_api.post(url, status=202)
        await api.set_filtration_timer(2478, "EcoPlus")
        call = _sent(mock_api, "POST", "/devices/2478/interactions/filtrationtimer")
        assert call.kwargs["params"] == {"filtrationMode": "EcoPlus"}
        assert call.kwargs["json"] is None

    async def test_set_filtration_timer_with_timers(
        self, api: PoolCopClientAPI, mock_api: aioresponses
    ):
        url = (
            f"{BASE_URL}/devices/2478/interactions/filtrationtimer"
            "?filtrationMode=Timer&filtrationId=1"
        )
        mock_api.post(url, status=202)
        await api.set_filtration_timer(
            2478,
            "Timer",
            timers=[
                FiltrationTimer(
                    id=1, enabled=True, time_on="08:00:00", time_off="12:00:00"
                ),
                FiltrationTimer(id=2),
            ],
            filtration_id=1,
        )
        call = _sent(mock_api, "POST", "/devices/2478/interactions/filtrationtimer")
        assert call.kwargs["params"] == {"filtrationMode": "Timer", "filtrationId": 1}
        assert call.kwargs["json"] == [
            {"id": 1, "enabled": True, "timeOn": "08:00:00", "timeOff": "12:00:00"},
            {"id": 2, "enabled": False, "timeOn": "00:00:00", "timeOff": "00:00:00"},
        ]

    async def test_set_auxiliary(self, api: PoolCopClientAPI, mock_api: aioresponses):
        mock_api.post(
            re.compile(rf"{re.escape(BASE_URL)}/devices/2478/interactions/auxstate"),
            status=202,
        )
        await api.set_auxiliary(2478, "None", 4, on=True)

    async def test_set_heating_setpoint(
        self, api: PoolCopClientAPI, mock_api: aioresponses
    ):
        mock_api.post(
            re.compile(
                rf"{re.escape(BASE_URL)}/devices/2478/interactions/heatingsetpoint"
            ),
            status=202,
        )
        await api.set_heating_setpoint(2478, 28.5, aux_id=4)

    async def test_set_jet_stream(self, api: PoolCopClientAPI, mock_api: aioresponses):
        mock_api.post(
            re.compile(
                rf"{re.escape(BASE_URL)}/devices/2478/interactions/jetstreamstate"
            ),
            status=202,
        )
        await api.set_jet_stream(2478, on=True)

    async def test_clear_alarm(self, api: PoolCopClientAPI, mock_api: aioresponses):
        mock_api.delete(
            re.compile(rf"{re.escape(BASE_URL)}/devices/2478/interactions/clearalarm"),
            status=202,
        )
        await api.clear_alarm(2478, "PressureLowPump1")

    async def test_clear_all_alarms(
        self, api: PoolCopClientAPI, mock_api: aioresponses
    ):
        mock_api.delete(
            re.compile(rf"{re.escape(BASE_URL)}/devices/2478/interactions/clearalarms"),
            status=202,
        )
        await api.clear_all_alarms(2478)


# ---------------------------------------------------------------------------
# Backwards compatibility
# ---------------------------------------------------------------------------


class TestCompat:
    """Test backwards-compatible aliases."""

    def test_cloud_api_alias(self):
        from aiopoolcop import PoolCopCloudAPI

        assert PoolCopCloudAPI is PoolCopClientAPI

    def test_cloud_exception_aliases(self):
        from aiopoolcop import (
            PoolCopCloudAuthError,
            PoolCopCloudConnectionError,
            PoolCopCloudError,
            PoolCopCloudNotFoundError,
            PoolCopCloudRateLimitError,
        )

        assert PoolCopCloudError is PoolCopClientError
        assert PoolCopCloudAuthError is PoolCopClientAuthError
        assert PoolCopCloudConnectionError is PoolCopClientConnectionError
        assert PoolCopCloudNotFoundError is PoolCopClientNotFoundError
        assert PoolCopCloudRateLimitError is PoolCopClientRateLimitError


class TestParseUnits:
    """Test the units header parser."""

    def test_parse(self):
        assert parse_units("temperature=Cel, pressure=kPa,flowRate=m3/h") == {
            "temperature": "Cel",
            "pressure": "kPa",
            "flowRate": "m3/h",
        }

    def test_ignores_malformed_parts(self):
        assert parse_units("garbage,=x,volume=m3,") == {"volume": "m3"}
