"""Built-in synthetic H.264 TCP streamer with capability reporting and live control hot-reconfig."""

from __future__ import annotations

from fractions import Fraction
import json
import logging
import socket
import threading
import time

import numpy as np
from PIL import Image, ImageDraw

from vcam_desktop.net.security import (
    PlainSocketChannel,
    SocketChannel,
    b64url_decode,
    b64url_encode,
    drive_client_tls_handshake,
    generate_ephemeral_client_identity,
)
from vcam_desktop.protocol import (
    DeviceCapabilities,
    FrameParser,
    HelloMessage,
    MsgType,
    StatusMessage,
    encode_rotation_flags,
    pack_frame,
)
from vcam_desktop.rust_bridge import get_rust_core

logger = logging.getLogger(__name__)


def generate_high_motion_frame(
    width: int,
    height: int,
    frame_idx: int,
    *,
    noise_tile: np.ndarray | None = None,
) -> np.ndarray:
    """Fast NumPy vectorized high-entropy / high-motion RGB24 frame for stressing encoders & decoders.

    Combines rapidly scrolling multi-frequency checkerboard stripes, dynamic grain noise,
    counter-moving high-contrast blocks, and periodic scene-cut polarity flips every 30 frames.
    """
    if noise_tile is None:
        rng = np.random.default_rng(2026)
        noise_tile = rng.integers(0, 72, size=(120, 160, 3), dtype=np.uint8)
    th, tw, _ = noise_tile.shape
    shift_x = (frame_idx * 23) % tw
    shift_y = (frame_idx * 17) % th
    rolled = np.roll(np.roll(noise_tile, shift_y, axis=0), shift_x, axis=1)
    reps_y = (height + th - 1) // th
    reps_x = (width + tw - 1) // tw
    frame = np.tile(rolled, (reps_y, reps_x, 1))[:height, :width, :].copy()

    # Rapid diagonal motion wave (forces dense inter-frame motion vectors)
    xs = ((np.arange(width, dtype=np.uint16) + frame_idx * 19) // 16) & 1
    ys = ((np.arange(height, dtype=np.uint16) + frame_idx * 13) // 16) & 1
    checker = (xs[None, :] ^ ys[:, None]).astype(np.uint8) * 110
    if (frame_idx // 30) % 2 == 1:
        # Scene-cut color palette inversion every 30 frames (creates realistic IDR/P bitrate spikes)
        frame[:, :, 0] = np.clip(frame[:, :, 0].astype(np.uint16) + checker + 45, 0, 255).astype(np.uint8)
        frame[:, :, 2] = np.clip(220 - frame[:, :, 2].astype(np.int16) + (checker >> 1), 0, 255).astype(np.uint8)
    else:
        frame[:, :, 1] = np.clip(frame[:, :, 1].astype(np.uint16) + checker + 30, 0, 255).astype(np.uint8)
        frame[:, :, 0] = np.clip(frame[:, :, 0].astype(np.uint16) + (checker >> 1), 0, 255).astype(np.uint8)

    # Fast counter-moving foreground sprites
    bw = max(48, width // 6)
    bh = max(48, height // 6)
    x1 = (frame_idx * 47) % max(1, width - bw)
    y1 = (frame_idx * 29) % max(1, height - bh)
    frame[y1 : y1 + bh, x1 : x1 + bw] = ((frame_idx * 37) % 255, 40, (255 - (frame_idx * 29) % 255))

    x2 = (width - bw - (frame_idx * 39) % max(1, width - bw))
    y2 = (height - bh - (frame_idx * 31) % max(1, height - bh))
    frame[y2 : y2 + bh, x2 : x2 + bw] = (240, (frame_idx * 53) % 255, 30)
    return frame


def _generate_test_frame(
    width: int,
    height: int,
    frame_idx: int,
    zoom: float = 1.0,
    facing: str = "back",
    rot_mode: str = "auto",
) -> np.ndarray:
    """Create a moving colorful test pattern with crosshair and telemetry text."""
    img = Image.new("RGB", (width, height), (18, 22, 30))
    draw = ImageDraw.Draw(img)

    bars = [
        (239, 68, 68),
        (245, 158, 11),
        (34, 197, 94),
        (59, 130, 246),
        (168, 85, 247),
        (236, 72, 153),
    ]
    bar_w = max(1, width // len(bars))
    for i, color in enumerate(bars):
        draw.rectangle([i * bar_w, 0, (i + 1) * bar_w, height // 6], fill=color)

    box_size = max(36, int(min(width, height) // 7 * min(2.2, max(0.6, zoom))))
    t = (frame_idx * 8) % max(1, (width - box_size))
    by = max(0, height // 2 - box_size // 2)
    draw.rectangle(
        [t, by, min(width - 1, t + box_size), min(height - 1, by + box_size)],
        fill=(59, 130, 246),
        outline=(255, 255, 255),
        width=3,
    )

    cx, cy = width // 2, height // 2
    draw.line([(cx - 40, cy), (cx + 40, cy)], fill=(226, 232, 240), width=2)
    draw.line([(cx, cy - 40), (cx, cy + 40)], fill=(226, 232, 240), width=2)
    draw.rectangle([8, 8, width - 9, height - 9], outline=(100, 116, 139), width=2)

    draw.text(
        (20, max(20, height - 38)),
        f"VCam TestSource | {width}x{height} | {facing} | {zoom:.1f}x | rot:{rot_mode} | #{frame_idx}",
        fill=(241, 245, 249),
    )
    return np.asarray(img, dtype=np.uint8)


class SyntheticH264Streamer:
    """Encodes animated frames to H.264 Annex-B over VCAM v1/v2 TCP and supports live hot-reconfig."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 9000,
        width: int = 1280,
        height: int = 720,
        fps: int = 30,
        bitrate_kbps: int = 6000,
        codec: str = "h264",
        high_motion: bool = True,
        encrypted: bool = False,
        expected_server_fingerprint: str | None = None,
        qr_token: str | None = None,
        pairing_code: str | None = None,
        client_identity: tuple[bytes, bytes, bytes, str, str] | None = None,
    ) -> None:
        self._host = host
        self._port = port
        self._width = width
        self._height = height
        self._fps = fps
        self._bitrate_kbps = bitrate_kbps
        self._codec = "hevc" if codec.lower() in ("hevc", "h265") else "h264"
        self._high_motion = high_motion
        self._encrypted = encrypted
        self._expected_server_fp = expected_server_fingerprint
        self._qr_token = qr_token
        self._pairing_code = pairing_code
        self._client_identity = client_identity
        self._rotation = 0
        self._rotation_mode = "auto"
        self._facing = "back"
        self._torch = False
        self._zoom = 1.0

        self._state_lock = threading.Lock()
        self._reconfig_needed = False
        self._status_dirty = False
        self._keyframe_requested = False
        self._running = False
        self._thread: threading.Thread | None = None

    @property
    def is_running(self) -> bool:
        return self._running

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(
            target=self._run,
            name="vcam-synthetic-h264",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def _capabilities(self) -> DeviceCapabilities:
        if self._facing == "front":
            return DeviceCapabilities(
                resolutions=[(854, 480), (1280, 720), (1920, 1080)],
                fps=[24, 30],
                bitrates_kbps=[2000, 4000, 6000, 10000],
                zoom_min=1.0,
                zoom_max=2.0,
                zoom_presets=[1.0, 2.0],
                has_flash=False,
            )
        return DeviceCapabilities(
            resolutions=[
                (854, 480),
                (1280, 720),
                (1920, 1080),
                (2560, 1440),
                (3840, 2160),
            ],
            fps=[24, 30, 60],
            bitrates_kbps=[2000, 4000, 6000, 10000, 16000, 20000],
            zoom_min=0.6,
            zoom_max=10.0,
            zoom_presets=[0.6, 1.0, 2.0, 3.2],
            has_flash=True,
        )

    def _build_hello(self) -> HelloMessage:
        with self._state_lock:
            return HelloMessage(
                device="VCam-TestSource",
                width=self._width,
                height=self._height,
                fps=self._fps,
                bitrate_kbps=self._bitrate_kbps,
                codec=self._codec,
                rotation=self._rotation,
                rotation_mode=self._rotation_mode,
                facing=self._facing,
                torch=self._torch,
                zoom=self._zoom,
                capabilities=self._capabilities(),
            )

    def _open_encoder(self, av_mod, width: int, height: int, fps: int, codec_name: str = "h264"):
        # Ensure even dimensions for yuv420p
        w = width - (width % 2)
        h = height - (height % 2)
        use_hevc = codec_name == "hevc" and "libx265" in av_mod.codecs_available
        codec = av_mod.CodecContext.create("libx265" if use_hevc else "libx264", "w")
        codec.width = w
        codec.height = h
        codec.pix_fmt = "yuv420p"
        codec.time_base = Fraction(1, max(1, fps))
        codec.gop_size = max(1, fps)
        if use_hevc:
            codec.options = {
                "preset": "ultrafast",
                "tune": "zerolatency",
                "x265-params": "log-level=none:repeat-headers=1:bframes=0",
            }
        else:
            codec.options = {
                "preset": "ultrafast",
                "tune": "zerolatency",
                "profile": "baseline",
                "x264-params": "repeat-headers=1:annexb=1:bframes=0",
            }
        codec.open()
        return codec, w, h

    def _reader_loop(self, chan: SocketChannel) -> None:
        parser = FrameParser()
        while self._running:
            try:
                chunk = chan.recv(4096)
            except TimeoutError:
                continue
            except OSError:
                break
            if not chunk:
                break
            for pkt in parser.feed(chunk):
                if pkt.msg_type == MsgType.CONTROL:
                    self._apply_control(pkt.payload)

    def _apply_control(self, payload: bytes) -> None:
        try:
            obj = json.loads(payload.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return
        cmd = obj.get("cmd")
        with self._state_lock:
            if cmd == "set_stream_config":
                self._width = max(160, int(obj.get("width", self._width)))
                self._height = max(120, int(obj.get("height", self._height)))
                self._fps = max(10, min(60, int(obj.get("fps", self._fps))))
                self._bitrate_kbps = max(500, int(obj.get("bitrate_kbps", self._bitrate_kbps)))
                self._reconfig_needed = True
            elif cmd == "set_rotation_mode":
                mode = str(obj.get("mode", "auto"))
                self._rotation_mode = "manual" if mode == "manual" else "auto"
                if "rotation" in obj:
                    self._rotation = int(obj["rotation"]) % 360
                self._reconfig_needed = True
            elif cmd == "set_zoom":
                self._zoom = float(obj.get("ratio", 1.0))
                self._status_dirty = True
            elif cmd == "set_torch":
                self._torch = bool(obj.get("enabled", False))
                self._status_dirty = True
            elif cmd == "set_codec":
                c = str(obj.get("codec", "h264")).strip().lower()
                self._codec = "hevc" if c in ("hevc", "h265") else "h264"
                self._reconfig_needed = True
            elif cmd == "request_keyframe":
                self._keyframe_requested = True
            elif cmd == "switch_camera":
                self._facing = "front" if self._facing == "back" else "back"
                if self._facing == "front":
                    self._torch = False
                    self._zoom = 1.0
                self._reconfig_needed = True

    def _perform_v2_auth(self, chan: SocketChannel) -> None:
        tls_sess = getattr(chan, "tls_session", None)
        if tls_sess is None:
            raise OSError("Missing TLS session on encrypted channel")
        rc = get_rust_core()
        hw_aes = bool(rc.rust_has_hardware_aes()) if rc is not None and hasattr(rc, "rust_has_hardware_aes") else False
        parser = FrameParser()
        spake_cli = None
        if self._qr_token:
            auth_hello: dict[str, object] = {
                "mode": "qr",
                "device": "VCam-TestSource",
                "hw_aes": hw_aes,
                "dialed_port": self._port,
                "qr_token": self._qr_token,
            }
        elif self._pairing_code:
            ekm_auth = bytes(tls_sess.export_auth_ekm())
            spake_cli = rc.RustSpake2Client(self._pairing_code.encode("utf-8"), ekm_auth)
            auth_hello = {
                "mode": "code_spake2",
                "device": "VCam-TestSource",
                "hw_aes": hw_aes,
                "dialed_port": self._port,
                "pa": b64url_encode(bytes(spake_cli.public_message())),
            }
        else:
            auth_hello = {
                "mode": "approve",
                "device": "VCam-TestSource",
                "hw_aes": hw_aes,
                "dialed_port": self._port,
            }
        chan.sendall(pack_frame(MsgType.AUTH_HELLO, json.dumps(auth_hello, separators=(",", ":")).encode("utf-8")))
        deadline = time.monotonic() + 5.0
        while self._running and time.monotonic() < deadline:
            try:
                chunk = chan.recv(4096)
            except TimeoutError:
                continue
            if not chunk:
                raise OSError("Server closed during VCAM v2 auth")
            for pkt in parser.feed(chunk):
                if pkt.msg_type == MsgType.AUTH_STEP and spake_cli is not None:
                    obj = json.loads(pkt.payload.decode("utf-8"))
                    ca, _k = spake_cli.finish(b64url_decode(str(obj["pb"])), b64url_decode(str(obj["cb"])))
                    chan.sendall(
                        pack_frame(
                            MsgType.AUTH_STEP,
                            json.dumps({"ca": b64url_encode(bytes(ca))}, separators=(",", ":")).encode("utf-8"),
                        )
                    )
                elif pkt.msg_type == MsgType.AUTH_RESULT:
                    obj = json.loads(pkt.payload.decode("utf-8"))
                    st = str(obj.get("status", ""))
                    if st == "ok":
                        return
                    if st == "pending_approval":
                        continue
                    raise OSError(f"VCAM v2 auth rejected: {obj.get('reason', st)}")
        raise OSError("VCAM v2 auth timed out")

    def _run(self) -> None:
        import av

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        chan: SocketChannel | None = None
        try:
            sock.settimeout(3.0)
            sock.connect((self._host, self._port))
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

            if self._encrypted:
                ident = self._client_identity or generate_ephemeral_client_identity("VCam-TestSource")
                chan = drive_client_tls_handshake(
                    sock,
                    ident[0],
                    ident[1],
                    expected_server_fingerprint=self._expected_server_fp,
                )
                chan.settimeout(0.5)
                self._perform_v2_auth(chan)
            else:
                sock.settimeout(0.5)
                chan = PlainSocketChannel(sock)

            reader = threading.Thread(target=self._reader_loop, args=(chan,), daemon=True)
            reader.start()

            chan.sendall(pack_frame(MsgType.HELLO, self._build_hello().to_bytes()))

            with self._state_lock:
                cur_w, cur_h, cur_fps, cur_codec = self._width, self._height, self._fps, self._codec
            codec, enc_w, enc_h = self._open_encoder(av, cur_w, cur_h, cur_fps, cur_codec)
            if codec.extradata:
                chan.sendall(pack_frame(MsgType.VIDEO_CONFIG, bytes(codec.extradata)))

            frame_idx = 0
            last_status = time.monotonic()
            rng = np.random.default_rng(2026)
            noise_tile = rng.integers(0, 72, size=(120, 160, 3), dtype=np.uint8)

            while self._running:
                with self._state_lock:
                    need_reconfig = self._reconfig_needed
                    self._reconfig_needed = False
                    status_dirty = self._status_dirty
                    self._status_dirty = False
                    force_keyframe = self._keyframe_requested
                    self._keyframe_requested = False
                    cur_w, cur_h, cur_fps, cur_codec = self._width, self._height, self._fps, self._codec
                    cur_rot = self._rotation
                    cur_rot_mode = self._rotation_mode
                    cur_zoom = self._zoom
                    cur_facing = self._facing
                    cur_torch = self._torch
                    cur_br = self._bitrate_kbps

                if need_reconfig:
                    codec, enc_w, enc_h = self._open_encoder(av, cur_w, cur_h, cur_fps, cur_codec)
                    chan.sendall(pack_frame(MsgType.HELLO, self._build_hello().to_bytes()))
                    if codec.extradata:
                        chan.sendall(pack_frame(MsgType.VIDEO_CONFIG, bytes(codec.extradata)))
                    frame_idx = 0

                t0 = time.monotonic()
                if self._high_motion:
                    rgb = generate_high_motion_frame(enc_w, enc_h, frame_idx, noise_tile=noise_tile)
                else:
                    rgb = _generate_test_frame(
                        enc_w,
                        enc_h,
                        frame_idx,
                        zoom=cur_zoom,
                        facing=cur_facing,
                        rot_mode=cur_rot_mode,
                    )
                av_frame = av.VideoFrame.from_ndarray(rgb, format="rgb24").reformat(format="yuv420p")
                av_frame.pts = frame_idx
                if force_keyframe:
                    av_frame.pict_type = getattr(av.video.frame.PictureType, "I", 1)

                for pkt in codec.encode(av_frame):
                    data = bytes(pkt)
                    if not data:
                        continue
                    flags = encode_rotation_flags(cur_rot, keyframe=bool(pkt.is_keyframe))
                    chan.sendall(pack_frame(MsgType.VIDEO_FRAME, data, flags=flags))

                now = time.monotonic()
                if status_dirty or now - last_status >= 1.5:
                    st = StatusMessage(
                        fps=float(cur_fps),
                        target_fps=cur_fps,
                        bitrate_kbps=cur_br,
                        facing=cur_facing,
                        torch=cur_torch,
                        zoom=cur_zoom,
                        rotation_mode=cur_rot_mode,
                        rotation=cur_rot,
                        width=enc_w,
                        height=enc_h,
                        rtt_ms=8,
                        loss_pct=0.0,
                    )
                    chan.sendall(pack_frame(MsgType.STATUS, st.to_bytes()))
                    last_status = now

                frame_idx += 1
                interval = 1.0 / max(1, cur_fps)
                elapsed = time.monotonic() - t0
                if elapsed < interval:
                    time.sleep(interval - elapsed)
        except Exception as exc:
            logger.warning("Synthetic H.264 streamer stopped: %s", exc)
        finally:
            self._running = False
            if chan is not None:
                chan.close()
            else:
                try:
                    sock.close()
                except OSError:
                    pass
