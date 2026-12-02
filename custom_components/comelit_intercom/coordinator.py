"""DataUpdateCoordinator for Comelit.

Owns the SINGLE shared, persistent, authenticated ICONA Bridge connection that
is the one owner of the ViP CTPP registration. Both the doorbell event listener
and the live-video session ATTACH to / REUSE this one connection's CTPP channel
— never a second one. Two CTPP registrations on one ViP identity make the
device drop video after ~3s, so this shared-connection design is load-bearing.

Config, door and actuator operations still use short-lived connections via the
legacy ``comelit_client`` (they don't hold CTPP, so they don't contend).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import time
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .comelit_client import IconaBridgeClient
from .const import (
    CONF_AUTO_ANSWER,
    CONF_FACE_RECOGNITION,
    CONF_HOST,
    CONF_PORT,
    CONF_TOKEN,
    DEFAULT_PORT,
    DOMAIN,
    EVENT_FACE,
    UPDATE_INTERVAL,
)
from .events import address_matches
from .fcm_push import signal_snapshot
from .icona.channels import Channel, ChannelType
from .icona.client import IconaBridgeClient as SharedIconaClient
from .icona.ctpp import _VIP_ACK_TS_INCR, ctpp_init_sequence
from .icona.exceptions import ComelitError
from .icona.protocol import decode_json_body, is_json_body
from .video_stream import ComelitStreamManager

_LOGGER = logging.getLogger(__name__)

# Face-recognition channel (FRCG). The official app opens it on every session
# (after CTPP/CSPB); the monitor then pushes rcg-* JSON notifications on it when
# a face is detected/recognised at a call. Wire type 7, like UAUT.
_FRCG_CHANNEL = "FRCG"
# server-info capability that advertises the channel (e.g. 6741W "MSVF").
_FRCG_CAPABILITY = "face-recognition-channel"
# How often the FRCG reader wakes up to notice a dead/replaced connection.
_FRCG_POLL = 60.0
# Max wait for the FRCG channel open (held under the CTPP lock) and for the
# rcg-get-params reply.
_FRCG_OPEN_TIMEOUT = 5.0
_FRCG_REPLY_TIMEOUT = 5.0
# Retries of the FRCG open on one connection when it fails: after 60 s, then
# doubling (60, 120, 240, 480, 960 s, about 31 min in all), then once an hour.
# Spaced out because a reply that arrives after the timeout still goes to
# whatever open is pending then (the client matches open replies to the first
# pending one). The next connection starts again at once: a reply to the old
# socket can't reach it.
_FRCG_RETRY_START = 60.0
_FRCG_RETRIES = 5
_FRCG_RETRY_SLOW = 3600.0

# CTPP re-registration cadence. The panel silently expires our ring
# registration if we don't periodically re-assert it — after which the socket
# stays up but no rings arrive. Re-registering on this cadence keeps it fresh
# and, because it exchanges packets, doubles as the socket keepalive (well under
# the client's 300s idle timeout, aligned with the panel's ~120s renewal cycle).
_KEEPALIVE_INTERVAL = 120
# Reconnect backoff bounds — the panel can be unreachable/degraded for a while
# (network blip, reboot); we keep retrying (5s → … → 60s cap) until it's back.
_RECONNECT_BACKOFF_START = 5
_RECONNECT_BACKOFF_MAX = 60


def _frcg_retry_pause(tries: int) -> float:
    """Pause before the next FRCG open after *tries* failed ones (>= 1)."""
    if tries <= _FRCG_RETRIES:
        return _FRCG_RETRY_START * 2 ** (tries - 1)
    return _FRCG_RETRY_SLOW


def _as_float(value: Any) -> float | None:
    """FRCG numbers arrive as strings ("3.079382"): finite float, or None."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _as_bool(value: Any) -> bool:
    """FRCG flags: JSON booleans, tolerating "true"/"false"/"1"/"0" strings."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1")
    if isinstance(value, int | float):
        return value == 1
    return False


def _as_dict(value: Any) -> dict[str, Any]:
    """FRCG sub-objects: a dict, a JSON-encoded dict, or nothing."""
    if isinstance(value, str):
        with contextlib.suppress(ValueError):
            value = json.loads(value)
    return value if isinstance(value, dict) else {}


class ComelitDataUpdateCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Class to manage fetching Comelit data."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize."""
        self.entry = entry
        self.host = entry.data[CONF_HOST]
        self.port = entry.data.get(CONF_PORT, DEFAULT_PORT)
        self.token = entry.data[CONF_TOKEN]
        self.client = IconaBridgeClient(self.host, self.port)
        self.vip_config: dict[str, Any] = {}
        self.server_info: dict[str, Any] = {}
        # Set by __init__.py when doorbell events are enabled.
        self.events_manager = None

        # --- shared persistent ICONA connection (single CTPP owner) ---------
        self._shared_client: SharedIconaClient | None = None
        # Serialises CTPP negotiation: only one of {open, video-start} at a time.
        self._ctpp_lock = asyncio.Lock()
        # init_ts used in the last CTPP init on the shared connection — the VIP
        # listener derives its outgoing ACK timestamps from this.
        self._ctpp_init_ts: int = 0
        self._reconnecting = False
        # Proactive keepalive: the panel silently expires our CTPP ring
        # registration if we don't periodically re-assert it. Before, the
        # registration only got refreshed as a side effect of a full reconnect
        # (the receive-loop's 300s idle timeout churned one every ~5 min). A
        # benign server-info keepalive stopped that churn but ALSO stopped the
        # implicit re-registration — the socket stayed up while rings silently
        # stopped arriving. So the keepalive now re-runs the CTPP init handshake
        # in place (no TCP churn), which both re-registers and keeps the socket
        # from going idle-dead.
        self._keepalive_task: asyncio.Task[None] | None = None
        # Set on entry unload so the (now indefinite) reconnect loop stops.
        self._shutdown = False
        # Face recognition (FRCG, opt-in): reader task on the shared connection,
        # the last parameters reported by the monitor (enable, threshold) and
        # how many channel opens failed since the last success (for the log,
        # see _frcg_open).
        self._frcg_task: asyncio.Task[None] | None = None
        self._frcg_open_failures = 0
        self.face_params: dict[str, Any] = {}

        # Live-video/snapshot manager reuses the shared connection's CTPP.
        self.stream = ComelitStreamManager(
            hass,
            self.host,
            self.port,
            self.token,
            lambda: self.vip_config,
            get_shared_client=lambda: self._shared_client,
            coordinator=self,
        )

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=UPDATE_INTERVAL),
        )

    @property
    def device_info(self) -> DeviceInfo:
        """Shared device info, enriched with server-info when available."""
        model_code = self.server_info.get("model")
        # Map known internal server-info model codes to friendlier product names.
        model = {
            "MnWi": "6742W Mini ViP",
            "MSVF": "6741W Mini ViP",
        }.get(model_code, model_code or "ICONA Bridge")
        name = f"Comelit {model}" if model_code else "Comelit Intercom"
        return DeviceInfo(
            identifiers={(DOMAIN, self.entry.unique_id)},
            name=name,
            manufacturer="Comelit",
            model=model,
            sw_version=self.server_info.get("version"),
            serial_number=self.server_info.get("serial-code"),
        )

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data from Comelit."""
        try:
            # Bound the read: a stale channel after a reset used to block it forever
            async with asyncio.timeout(30):
                await self.client.connect()

                # Authenticate
                auth_code = await self.client.authenticate(self.token)
                if auth_code != 200:
                    raise ConfigEntryAuthFailed(
                        f"Authentication failed with code {auth_code}"
                    )

                # Fetch device info once (model / firmware / serial).
                if not self.server_info:
                    try:
                        info = await self.client.get_server_info()
                        if info:
                            self.server_info = info
                    except Exception as err:  # noqa: BLE001
                        _LOGGER.debug("server-info fetch failed: %s", err)

                # Get configuration
                config = await self.client.get_config("all")
                if not config or "vip" not in config:
                    raise UpdateFailed("Failed to get configuration from device")

                self.vip_config = config["vip"]
                user_params = self.vip_config.get("user-parameters", {})
                doors = user_params.get("opendoor-address-book", [])
                actuators = user_params.get("actuator-address-book", [])

                return {
                    "doors": doors,
                    "actuators": actuators,
                    "vip": self.vip_config,
                }

        except ConfigEntryAuthFailed:
            # Re-raise auth errors
            raise
        except Exception as err:
            _LOGGER.error("Error communicating with Comelit device: %r", err)
            raise UpdateFailed(f"Error communicating with device: {err!r}") from err
        finally:
            # Always close the (config-only) connection after update
            with contextlib.suppress(Exception):
                async with asyncio.timeout(5):
                    await self.client.shutdown()

    # --- shared connection lifecycle ----------------------------------------

    @property
    def shared_client(self) -> SharedIconaClient | None:
        """The single persistent authenticated ICONA client (CTPP owner)."""
        return self._shared_client

    @property
    def ctpp_lock(self) -> asyncio.Lock:
        """Serialises CTPP negotiation (open vs. video start)."""
        return self._ctpp_lock

    @property
    def ctpp_init_ts(self) -> int:
        """init_ts of the last CTPP init on the shared connection."""
        return self._ctpp_init_ts

    # --- inbound call answer (device-initiated ring) --------------------

    def _has_entrance_camera(self, addr: str) -> bool:
        """True if *addr* is an entrance panel with a camera (in the address book).

        Floor/Etagen calls come from the apartment's own address, which has no
        camera — answering them for a snapshot just runs a doomed video
        handshake (device never opens RTPC) and pauses the doorbell listener for
        the whole timeout. Skip those.
        """
        books = (self.vip_config or {}).get("user-parameters", {})
        return any(
            (ent.get("apt-address") and address_matches(addr, ent["apt-address"]))
            for ent in books.get("entrance-address-book", [])
        )

    def _on_inbound_ring(self, entrance_addr: str, ring_ts: int) -> bool:
        """Called by the VIP listener on a 0x18C0 call-init (doorbell ring).

        Returns True if we will run the inbound answer sequence (and therefore
        own the ring ACK); False if the listener should ACK the ring itself.

        Schedules the full 20-step inbound answer sequence as a background task
        so it never blocks the VIP listener read loop. The ring's LE32 timestamp
        (ring_ts) is required — the answer sequence derives fresh_ts from it via
        the device's proprietary transform.

        Skipped (returns False) for callers without a camera (floor/Etagen
        calls): there is no video to snapshot, so the sequence would only waste
        time and hold the listener. The normal doorbell event still fires.
        """
        if not self._has_entrance_camera(entrance_addr):
            _LOGGER.debug(
                "Inbound ring from %s has no camera (floor call) — skipping snapshot",
                entrance_addr,
            )
            return False
        _LOGGER.debug(
            "Inbound ring: entrance=%s ring_ts=0x%08X", entrance_addr, ring_ts
        )
        self.entry.async_create_background_task(
            self.hass,
            self.async_start_inbound_video(entrance_addr, ring_ts),
            "comelit-inbound-video",
        )
        return True

    async def async_start_inbound_video(
        self, entrance_addr: str, ring_ts: int
    ) -> None:
        """Answer a device-initiated ring: run inbound signaling and start media.

        Delegates to the stream manager, which reuses the shared client + held
        CTPP and pauses the doorbell listener for the duration (same model as
        the outbound video path). The normal ring event is fired separately by
        the VIP listener, so we do not re-fire it here.
        """
        # Renewal ACK ts the device expects during the call — same increment the
        # VIP listener uses for its keepalive ACKs (init_ts + 0x01010000).
        renewal_ack_ts = (self._ctpp_init_ts + _VIP_ACK_TS_INCR) & 0xFFFFFFFF
        auto_answer = self.entry.options.get(CONF_AUTO_ANSWER, False)
        # Without auto-answer we only want a snapshot, so use preview mode: grab
        # the frame WITHOUT sending call_accepted, so the entrance never shows
        # the ring as answered. With auto-answer we run the full accept (needed
        # for two-way audio), which does show as answered.
        preview_only = not auto_answer
        ring_at = self.hass.loop.time()
        try:
            ok = await self.stream.async_start_inbound(
                entrance_addr, ring_ts, renewal_ack_ts=renewal_ack_ts,
                preview_only=preview_only,
            )
            if not ok:
                return
            # Grab a fresh still from the preview and hand it to the camera so
            # a ring notification can attach a current image (the outbound
            # snapshot path conflicts with the busy, ringing panel).
            jpeg = await self.stream.async_grab_snapshot()
            if jpeg:
                async_dispatcher_send(
                    self.hass, signal_snapshot(self.entry.entry_id), entrance_addr, jpeg
                )
            # Snapshot-only preview: unless the user opted into auto-answer
            # (staying connected for two-way audio), release the call — but not
            # if someone opened a live view in the meantime (shared session).
            if not auto_answer:
                await self.stream.async_release_after_snapshot(ring_at)
        except Exception:  # noqa: BLE001
            _LOGGER.warning("Inbound video answer failed", exc_info=True)

    async def async_answer_inbound(self) -> None:
        """Start two-way audio for the active inbound call (answer button)."""
        await self.stream.async_answer_inbound()

    async def async_start_shared(self) -> None:
        """Connect + authenticate the shared client and open/init CTPP once.

        Idempotent-ish: safe to call at setup. Also (re)starts the doorbell
        VIP listener via the events manager once CTPP is up.

        If the very first connect fails (e.g. the panel is still degraded when
        HA restarts to recover), fall into the indefinite reconnect loop rather
        than giving up — otherwise the connection stays dead until the next
        restart.
        """
        try:
            await self._connect_shared()
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "Initial shared connect failed (%s) — entering reconnect loop", err
            )
            self.hass.async_create_task(self._reconnect_shared())

    async def _connect_shared(self) -> None:
        """(Re)establish the shared client, open CTPP+CSPB, run init."""
        client = SharedIconaClient(self.host, self.port)
        await client.connect()
        try:
            await self._authenticate(client)
        except Exception:
            with contextlib.suppress(Exception):
                await client.disconnect()
            raise

        self._shared_client = client
        client.set_disconnect_callback(self._on_shared_disconnect)

        # Open + initialise the single CTPP registration. Guarded by the CTPP
        # lock so it can't race a video start.
        async with self._ctpp_lock:
            await self._open_ctpp_channels(client)

        # Bring the doorbell listener up on the freshly opened CTPP.
        if self.events_manager is not None:
            with contextlib.suppress(Exception):
                await self.events_manager.async_attach_local()

        # Keep the connection alive so it doesn't churn every idle cycle.
        self._start_keepalive()

        # Face-recognition notifications (optional, never fatal): its own
        # background task, so a monitor without FRCG can't delay or break rings.
        self._start_frcg(client)

    async def _authenticate(self, client: SharedIconaClient) -> None:
        """Authenticate the shared client via an inline UAUT access request."""
        ua = await client.open_channel("UAUT", ChannelType.UAUT)
        resp = await client.send_json(
            ua,
            {
                "message": "access",
                "user-token": self.token,
                "message-type": "request",
                "message-id": 2,
            },
        )
        if resp.get("response-code") != 200:
            raise ConfigEntryAuthFailed(
                f"Shared client auth failed (code {resp.get('response-code')})"
            )

    async def _open_ctpp_channels(self, client: SharedIconaClient) -> int:
        """Open CTPP + CSPB and run the full CTPP init handshake.

        Stores the init_ts so the VIP listener derives matching ACK timestamps.
        Returns the init_ts used.
        """
        vip = self.vip_config or {}
        apt = vip.get("apt-address", "")
        sub = vip.get("apt-subaddress", 0)
        our_addr = f"{apt}{sub}"
        ctpp = await client.open_channel("CTPP", ChannelType.CTPP, extra_data=our_addr)
        await client.open_channel("CSPB", ChannelType.CSPB)
        ts = int(time.time()) & 0xFFFFFFFF
        await ctpp_init_sequence(client, ctpp, apt, sub, our_addr, ts)
        self._ctpp_init_ts = ts
        _LOGGER.info("Shared CTPP opened for VIP events (%s, ts=0x%08X)", our_addr, ts)
        return ts

    def _start_keepalive(self) -> None:
        """(Re)start the periodic keepalive loop.

        A *background* task so HA's startup bootstrap doesn't wait on this
        never-ending loop (a tracked task makes bootstrap time out with a
        "blocking startup" warning before moving on).
        """
        self._cancel_keepalive()
        self._keepalive_task = self.entry.async_create_background_task(
            self.hass, self._keepalive_loop(), "comelit-keepalive"
        )

    def _cancel_keepalive(self) -> None:
        if self._keepalive_task is not None and not self._keepalive_task.done():
            self._keepalive_task.cancel()
        self._keepalive_task = None

    # --- face recognition (FRCG) ------------------------------------------

    def _start_frcg(self, client: SharedIconaClient) -> None:
        """(Re)start the face-recognition reader on the shared connection.

        Opt-in, and skipped when server-info is known and does not advertise
        the channel. Must never raise: it runs at the end of _connect_shared.
        """
        self._cancel_frcg()
        if not self.entry.options.get(CONF_FACE_RECOGNITION, False):
            return
        caps = self.server_info.get("capabilities")
        if isinstance(caps, list) and _FRCG_CAPABILITY not in caps:
            _LOGGER.debug("No %s in server-info: FRCG not opened", _FRCG_CAPABILITY)
            return
        self._frcg_task = self.entry.async_create_background_task(
            self.hass, self._frcg_run(client), "comelit-frcg"
        )

    def _cancel_frcg(self) -> None:
        if self._frcg_task is not None and not self._frcg_task.done():
            self._frcg_task.cancel()
        self._frcg_task = None

    async def _frcg_run(self, client: SharedIconaClient) -> None:
        """Open FRCG, ask the monitor's parameters, then relay its notifications.

        The channel lives on the shared connection (no second ICONA session and
        no CTPP involvement): the client's receive loop already queues JSON for
        an open channel, so this task only drains that queue.
        """
        channel = await self._frcg_open(client)
        if channel is None:
            return
        if channel.server_channel_id == 0:
            _LOGGER.debug("FRCG opened without a channel id: not listening")
            return
        try:
            resp = await asyncio.wait_for(
                client.send_json(
                    channel,
                    {
                        "message": "rcg-get-params",
                        "message-type": "request",
                        "message-id": 121,
                    },
                ),
                timeout=_FRCG_REPLY_TIMEOUT,
            )
            self._on_frcg_message(resp)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(
                "FRCG: no usable reply to rcg-get-params: %s",
                str(err) or type(err).__name__,
            )
        await self._frcg_read_loop(client, channel)

    async def _frcg_open(self, client: SharedIconaClient) -> Channel | None:
        """Open the FRCG channel, retrying on this connection while it lasts.

        The client matches an open reply to the first pending open, so this one
        must not overlap a video start's opens: take the CTPP lock, briefly. On
        failure drop the half-open entry so it can't capture a later open's
        reply. The monitor does not always answer (seen on a 6741W during
        network blips, e.g. right after a reconnect): rather than leave face
        events off until a reload, retry with spaced pauses (_frcg_retry_pause).
        Returns None when the connection is gone or replaced (the next one
        starts again at once) or on shutdown.
        """
        tries = 0
        while True:
            if tries:
                await asyncio.sleep(_frcg_retry_pause(tries))
            if (
                self._shutdown
                or not client.connected
                or client is not self._shared_client
            ):
                return None
            error: Exception | None = None
            try:
                async with self._ctpp_lock:
                    channel = await asyncio.wait_for(
                        client.open_channel(
                            _FRCG_CHANNEL, ChannelType.UAUT, wire_name=_FRCG_CHANNEL
                        ),
                        timeout=_FRCG_OPEN_TIMEOUT,
                    )
            except asyncio.CancelledError:
                client.remove_channel(_FRCG_CHANNEL)
                raise
            except Exception as err:  # noqa: BLE001
                # The reply may have landed just as the wait ran out: keep it.
                channel = client.get_channel(_FRCG_CHANNEL)
                if channel is None:
                    client.remove_channel(_FRCG_CHANNEL)
                    error = err
            if channel is not None:
                if self._frcg_open_failures:
                    _LOGGER.info(
                        "Face recognition channel (FRCG) open after %d failed "
                        "attempt(s)",
                        self._frcg_open_failures,
                    )
                    self._frcg_open_failures = 0
                return channel
            if not client.connected or client is not self._shared_client:
                # Lost with the connection: the next one opens it again.
                return None
            self._frcg_open_failures += 1
            tries += 1
            reason = (
                f"no answer within {_FRCG_OPEN_TIMEOUT:.0f}s"
                if isinstance(error, TimeoutError)
                else str(error) or type(error).__name__
            )
            expected = isinstance(error, TimeoutError | ComelitError | OSError)
            # Warn at the first failure of a run, when the retries slow down to
            # hourly, and for any unexpected error; the rest at debug.
            loud = (
                self._frcg_open_failures == 1
                or tries == _FRCG_RETRIES + 1
                or not expected
            )
            (_LOGGER.warning if loud else _LOGGER.debug)(
                "Face recognition channel (FRCG) did not open (%s); retrying in %.0fs",
                reason,
                _frcg_retry_pause(tries),
                exc_info=error if not expected else None,
            )

    async def _frcg_read_loop(
        self, client: SharedIconaClient, channel: Channel
    ) -> None:
        """Relay FRCG notifications until the connection drops or is replaced."""
        while (
            not self._shutdown
            and client.connected
            and client is self._shared_client
        ):
            body = await client.read_response(channel, timeout=_FRCG_POLL)
            if not body:
                continue
            if not is_json_body(body):
                _LOGGER.debug("FRCG: binary message ignored (%d bytes)", len(body))
                continue
            try:
                self._on_frcg_message(decode_json_body(body))
            except Exception:  # noqa: BLE001
                # Never let one odd message stop the reader.
                _LOGGER.debug("FRCG: message ignored", exc_info=True)

    def _on_frcg_message(self, msg: Any) -> None:
        """Handle one FRCG message: parameters, recognition, detected image."""
        if not isinstance(msg, dict):
            _LOGGER.debug("FRCG: non-object message ignored")
            return
        kind = msg.get("message")
        if kind in ("rcg-params-result", "rcg-get-params"):
            params = msg.get("parameters")
            if isinstance(params, dict):
                self.face_params = params
                _LOGGER.info("Face recognition parameters: %s", params)
            else:
                _LOGGER.debug("FRCG %s: %s", kind, msg)
            return
        if kind == "rcg-detected-recognition":
            data = _as_dict(msg.get("data"))
            event = {
                "type": "recognition",
                "external_id": data.get("external-id"),
                "recognized": _as_bool(data.get("recognized")),
                "activated": _as_bool(data.get("activated")),
                "similarity": _as_float(data.get("similarity")),
                "confidence": _as_float(data.get("confidence")),
                "session_id": data.get("session-id"),
                # The image URL (a link to the face crop on Comelit's cloud) is
                # deliberately not forwarded: events are stored by the recorder.
                "has_image": bool(data.get("image-url")),
            }
            _LOGGER.debug("Face recognition: %s", event)
            self.hass.bus.async_fire(EVENT_FACE, event)
            return
        if kind == "rcg-detected-image":
            image = _as_dict(msg.get("image"))
            event = {
                "type": "image",
                "external_id": image.get("external-id"),
                "path": image.get("path"),
                "changed": _as_bool(image.get("changed")),
            }
            _LOGGER.debug("Face detected: %s", event)
            self.hass.bus.async_fire(EVENT_FACE, event)
            return
        # Unknown FRCG traffic: log it so the protocol can be documented.
        _LOGGER.debug("FRCG message %s: %s", kind, msg)

    async def _keepalive_loop(self) -> None:
        """Re-assert the CTPP ring registration every _KEEPALIVE_INTERVAL.

        The panel expires our registration if we don't periodically re-assert
        it; once expired the socket stays up but no rings are delivered. So this
        re-runs the CTPP init handshake in place (see _reregister_ctpp), which
        re-registers AND — because it exchanges packets with the panel — resets
        the receive-loop idle timer, so the connection never goes idle-dead.
        Skipped while a video/inbound session is active (it has borrowed the
        CTPP channel). On failure it forces a full reconnect rather than assuming
        the receive loop will — a half-open socket can leave the receive loop
        blocked while the panel silently stopped delivering rings, so this is the
        health check that recovers it.
        """
        while True:
            await asyncio.sleep(_KEEPALIVE_INTERVAL)
            client = self._shared_client
            if client is None or not client.connected:
                return
            if self.stream.session_active:
                continue
            try:
                async with self._ctpp_lock:
                    await asyncio.wait_for(self._reregister_ctpp(client), timeout=20.0)
                _LOGGER.debug("Keepalive OK (CTPP re-registered)")
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                _LOGGER.warning("Keepalive failed — forcing reconnect", exc_info=True)
                self._on_shared_disconnect()
                return

    async def _reregister_ctpp(self, client: SharedIconaClient) -> None:
        """Re-assert the CTPP ring registration in place (no TCP churn).

        Runs the same CTPP init handshake a fresh reconnect does — the only
        thing empirically observed to refresh the panel's ring registration —
        but on the existing authenticated connection and channel. To avoid the
        VIP listener's read loop stealing the init responses off the shared CTPP
        response queue, the listener is briefly detached for the handshake and
        re-attached on the freshly re-registered channel (with the new init_ts,
        from which it derives its renewal-ACK timestamps).

        Must be called holding ``_ctpp_lock`` so it can't race a video start.
        """
        ctpp = client.get_channel("CTPP")
        if ctpp is None:
            raise RuntimeError("CTPP channel gone — cannot re-register")
        vip = self.vip_config or {}
        apt = vip.get("apt-address", "")
        sub = vip.get("apt-subaddress", 0)
        our_addr = f"{apt}{sub}"

        # Detach the listener so ctpp_init_sequence owns the CTPP response queue
        # for the handshake (the init responses must not be processed as events).
        if self.events_manager is not None:
            with contextlib.suppress(Exception):
                await self.events_manager.async_detach_local()

        ts = int(time.time()) & 0xFFFFFFFF
        await ctpp_init_sequence(client, ctpp, apt, sub, our_addr, ts)
        self._ctpp_init_ts = ts

        # Re-attach on the freshly re-registered CTPP (uses the new init_ts).
        if self.events_manager is not None:
            await self.events_manager.async_attach_local()

    def _on_shared_disconnect(self) -> None:
        """Called by the shared client when its TCP connection drops.

        Schedules a reconnect: re-auth → re-open CTPP → restart listener.
        """
        if self._shared_client is None:
            return
        _LOGGER.debug("Shared connection lost — scheduling reconnect")
        self.hass.async_create_task(self._reconnect_shared())

    async def _reconnect_shared(self) -> None:
        """Tear down and re-establish the shared connection + CTPP + listener."""
        if self._reconnecting:
            return
        self._reconnecting = True
        self._cancel_keepalive()
        self._cancel_frcg()
        try:
            # Stop the video session first — it holds a reference to the dead
            # client and would otherwise hang waiting on the dead socket.
            with contextlib.suppress(Exception):
                await self.stream.async_stop_for_reconnect()
            # Detach the listener (leaves nothing on the dead client).
            if self.events_manager is not None:
                with contextlib.suppress(Exception):
                    await self.events_manager.async_detach_local()

            old = self._shared_client
            self._shared_client = None
            if old is not None:
                with contextlib.suppress(Exception):
                    await old.disconnect()

            # Retry indefinitely with backoff. The panel can be unreachable or
            # degraded (dropping connections) for a while — e.g. after a network
            # blip or a reboot — and we must keep trying until it comes back
            # instead of giving up and leaving a permanently dead connection
            # (which silently loses rings until HA restarts). Stops only on
            # entry unload (_shutdown).
            backoff = _RECONNECT_BACKOFF_START
            attempt = 0
            while not self._shutdown:
                attempt += 1
                try:
                    await self._connect_shared()
                    _LOGGER.info("Shared connection re-established (after %d attempt(s))", attempt)
                    return
                except Exception as err:  # noqa: BLE001
                    # Drop any half-open client from the failed attempt.
                    partial = self._shared_client
                    self._shared_client = None
                    if partial is not None:
                        with contextlib.suppress(Exception):
                            await partial.disconnect()
                    _LOGGER.warning(
                        "Shared reconnect attempt %d failed (retry in %ds): %s",
                        attempt,
                        backoff,
                        err,
                    )
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, _RECONNECT_BACKOFF_MAX)
        finally:
            self._reconnecting = False

    async def async_stop_shared(self) -> None:
        """Disconnect the shared client (on unload)."""
        self._shutdown = True
        self._cancel_keepalive()
        self._cancel_frcg()
        if self.events_manager is not None:
            with contextlib.suppress(Exception):
                await self.events_manager.async_detach_local()
        client = self._shared_client
        self._shared_client = None
        if client is not None:
            with contextlib.suppress(Exception):
                await client.disconnect()

    def _is_peer_door(self, door: dict) -> bool:
        """True if *door* uses the ``opendoor-action: peer`` (1456S/6741W TAP) path."""
        up = (self.vip_config or {}).get("user-parameters", {})
        oi = door.get("output-index")
        return any(
            isinstance(a, dict)
            and a.get("action") == "peer"
            and a.get("output-index") == oi
            for a in up.get("opendoor-actions", [])
        )

    async def _open_peer_door_on_shared(self, door: dict) -> None:
        """Run the peer/TAP door-open over the SHARED held CTPP (issue #64).

        The legacy peer/TAP path opens a second, short-lived CTPP registration.
        On the 6741W that ephemeral peer registration leaves stale device state
        so only the first open works and the next is reset ([Errno 32] Broken
        pipe) until a reload. Sending the identical TAP frames on the one
        persistent CTPP the coordinator already holds avoids creating that
        transient registration at all. The doorbell listener is paused for the
        few frames (same as a video call borrowing CTPP) and resumed after.
        """
        from .icona.tap_door import build_peer_open_frames

        client = self._shared_client
        if client is None or not client.connected:
            raise RuntimeError("shared connection not available")
        ctpp = client.get_channel("CTPP")
        if ctpp is None:
            raise RuntimeError("shared CTPP channel not open")

        seed = int(time.time()) & 0xFFFFFFFF
        reg_frame, door_frames = build_peer_open_frames(
            self.vip_config, door, start_token=seed, reg_cid=seed & 0xFFFF
        )

        async with self._ctpp_lock:
            events = self.events_manager
            if events is not None:
                with contextlib.suppress(Exception):
                    await events.async_pause_local()
            try:
                await client.send_binary(ctpp, reg_frame)
                await asyncio.sleep(0.20)
                for frame in door_frames:
                    await client.send_binary(ctpp, frame)
                await asyncio.sleep(1.0)
                _LOGGER.info(
                    "Peer/TAP door '%s' opened via shared CTPP", door.get("name")
                )
            finally:
                if events is not None:
                    with contextlib.suppress(Exception):
                        await events.async_resume_local()

    async def async_open_door(self, door_name: str) -> None:
        """Open a specific door."""
        # Find the door
        doors = self.data.get("doors", [])
        door = next((d for d in doors if d.get("name") == door_name), None)
        if not door:
            raise Exception(f"Door '{door_name}' not found")

        # Peer/TAP doors (1456S/6741W): prefer the shared held CTPP so we don't
        # open a second, short-lived CTPP registration (issue #64). Fall back to
        # the legacy short-lived client if the shared connection isn't up or the
        # shared attempt fails, so no device regresses.
        if self._is_peer_door(door) and self._shared_client and self._shared_client.connected:
            try:
                await self._open_peer_door_on_shared(door)
                return
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning(
                    "Peer door '%s' via shared CTPP failed (%s) — falling back to "
                    "short-lived client",
                    door_name,
                    err,
                )

        # Create a separate client instance for door operations
        # to avoid interfering with the coordinator's update cycle
        door_client = IconaBridgeClient(self.host, self.port)
        try:
            await door_client.connect()

            # Authenticate
            auth_code = await door_client.authenticate(self.token)
            if auth_code != 200:
                raise Exception(f"Authentication failed with code {auth_code}")

            # Open the door
            await door_client.open_door(self.vip_config, door)

        except Exception as err:
            _LOGGER.error("Error opening door %s: %s", door_name, err)
            raise
        finally:
            # Always clean up the door client connection
            await door_client.shutdown()

    async def async_open_actuator(self, actuator_name: str) -> None:
        """Trigger a specific actuator (gate/barrier)."""
        # Separate client instance, like door operations
        actuator_client = IconaBridgeClient(self.host, self.port)
        try:
            await actuator_client.connect()

            auth_code = await actuator_client.authenticate(self.token)
            if auth_code != 200:
                raise Exception(f"Authentication failed with code {auth_code}")

            actuators = self.data.get("actuators", [])
            actuator = next(
                (a for a in actuators if a.get("name") == actuator_name), None
            )
            if not actuator:
                raise Exception(f"Actuator '{actuator_name}' not found")

            await actuator_client.open_actuator(self.vip_config, actuator)

        except Exception as err:
            _LOGGER.error("Error opening actuator %s: %s", actuator_name, err)
            raise
        finally:
            await actuator_client.shutdown()
