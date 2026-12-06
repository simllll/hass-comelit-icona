"""Live video streaming (and stills) for Comelit entrances.

Holds a SINGLE ViP video call to an entrance panel, feeding a local RTSP server
that Home Assistant's stream component (go2rtc) connects to. Both live view and
still images come from that one call — the intercom serves only one video call
at a time, so anything that opens a second, competing call causes the device to
drop the connection. Keeping a single shared call avoids that churn.

The video session REUSES the coordinator's single shared, authenticated ICONA
connection and its already-open CTPP registration (never a second CTPP — two
CTPP registrations on one ViP identity make the device drop video after ~3s).
Before starting a session the manager pauses the doorbell VIP listener (which
reads from the same CTPP channel), and resumes it once video stops/idles.

The call starts lazily on first use, is kept alive while anything is watching
(an RTSP client) or recently asked for a still, is recycled if its media stalls
(the device dropped it), and is stopped after a short idle period.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant

from .icona.client import IconaBridgeClient as SharedIconaClient
from .icona.models import DeviceConfig
from .icona.rtsp_server import LocalRtspServer
from .icona.video_call import VideoCallSession

if TYPE_CHECKING:
    from .coordinator import ComelitDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)

# Stop the call this long after the last viewer/still request.
_IDLE_TIMEOUT = 30.0
# Grace period after starting a call before health/idle checking (lets media ramp
# and HA/go2rtc connect).
_CONNECT_GRACE = 12.0
# Recycle the call if no new media packets arrive for this long (device dropped
# it — e.g. BrokenPipe — so the next request starts a clean one).
_STALL_TIMEOUT = 10.0
# How long to wait for a freshly-decoded frame for a still.
_SNAPSHOT_TIMEOUT = 8.0
# The on-ring preview's first decoded frame can be black while the panel
# camera settles (seen on a 6741W: 1.8 KB at 320x240, a real frame is 15-20 KB).
# A ring still smaller than this is replaced by a later frame...
_RING_SNAPSHOT_MIN_BYTES = 4000
# ...for at most this long after the first one; if none reaches the size, the
# largest frame seen is used.
_RING_SNAPSHOT_SETTLE = 2.0


class ComelitStreamManager:
    """Owns one persistent RTSP server and a single on-demand ViP video call."""

    def __init__(
        self,
        hass: HomeAssistant,
        host: str,
        port: int,
        token: str,
        vip_provider: Callable[[], dict],
        get_shared_client: Callable[[], SharedIconaClient | None],
        coordinator: ComelitDataUpdateCoordinator,
    ) -> None:
        """Initialize the manager (does not connect until first use)."""
        self.hass = hass
        self._host = host
        self._port = port
        self._token = token
        self._vip = vip_provider
        # Returns the coordinator's single shared authenticated ICONA client
        # (the CTPP owner) — video sessions reuse it and its CTPP channel.
        self._get_shared_client = get_shared_client
        self._coordinator = coordinator
        self._server: LocalRtspServer | None = None
        self._session: VideoCallSession | None = None
        self._entrance: str | None = None
        self._lock = asyncio.Lock()
        self._idle_task: asyncio.Task | None = None
        self._last_use = 0.0
        # Loop time of the last live-view (stream_source) request — distinct
        # from _last_use (which snapshots also bump). Used to avoid dropping a
        # snapshot-only preview call out from under a concurrent live viewer.
        self._last_stream_request = 0.0

    @property
    def session_active(self) -> bool:
        """True while a video/inbound session holds the shared connection."""
        return self._session is not None and self._session.active

    def _touch(self) -> None:
        self._last_use = self.hass.loop.time()

    async def async_stream_source(self, entrance: str) -> str | None:
        """Ensure the shared call is running and return the RTSP URL."""
        async with self._lock:
            try:
                await self._ensure(entrance)
            except Exception as err:  # noqa: BLE001
                _LOGGER.error("Failed to start live video call: %s", err)
                await self._stop_session("start failure")
                return None
            self._touch()
            self._last_stream_request = self.hass.loop.time()
            url = self._server.rtsp_url if self._server else None
            _LOGGER.debug("stream_source(%s) -> %s", entrance, url)
            return url

    async def async_get_image(
        self, entrance: str, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """Return a fresh JPEG still from the shared call."""
        async with self._lock:
            try:
                await self._ensure(entrance)
            except Exception as err:  # noqa: BLE001
                _LOGGER.error("Snapshot: failed to start video call: %s", err)
                await self._stop_session("snapshot start failure")
                return None
            self._touch()
            rx = self._session.rtp_receiver if self._session else None
            if rx is None:
                return None
            try:
                jpeg = await rx.get_jpeg_frame(timeout=_SNAPSHOT_TIMEOUT)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Snapshot decode failed: %s", err)
                jpeg = None
            if jpeg is None:
                # No fresh frame → the call likely died; drop it so the next
                # request starts a clean one instead of returning a frozen frame.
                _LOGGER.debug("Snapshot: no fresh frame, recycling call")
                await self._stop_session("no fresh frame")
            else:
                _LOGGER.debug("Snapshot: %d byte JPEG", len(jpeg))
            return jpeg

    # --- lifecycle -------------------------------------------------------

    async def _ensure(self, entrance: str) -> None:
        """Start the RTSP server + shared call to *entrance* if not already up."""
        if self._server is None:
            self._server = LocalRtspServer()
            await self._server.start()
            _LOGGER.debug("RTSP server started at %s", self._server.rtsp_url)

        if (
            self._session is None
            or not self._session.active
            or self._entrance != entrance
        ):
            if self._session is not None:
                _LOGGER.debug(
                    "Recreating call (active=%s, entrance %s->%s)",
                    self._session.active,
                    self._entrance,
                    entrance,
                )
            # Don't resume the listener between stop and immediate restart —
            # _start_session pauses it again right away.
            await self._stop_session("restart", resume_listener=False)
            await self._start_session(entrance)
            self._arm_idle_monitor()
        else:
            _LOGGER.debug("Reusing existing call to %s", entrance)

    async def _start_session(self, entrance: str) -> None:
        # Reuse the coordinator's single shared, authenticated ICONA client and
        # its already-open CTPP registration — never open a second connection
        # or a second CTPP (two CTPP registrations make the device drop video).
        client = self._get_shared_client()
        if client is None or not client.connected:
            raise RuntimeError("shared ICONA connection not available")

        # Pause the doorbell VIP listener so it stops consuming CTPP messages
        # meant for the video session. CTPP/CSPB stay open and are reused by
        # the session directly; the listener is resumed on stop/idle.
        events = self._coordinator.events_manager
        if events is not None:
            with contextlib.suppress(Exception):
                await events.async_pause_local()

        # Serialise CTPP negotiation with any other CTPP user (device only
        # handles one negotiation at a time).
        async with self._coordinator.ctpp_lock:
            vip = self._vip() or {}
            config = DeviceConfig(
                apt_address=vip.get("apt-address", ""),
                apt_subaddress=vip.get("apt-subaddress", 0),
                caller_address=entrance,
            )
            self._server.reset()
            # Forward any ring seen on CTPP during the call to the events
            # manager — the doorbell listener is paused while video holds the
            # channel, so this keeps mid-call rings from being lost.
            on_ring = None
            if events is not None:
                on_ring = events.handle_ring
            self._session = VideoCallSession(
                client,
                config,
                auto_timeout=False,
                rtsp_server=self._server,
                on_ring=on_ring,
                device_model=self._coordinator.server_info.get("model", ""),
            )
            await self._session.start()
        self._server.mark_ready()
        self._entrance = entrance
        _LOGGER.info("Live video call started to entrance %s", entrance)

    # --- inbound (device-initiated ring answer) --------------------------

    async def async_start_inbound(
        self, entrance: str, ring_ts: int, renewal_ack_ts: int = 0,
        preview_only: bool = False,
    ) -> bool:
        """Answer a device-initiated ring and start two-way media.

        Mirrors the outbound _start_session flow (pause listener, reuse shared
        client + held CTPP, hold the RTSP server) but drives the PCAP-verified
        20-step inbound answer sequence instead of the outbound one. Returns
        True on success.

        preview_only: grab the stream WITHOUT sending call_accepted, so the
        entrance never shows the ring as answered (true-preview experiment).
        """
        async with self._lock:
            client = self._get_shared_client()
            if client is None or not client.connected:
                _LOGGER.warning("Inbound: shared ICONA connection not available")
                return False

            # If a session is already up, don't stomp it.
            if self._session is not None and self._session.active:
                _LOGGER.debug("Inbound: a video session is already active — skipping")
                return False

            if self._server is None:
                self._server = LocalRtspServer()
                await self._server.start()

            # Pause the doorbell listener so the answer sequence owns CTPP.
            events = self._coordinator.events_manager
            if events is not None:
                with contextlib.suppress(Exception):
                    await events.async_pause_local()

            async with self._coordinator.ctpp_lock:
                vip = self._vip() or {}
                config = DeviceConfig(
                    apt_address=vip.get("apt-address", ""),
                    apt_subaddress=vip.get("apt-subaddress", 0),
                    caller_address=entrance,
                )
                self._server.reset()
                on_ring = events.handle_ring if events is not None else None
                session = VideoCallSession(
                    client,
                    config,
                    auto_timeout=True,
                    rtsp_server=self._server,
                    on_ring=on_ring,
                    device_model=self._coordinator.server_info.get("model", ""),
                )
                try:
                    await session.start_inbound(
                        entrance, ring_ts, renewal_ack_ts=renewal_ack_ts,
                        preview_only=preview_only,
                    )
                except Exception as err:  # noqa: BLE001
                    _LOGGER.warning("Inbound call answer failed: %s", err)
                    with contextlib.suppress(Exception):
                        await session.stop()
                    # Hand CTPP back to the doorbell listener.
                    if events is not None:
                        with contextlib.suppress(Exception):
                            await events.async_resume_local()
                    return False
                self._session = session

            self._server.mark_ready()
            self._entrance = entrance
            self._touch()
            self._arm_idle_monitor()
            _LOGGER.info(
                "Inbound video %s (entrance %s)",
                "preview started (no accept)" if preview_only else "call answered",
                entrance,
            )
            return True

    async def async_answer_inbound(self) -> bool:
        """Start two-way audio (TX) for the active inbound call."""
        session = self._session
        if session is None or not session.active:
            _LOGGER.debug("answer_inbound: no active inbound session")
            return False
        session.answer_inbound()
        return True

    async def async_grab_snapshot(self) -> bytes | None:
        """Grab one JPEG from the currently-active session's receiver.

        Used by the on-ring snapshot: after `async_start_inbound` has the
        preview video flowing, pull a frame without opening a second call.
        A near-empty (black) first frame is replaced by a later one for up to
        _RING_SNAPSHOT_SETTLE seconds; the largest frame seen wins.
        """
        rx = self._session.rtp_receiver if self._session else None
        if rx is None:
            return None
        best: bytes | None = None
        deadline: float | None = None
        first_size = frames = 0
        try:
            jpeg = await rx.get_jpeg_frame(timeout=_SNAPSHOT_TIMEOUT)
            while jpeg:
                frames += 1
                if best is None or len(jpeg) > len(best):
                    best = jpeg
                if len(jpeg) >= _RING_SNAPSHOT_MIN_BYTES:
                    break
                if deadline is None:
                    deadline = self.hass.loop.time() + _RING_SNAPSHOT_SETTLE
                    first_size = len(jpeg)
                remaining = deadline - self.hass.loop.time()
                if remaining <= 0:
                    break
                jpeg = await rx.get_jpeg_frame(timeout=remaining)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("On-ring snapshot decode failed: %s", err)
        if deadline is not None:
            _LOGGER.debug(
                "On-ring snapshot: first frame %d bytes looked black, kept %d bytes "
                "after %d frames (%.1f s)",
                first_size,
                len(best) if best else 0,
                frames,
                _RING_SNAPSHOT_SETTLE - max(0.0, deadline - self.hass.loop.time()),
            )
        if best:
            self._touch()
            _LOGGER.debug("On-ring snapshot: %d byte JPEG", len(best))
        return best

    async def async_release_after_snapshot(
        self, ring_at: float, grace: float = 6.0
    ) -> None:
        """Drop a snapshot-only preview call — unless someone is watching.

        A live view shares this single session, so we must not cut it off.
        Waits a short grace for a concurrent live view to attach; if a viewer
        is present, or any ``stream_source`` was requested after the ring, the
        call is left for the idle monitor to reap. The final decision is made
        under the lock (which ``stream_source`` also holds) so it can't race a
        viewer that attaches at the last moment.
        """
        loop = self.hass.loop
        deadline = loop.time() + grace
        while loop.time() < deadline:
            server = self._server
            if (server is not None and server.client_count > 0) or (
                self._last_stream_request > ring_at
            ):
                return
            await asyncio.sleep(0.5)
        async with self._lock:
            server = self._server
            if server is None or server.client_count > 0:
                return
            if self._last_stream_request > ring_at:
                return
            await self._stop_session("on-ring snapshot done")

    async def _stop_session(self, reason: str = "", resume_listener: bool = True) -> None:
        if self._session is not None:
            _LOGGER.debug("Stopping video call (%s)", reason)
            with contextlib.suppress(Exception):
                await self._session.stop()
            self._session = None
        self._entrance = None
        if self._server is not None:
            self._server.mark_not_ready()
        # Hand the CTPP channel back to the doorbell listener. Skipped on
        # reconnect teardown (the shared client is dead; the coordinator
        # re-attaches the listener after it re-opens CTPP).
        if resume_listener:
            events = self._coordinator.events_manager
            if events is not None:
                with contextlib.suppress(Exception):
                    await events.async_resume_local()

    async def async_stop_for_reconnect(self) -> None:
        """Stop any active session without resuming the listener.

        Called by the coordinator when the shared connection dropped — the old
        session holds a reference to the dead client; the coordinator will
        re-attach the listener itself once CTPP is re-opened.
        """
        async with self._lock:
            if self._idle_task and not self._idle_task.done():
                self._idle_task.cancel()
            await self._stop_session("reconnect", resume_listener=False)

    def _arm_idle_monitor(self) -> None:
        if self._idle_task and not self._idle_task.done():
            return
        self._idle_task = self.hass.async_create_background_task(
            self._idle_monitor(), "comelit_stream_idle"
        )

    async def _idle_monitor(self) -> None:
        """Recycle a stalled (dropped) call and stop the call when idle."""
        await asyncio.sleep(_CONNECT_GRACE)
        loop = self.hass.loop
        last_pkts = -1
        stalled_since: float | None = None
        while True:
            await asyncio.sleep(2.0)
            session = self._session
            server = self._server
            if session is None or server is None:
                return
            if not session.active:
                async with self._lock:
                    await self._stop_session("inactive")
                return

            rx = session.rtp_receiver
            pkts = (
                rx.tcp_media_packet_count + rx.udp_media_packet_count if rx else 0
            )
            now = loop.time()

            # Liveness: media must keep flowing while a call is up.
            if pkts != last_pkts:
                last_pkts = pkts
                stalled_since = None
            elif stalled_since is None:
                stalled_since = now
            elif now - stalled_since >= _STALL_TIMEOUT:
                _LOGGER.warning(
                    "Video media stalled %.0fs (device dropped the call?) — recycling",
                    now - stalled_since,
                )
                async with self._lock:
                    await self._stop_session("media stalled")
                return

            # Idle: no live viewers and no recent still requests.
            if (
                server.client_count == 0
                and now - self._last_use >= _IDLE_TIMEOUT
            ):
                async with self._lock:
                    if (
                        self._server
                        and self._server.client_count == 0
                        and loop.time() - self._last_use >= _IDLE_TIMEOUT
                    ):
                        _LOGGER.info("No viewers/stills — stopping live video call")
                        await self._stop_session("idle")
                return

    async def async_shutdown(self) -> None:
        """Tear down the call and RTSP server (on entry unload)."""
        async with self._lock:
            if self._idle_task and not self._idle_task.done():
                self._idle_task.cancel()
            await self._stop_session("shutdown", resume_listener=False)
            if self._server is not None:
                with contextlib.suppress(Exception):
                    await self._server.stop()
                self._server = None
