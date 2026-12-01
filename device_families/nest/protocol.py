"""Google Nest protocol adapter (SDM API)."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from jarvis_command_sdk import (
    IJarvisDeviceProtocol,
    DiscoveredDevice,
    DeviceControlResult,
    IJarvisButton,
    JarvisSecret,
    AuthenticationConfig,
    JarvisStorage,
)

try:  # SDK 0.20.0+; on an older SDK the protocol still loads and live view stays off
    from jarvis_command_sdk import LiveStream
except ImportError:
    LiveStream = None  # type: ignore[assignment,misc]

try:  # SDK 0.21.0+: WebRTC-only cameras (newer Nest doorbells)
    from jarvis_command_sdk import WebRtcStream
except ImportError:
    WebRtcStream = None  # type: ignore[assignment,misc]

try:
    from jarvis_log_client import JarvisLogger
except ImportError:
    import logging

    class JarvisLogger:
        def __init__(self, **kw: Any) -> None:
            self._log = logging.getLogger(kw.get("service", __name__))

        def info(self, msg: str, **kw: Any) -> None:
            self._log.info(msg)

        def warning(self, msg: str, **kw: Any) -> None:
            self._log.warning(msg)

        def error(self, msg: str, **kw: Any) -> None:
            self._log.error(msg)

        def debug(self, msg: str, **kw: Any) -> None:
            self._log.debug(msg)


logger = JarvisLogger(service="device.nest")

_storage = JarvisStorage("nest")

DEFAULT_CLIENT_ID: str = "683175564329-24fi9h6hck48hfrbjhb24vf12680e5ec.apps.googleusercontent.com"
SDM_API_BASE: str = "https://smartdevicemanagement.googleapis.com/v1"

_SDM_TYPE_TO_DOMAIN: dict[str, str] = {
    "sdm.devices.types.THERMOSTAT": "climate",
    "sdm.devices.types.CAMERA": "camera",
    "sdm.devices.types.DOORBELL": "camera",
    "sdm.devices.types.DISPLAY": "camera",
}

_SDM_TYPE_TO_MODEL: dict[str, str] = {
    "sdm.devices.types.THERMOSTAT": "Nest Thermostat",
    "sdm.devices.types.CAMERA": "Nest Cam",
    "sdm.devices.types.DOORBELL": "Nest Doorbell",
    "sdm.devices.types.DISPLAY": "Nest Hub Max",
}


def _slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


def _f_to_c(f: float) -> float:
    return (f - 32.0) * 5.0 / 9.0


def _c_to_f(c: float) -> float:
    return c * 9.0 / 5.0 + 32.0


def _extract_device_name(traits: dict[str, Any]) -> str:
    info: dict[str, Any] = traits.get("sdm.devices.traits.Info", {})
    custom_name: str = info.get("customName", "")
    if custom_name:
        return custom_name

    room_info: dict[str, Any] = traits.get("sdm.structures.traits.RoomInfo", {})
    room_name: str = room_info.get("customName", "")
    if room_name:
        return room_name

    return ""


class NestProtocol(IJarvisDeviceProtocol):
    """Google Nest SDM API protocol adapter."""

    protocol_name: str = "nest"
    friendly_name: str = "Google Nest"
    supported_domains: list[str] = ["climate", "camera"]
    connection_type: str = "cloud"

    def _get_project_id(self) -> str | None:
        return _storage.get_secret("NEST_PROJECT_ID")

    def _get_access_token(self) -> str | None:
        return _storage.get_secret("NEST_ACCESS_TOKEN")

    def _get_temp_unit(self) -> str:
        unit: str | None = _storage.get_secret("NEST_TEMP_UNIT")
        if unit and unit.upper() in ("C", "F"):
            return unit.upper()
        return "F"

    def _get_client_id(self) -> str:
        override: str | None = _storage.get_secret("NEST_CLIENT_ID")
        return override if override else DEFAULT_CLIENT_ID

    def _get_web_client_id(self) -> str | None:
        return _storage.get_secret("NEST_WEB_CLIENT_ID")

    def _get_web_client_secret(self) -> str | None:
        return _storage.get_secret("NEST_WEB_CLIENT_SECRET")

    def _has_camera_support(self) -> bool:
        """Camera support requires the toggle + Web Application OAuth credentials."""
        return (
            _storage.get_secret("NEST_CAMERA_SUPPORT") == "on"
            and bool(self._get_web_client_id() and self._get_web_client_secret())
        )

    async def get_stream_source(self, device: DiscoveredDevice) -> str | None:
        """Build a go2rtc ``nest:`` source URL for a Nest camera/doorbell.

        The node hands this string to command-center, which registers it with
        go2rtc verbatim (command-center owns no Nest specifics). go2rtc's nest
        source treats ``protocols`` as a hard switch: ``protocols=RTSP`` forces
        GenerateRtspStream — which WebRTC-only devices (the battery Nest Doorbell/
        Cam) reject with HTTP 400 — while WebRTC is selected by OMITTING the param.
        We prefer WebRTC and only send ``protocols=RTSP`` for devices that support
        RTSP but not WebRTC.
        """
        if not self._has_camera_support():
            return None

        client_id: str | None = self._get_web_client_id()
        client_secret: str | None = self._get_web_client_secret()
        refresh_token: str | None = _storage.get_secret("NEST_REFRESH_TOKEN")
        project_id: str | None = self._get_project_id()
        if not (client_id and client_secret and refresh_token and project_id):
            return None

        cloud_id: str = device.cloud_id or ""
        nest_device_id: str = cloud_id.rsplit("/", 1)[-1] if "/" in cloud_id else cloud_id
        if not nest_device_id:
            return None

        from urllib.parse import urlencode

        params: dict[str, str] = {
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "project_id": project_id,
            "device_id": nest_device_id,
        }
        if await self._camera_requires_rtsp(cloud_id):
            params["protocols"] = "RTSP"
        return f"nest:?{urlencode(params)}"

    async def get_live_stream(self, device: DiscoveredDevice) -> "LiveStream | None":
        """An RTSPS stream for a Nest camera that supports RTSP (wired Nest Hello, Nest Cam IQ...).

        Calls GenerateRtspStream with the access token this package keeps; only the stream URL
        (its short-lived stream token) leaves the package. WebRTC-only devices (the battery
        Nest Doorbell/Cam) answer 400 and get None.
        """
        if LiveStream is None or _storage.get_secret("NEST_CAMERA_SUPPORT") != "on":
            return None
        results = await self._execute_camera_command(
            device.cloud_id or "", "sdm.devices.commands.CameraLiveStream.GenerateRtspStream", {}
        )
        url: str = (results or {}).get("streamUrls", {}).get("rtspUrl", "")
        if not url:
            return None
        return self._live_stream(url, results)

    async def extend_live_stream(self, device: DiscoveredDevice, extension: dict[str, Any]) -> "LiveStream | None":
        """ExtendRtspStream: the open RTSP session keeps playing with a later expiry."""
        if LiveStream is None or not extension.get("token") or not extension.get("url"):
            return None
        results = await self._execute_camera_command(
            device.cloud_id or "",
            "sdm.devices.commands.CameraLiveStream.ExtendRtspStream",
            {"streamExtensionToken": extension["token"]},
        )
        if results is None:
            return None
        return self._live_stream(extension["url"], results)

    async def get_webrtc_stream(self, device: DiscoveredDevice, offer_sdp: str) -> "WebRtcStream | None":
        """GenerateWebRtcStream: Google's SDP answer to Jarvis's offer, for cameras whose
        supportedProtocols is WEB_RTC only (battery and newer wired Nest doorbells/cams).

        Google requires the offer's m-lines in the order audio, video, application, audio
        recvonly (Opus), and the answer used within 30 seconds; Jarvis builds it so.
        """
        if WebRtcStream is None or _storage.get_secret("NEST_CAMERA_SUPPORT") != "on" or not offer_sdp:
            return None
        results = await self._execute_camera_command(
            device.cloud_id or "", "sdm.devices.commands.CameraLiveStream.GenerateWebRtcStream", {"offerSdp": offer_sdp}
        )
        answer: str = (results or {}).get("answerSdp", "")
        if not answer:
            return None
        return self._webrtc_stream(answer, results)

    async def extend_webrtc_stream(self, device: DiscoveredDevice, extension: dict[str, Any]) -> "WebRtcStream | None":
        """ExtendWebRtcStream: the session keeps going with a later expiry."""
        if WebRtcStream is None or not extension.get("media_session_id"):
            return None
        results = await self._execute_camera_command(
            device.cloud_id or "",
            "sdm.devices.commands.CameraLiveStream.ExtendWebRtcStream",
            {"mediaSessionId": extension["media_session_id"]},
        )
        if results is None:
            return None
        return self._webrtc_stream("", results, extension["media_session_id"])

    @staticmethod
    def _webrtc_stream(answer: str, results: dict[str, Any], session: str = "") -> "WebRtcStream":
        expires: datetime | None = None
        raw: str = results.get("expiresAt", "")
        if raw:
            try:
                expires = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            except ValueError:
                expires = None
        sid: str = results.get("mediaSessionId", "") or session
        return WebRtcStream(answer, expires_at=expires, extension={"media_session_id": sid} if sid else {})

    @staticmethod
    def _live_stream(url: str, results: dict[str, Any]) -> "LiveStream":
        expires: datetime | None = None
        raw: str = results.get("expiresAt", "")
        if raw:
            try:
                expires = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            except ValueError:
                expires = None
        token: str = results.get("streamExtensionToken", "")
        return LiveStream(url, expires_at=expires, extension={"token": token, "url": url} if token else {})

    async def _execute_camera_command(self, cloud_id: str, command: str, params: dict[str, Any]) -> dict[str, Any] | None:
        """POST an SDM executeCommand; the results dict, or None on any failure (logged without URLs)."""
        access_token: str | None = self._get_access_token()
        if not access_token or not cloud_id:
            return None
        try:
            import httpx
        except ImportError:
            return None
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.post(
                    f"{SDM_API_BASE}/{cloud_id}:executeCommand",
                    headers={"Authorization": f"Bearer {access_token}"},
                    json={"command": command, "params": params},
                )
            if resp.status_code != 200:
                logger.warning("Nest camera command failed", command=command, status=resp.status_code)
                return None
            return resp.json().get("results", {})
        except Exception as e:
            logger.warning("Nest camera command errored", command=command, error=type(e).__name__)
            return None

    async def _camera_requires_rtsp(self, cloud_id: str) -> bool:
        """True only if the device supports RTSP but NOT WebRTC.

        Reads CameraLiveStream.supportedProtocols via a read-only SDM GET. On any
        failure we return False (→ WebRTC / omit the param), the safe default for
        modern Nest cameras — an RTSP fallback would re-break WebRTC-only doorbells.
        """
        access_token: str | None = self._get_access_token()
        if not access_token or not cloud_id:
            return False
        try:
            import httpx
        except ImportError:
            return False
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.get(
                    f"{SDM_API_BASE}/{cloud_id}",
                    headers={"Authorization": f"Bearer {access_token}"},
                )
            if resp.status_code != 200:
                logger.warning(
                    "Nest supportedProtocols lookup failed; defaulting to WebRTC",
                    status=resp.status_code,
                )
                return False
            trait: dict[str, Any] = resp.json().get("traits", {}).get(
                "sdm.devices.traits.CameraLiveStream", {}
            )
            protocols: list[str] = trait.get("supportedProtocols", []) or []
            return "RTSP" in protocols and "WEB_RTC" not in protocols
        except Exception as e:
            logger.warning(
                "Nest supportedProtocols lookup errored; defaulting to WebRTC",
                error=str(e),
            )
            return False

    @property
    def required_secrets(self) -> list[JarvisSecret]:
        base: list[JarvisSecret] = [
            JarvisSecret("NEST_PROJECT_ID", "SDM Device Access project ID", "integration", "string", required=True, is_sensitive=False, friendly_name="Project ID"),
            JarvisSecret("NEST_TEMP_UNIT", "Temperature unit: F or C (default F)", "integration", "string", required=False, is_sensitive=False, friendly_name="Temperature Unit"),
            JarvisSecret(
                "NEST_CAMERA_SUPPORT", "Enable live camera/doorbell streaming",
                "integration", "string", required=False, is_sensitive=False,
                friendly_name="Camera Support",
                enum_values=["off", "on"],
            ),
        ]

        if _storage.get_secret("NEST_CAMERA_SUPPORT") == "on":
            base.extend([
                JarvisSecret("NEST_WEB_CLIENT_ID", "Web Application OAuth client ID", "integration", "string", required=True, is_sensitive=False, friendly_name="Web Client ID"),
                JarvisSecret("NEST_WEB_CLIENT_SECRET", "Web Application OAuth client secret", "integration", "string", required=True, friendly_name="Web Client Secret"),
                JarvisSecret("NEST_REFRESH_TOKEN", "OAuth refresh token (managed automatically)", "integration", "string", required=False, friendly_name="Refresh Token"),
            ])

        return base

    @property
    def authentication(self) -> AuthenticationConfig:
        if self._has_camera_support():
            # Web Application OAuth — token works with go2rtc for camera streaming.
            # Web clients require https:// redirect URIs, so we use the relay
            # bounce flow (no native_redirect_uri). The relay URL must be added
            # to the Web client's authorized redirect URIs in Google Cloud Console.
            web_client_id: str = self._get_web_client_id()  # type: ignore[assignment]
            web_client_secret: str = self._get_web_client_secret()  # type: ignore[assignment]
            project_id = self._get_project_id()
            if project_id:
                authorize_url = f"https://nestservices.google.com/partnerconnections/{project_id}/auth"
            else:
                authorize_url = "https://nestservices.google.com/partnerconnections/auth"

            return AuthenticationConfig(
                type="oauth",
                provider="google_nest",
                friendly_name="Google Nest",
                client_id=web_client_id,
                keys=["access_token", "refresh_token"],
                authorize_url=authorize_url,
                exchange_url="https://oauth2.googleapis.com/token",
                client_secret=web_client_secret,
                scopes=["https://www.googleapis.com/auth/sdm.service"],
                supports_pkce=False,
                requires_background_refresh=True,
                extra_authorize_params={"access_type": "offline", "prompt": "consent"},
                refresh_token_secret_key="NEST_REFRESH_TOKEN",
            )

        # Default: iOS/PKCE flow — thermostat only, no camera streaming
        client_id: str = self._get_client_id()
        project_id = self._get_project_id()
        if project_id:
            authorize_url = (
                f"https://nestservices.google.com/partnerconnections/{project_id}/auth"
            )
        else:
            authorize_url = "https://nestservices.google.com/partnerconnections/auth"

        return AuthenticationConfig(
            type="oauth",
            provider="google_nest",
            friendly_name="Google Nest",
            client_id=client_id,
            keys=["access_token", "refresh_token"],
            authorize_url=authorize_url,
            exchange_url="https://oauth2.googleapis.com/token",
            scopes=["https://www.googleapis.com/auth/sdm.service"],
            supports_pkce=True,
            extra_authorize_params={"access_type": "offline", "prompt": "consent"},
            requires_background_refresh=True,
            refresh_token_secret_key="NEST_REFRESH_TOKEN",
            native_redirect_uri=(
                f"com.googleusercontent.apps."
                f"{client_id.removesuffix('.apps.googleusercontent.com')}:/oauthredirect"
            ),
        )

    @property
    def supported_actions(self) -> list[IJarvisButton]:
        return [
            IJarvisButton(button_text="Turn On", button_action="turn_on", button_type="primary", button_icon="thermostat"),
            IJarvisButton(button_text="Turn Off", button_action="turn_off", button_type="secondary", button_icon="thermostat-off"),
        ]

    def store_auth_values(self, values: dict[str, str]) -> None:
        if "access_token" in values:
            _storage.set_secret("NEST_ACCESS_TOKEN", values["access_token"])
        if "refresh_token" in values:
            _storage.set_secret("NEST_REFRESH_TOKEN", values["refresh_token"])
        try:
            from services.command_auth_service import clear_auth_flag
            clear_auth_flag("google_nest")
        except ImportError:
            pass

    async def discover(self, timeout: int = 5) -> list[DiscoveredDevice]:
        project_id: str | None = self._get_project_id()
        access_token: str | None = self._get_access_token()

        if not project_id:
            logger.error("NEST_PROJECT_ID not configured")
            return []
        if not access_token:
            logger.error("NEST_ACCESS_TOKEN not configured — complete OAuth setup first")
            return []

        try:
            import httpx
        except ImportError:
            logger.error("httpx is not installed. Run: pip install httpx")
            return []

        devices: list[DiscoveredDevice] = []
        headers: dict[str, str] = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        }

        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.get(
                    f"{SDM_API_BASE}/enterprises/{project_id}/devices",
                    headers=headers,
                )
                if resp.status_code == 401:
                    logger.error("Nest access token expired — re-authenticate")
                    return []
                if resp.status_code != 200:
                    logger.error(f"Nest API returned {resp.status_code}: {resp.text}")
                    return []

                data: dict[str, Any] = resp.json()
                raw_devices: list[dict[str, Any]] = data.get("devices", [])

                for dev in raw_devices:
                    device_type: str = dev.get("type", "")
                    domain: str = _SDM_TYPE_TO_DOMAIN.get(device_type, "")
                    if not domain:
                        continue

                    cloud_id: str = dev.get("name", "")
                    traits: dict[str, Any] = dev.get("traits", {})
                    device_name: str = _extract_device_name(traits)
                    model: str = _SDM_TYPE_TO_MODEL.get(device_type, "Nest Device")

                    if not device_name:
                        device_name = model

                    device_id: str = _slugify(device_name) if device_name else _slugify(cloud_id)

                    devices.append(
                        DiscoveredDevice(
                            entity_id=device_id,
                            name=device_name,
                            domain=domain,
                            protocol=self.protocol_name,
                            model=model,
                            manufacturer="Google",
                            cloud_id=cloud_id,
                            extra={"sdm_type": device_type},
                        )
                    )

        except Exception as e:
            logger.error(f"Nest discovery failed: {e}")
            return []

        logger.info(f"Nest discovery found {len(devices)} device(s)")
        return devices

    async def control(
        self, device: DiscoveredDevice, action: str, params: dict[str, Any] | None = None,
    ) -> DeviceControlResult:
        entity_id: str = device.entity_id
        cloud_id: str = device.cloud_id or ""
        access_token: str | None = self._get_access_token()
        if not access_token:
            return DeviceControlResult(
                success=False, entity_id=entity_id, action=action,
                error="NEST_ACCESS_TOKEN not configured — complete OAuth setup",
            )

        try:
            import httpx
        except ImportError:
            return DeviceControlResult(
                success=False, entity_id=entity_id, action=action,
                error="httpx is not installed. Run: pip install httpx",
            )

        params = params or {}
        if not cloud_id:
            return DeviceControlResult(success=False, entity_id=entity_id, action=action, error="No cloud device ID available")

        headers: dict[str, str] = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        }

        command: str = ""
        command_params: dict[str, Any] = {}
        temp_unit: str = self._get_temp_unit()

        if action == "set_temperature":
            temp_value: float = float(params.get("temperature", 72))

            if temp_unit == "F":
                temp_celsius: float = _f_to_c(temp_value)
            else:
                temp_celsius = temp_value

            command = "sdm.devices.commands.ThermostatTemperatureSetpoint.SetHeat"
            command_params = {"heatCelsius": round(temp_celsius, 1)}

            mode: str = params.get("setpoint_mode", "heat").lower()
            if mode == "cool":
                command = "sdm.devices.commands.ThermostatTemperatureSetpoint.SetCool"
                command_params = {"coolCelsius": round(temp_celsius, 1)}
            elif mode == "range":
                heat_temp: float = float(params.get("heat_temperature", temp_value - 2))
                cool_temp: float = float(params.get("cool_temperature", temp_value + 2))
                if temp_unit == "F":
                    heat_celsius: float = _f_to_c(heat_temp)
                    cool_celsius: float = _f_to_c(cool_temp)
                else:
                    heat_celsius = heat_temp
                    cool_celsius = cool_temp
                command = "sdm.devices.commands.ThermostatTemperatureSetpoint.SetRange"
                command_params = {
                    "heatCelsius": round(heat_celsius, 1),
                    "coolCelsius": round(cool_celsius, 1),
                }

        elif action == "set_mode":
            nest_mode: str = str(params.get("mode", "HEAT")).upper()
            valid_modes: set[str] = {"HEAT", "COOL", "HEATCOOL", "OFF"}
            if nest_mode not in valid_modes:
                return DeviceControlResult(
                    success=False, entity_id=entity_id, action=action,
                    error=f"Invalid mode: {nest_mode}. Valid: {', '.join(sorted(valid_modes))}",
                )
            command = "sdm.devices.commands.ThermostatMode.SetMode"
            command_params = {"mode": nest_mode}

        elif action == "turn_on":
            command = "sdm.devices.commands.ThermostatMode.SetMode"
            command_params = {"mode": "HEAT"}

        elif action == "turn_off":
            command = "sdm.devices.commands.ThermostatMode.SetMode"
            command_params = {"mode": "OFF"}

        elif action == "get_stream":
            command = "sdm.devices.commands.CameraLiveStream.GenerateRtspStream"
            command_params = {}

        else:
            return DeviceControlResult(success=False, entity_id=entity_id, action=action, error=f"Unsupported action: {action}")

        payload: dict[str, Any] = {
            "command": command,
            "params": command_params,
        }

        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.post(
                    f"{SDM_API_BASE}/{cloud_id}:executeCommand",
                    headers=headers,
                    json=payload,
                )
                if resp.status_code == 401:
                    return DeviceControlResult(
                        success=False, entity_id=entity_id, action=action, error="Nest access token expired — re-authenticate"
                    )
                if resp.status_code == 200:
                    result_data: dict[str, Any] = resp.json()

                    if action == "get_stream":
                        results: dict[str, Any] = result_data.get("results", {})
                        stream_url: str = results.get("streamUrls", {}).get("rtspUrl", "")
                        return DeviceControlResult(
                            success=True, entity_id=entity_id, action=action,
                        )

                    return DeviceControlResult(success=True, entity_id=entity_id, action=action)
                else:
                    return DeviceControlResult(
                        success=False, entity_id=entity_id, action=action,
                        error=f"Nest API returned {resp.status_code}: {resp.text}",
                    )
        except Exception as e:
            return DeviceControlResult(success=False, entity_id=entity_id, action=action, error=f"Control failed: {e}")

    async def get_state(self, device: DiscoveredDevice | str = "", **kwargs: Any) -> dict[str, Any] | None:
        if isinstance(device, DiscoveredDevice):
            cloud_id: str = device.cloud_id or ""
        else:
            cloud_id: str = kwargs.get("cloud_id", "")
        access_token: str | None = self._get_access_token()
        if not access_token:
            return {"error": "NEST_ACCESS_TOKEN not configured"}

        try:
            import httpx
        except ImportError:
            return {"error": "httpx is not installed"}
        if not cloud_id:
            return {"error": "No cloud device ID available"}

        headers: dict[str, str] = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        }

        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.get(
                    f"{SDM_API_BASE}/{cloud_id}",
                    headers=headers,
                )
                if resp.status_code == 401:
                    return {"error": "Nest access token expired — re-authenticate"}
                if resp.status_code != 200:
                    return {"error": f"Nest API returned {resp.status_code}"}

                data: dict[str, Any] = resp.json()
                traits: dict[str, Any] = data.get("traits", {})
                device_type: str = data.get("type", "")
                state: dict[str, Any] = {}
                temp_unit: str = self._get_temp_unit()

                # Thermostat traits
                mode_trait: dict[str, Any] = traits.get(
                    "sdm.devices.traits.ThermostatMode", {}
                )
                if mode_trait:
                    current_mode: str = mode_trait.get("mode", "OFF")
                    state["state"] = "off" if current_mode == "OFF" else "on"
                    state["mode"] = current_mode
                    available_modes: list[str] = mode_trait.get("availableModes", [])
                    state["available_modes"] = available_modes

                temp_trait: dict[str, Any] = traits.get(
                    "sdm.devices.traits.Temperature", {}
                )
                if temp_trait:
                    ambient_c: float = temp_trait.get("ambientTemperatureCelsius", 0)
                    if temp_unit == "F":
                        state["temperature"] = round(_c_to_f(ambient_c), 1)
                        state["temperature_unit"] = "F"
                    else:
                        state["temperature"] = round(ambient_c, 1)
                        state["temperature_unit"] = "C"

                setpoint_trait: dict[str, Any] = traits.get(
                    "sdm.devices.traits.ThermostatTemperatureSetpoint", {}
                )
                if setpoint_trait:
                    if "heatCelsius" in setpoint_trait:
                        heat_c: float = setpoint_trait["heatCelsius"]
                        if temp_unit == "F":
                            state["heat_setpoint"] = round(_c_to_f(heat_c), 1)
                        else:
                            state["heat_setpoint"] = round(heat_c, 1)
                    if "coolCelsius" in setpoint_trait:
                        cool_c: float = setpoint_trait["coolCelsius"]
                        if temp_unit == "F":
                            state["cool_setpoint"] = round(_c_to_f(cool_c), 1)
                        else:
                            state["cool_setpoint"] = round(cool_c, 1)

                humidity_trait: dict[str, Any] = traits.get(
                    "sdm.devices.traits.Humidity", {}
                )
                if humidity_trait:
                    state["humidity"] = humidity_trait.get("ambientHumidityPercent")

                hvac_trait: dict[str, Any] = traits.get(
                    "sdm.devices.traits.ThermostatHvac", {}
                )
                if hvac_trait:
                    state["hvac_status"] = hvac_trait.get("status", "OFF")

                # Camera traits
                connectivity_trait: dict[str, Any] = traits.get(
                    "sdm.devices.traits.CameraLiveStream", {}
                )
                if connectivity_trait:
                    state["has_stream"] = True

                cam_connectivity: dict[str, Any] = traits.get(
                    "sdm.devices.traits.Connectivity", {}
                )
                if cam_connectivity:
                    status_val: str = cam_connectivity.get("status", "OFFLINE")
                    state["state"] = "on" if status_val == "ONLINE" else "off"
                    state["connectivity"] = status_val

                return state

        except Exception as e:
            return {"error": f"Failed to get state: {e}"}
