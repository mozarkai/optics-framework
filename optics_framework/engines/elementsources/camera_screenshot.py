from itertools import combinations
from typing import Callable, Optional, Dict, Any, List, Literal
import inspect
import json
import os
import socket
import time
from urllib.parse import urlparse
import cv2
import numpy as np
import requests
import urllib3
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, field_validator, model_validator
from optics_framework.common import utils
from optics_framework.common.elementsource_interface import ElementSourceInterface
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.image_decode import MAX_ENCODED_BYTES, check_encoded_length, decode_image
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.models import invalid_fields
from optics_framework.common.session_liveness import raise_if_session_dead
from optics_framework.engines.elementsources import camera_lens, screen_finder
from optics_framework.engines.elementsources.webcam import Frames, open_webcam


ENV_SCREENSHOT_URL = "WEBCAM_SCREENSHOT_URL"
ENV_SCREENSHOT_TOKEN = "WEBCAM_SCREENSHOT_TOKEN"  # nosec B105 - an env var name, not a secret
ENV_SCREENSHOT_TCP_PORT = "WEBCAM_SCREENSHOT_TCP_PORT"
ENV_TCP_FALLBACK_HOST = "127.0.0.1"
HTTP_SCHEMES = frozenset({"http", "https"})
HTTP_TIMEOUT_SECONDS = 15
HTTP_OK = 200
ROTATIONS = {"clockwise": cv2.ROTATE_90_CLOCKWISE, "counterclockwise": cv2.ROTATE_90_COUNTERCLOCKWISE}
ROTATION_NAMES = {"cw": "clockwise", "ccw": "counterclockwise"}
HTTP_ERROR_FIELD_LIMIT = 300
HTTP_ERROR_BODY_LIMIT = 4096
# Larger than any screen; a remote caller sets the size, and the frame is allocated at it.
MAX_OUTPUT_SIDE = 8192
CAPTURE_DEADLINE_SECONDS = 15
READ_CHUNK_BYTES = 65536
BRIGHTNESS_STEPS = 8
BRIGHTNESS_RAMP_SECONDS = 1.0
AVERAGED_FRAMES = 3
SCREEN_OFF_SECONDS = 3.0
SCREEN_OFF_POLL_SECONDS = 0.5
LENS_SETTLE_SECONDS = 0.15
POINTER_SETTLE_SECONDS = 0.6
# A local webcam's frame is exposed after the read, so only the pointer's move needs time; a remote camera may buffer.
WEBCAM_POINTER_SETTLE_SECONDS = 0.3
# The focus sweep also looks this far past the screen's edges, at the phone's body, so a dark screen still has edges.
FOCUS_MARGIN = 0.1


def _bounded(value: object) -> str | None:
    return (str(value)[:HTTP_ERROR_FIELD_LIMIT] or None) if value is not None else None


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError(f"Camera screenshot took longer than {CAPTURE_DEADLINE_SECONDS}s")
    return remaining


class CameraScreenshotHttpError(RuntimeError):
    """Raised when the HTTP screenshot endpoint answers with a non-200 status.

    Carries the status plus the ``code`` / ``message`` of the server's JSON error
    body. The bearer token is never part of the message.
    """

    def __init__(self, status: int, code: str | None, message: str | None):
        self.status = status
        self.code = code
        self.server_message = message
        super().__init__(
            f"Camera screenshot request failed: HTTP {status}"
            f" code={code or 'unknown'} message={message or 'none'}"
        )


def corner_points(corners: list[str]) -> np.ndarray:
    """The deskew corners as points; ``ValueError`` unless they are four finite 'x,y' corners of a convex screen, in order."""
    if len(corners) != 4:
        raise ValueError(f"deskew_corners needs 4 points, got {len(corners)}")
    try:
        points = np.array([[float(value) for value in corner.split(",")] for corner in corners], dtype=np.float32)
    except ValueError as exc:
        raise ValueError(f"deskew_corners must be 'x,y' points, got {corners}") from exc
    if points.shape != (4, 2) or not np.isfinite(points).all():
        raise ValueError(f"deskew_corners must be finite 'x,y' points, got {corners}")
    if any(_collinear(*trio) for trio in combinations(points, 3)) or not cv2.isContourConvex(points):
        raise ValueError(f"deskew_corners must be the corners of a convex screen, in order: {corners}")
    return points


def _collinear(a: np.ndarray, b: np.ndarray, c: np.ndarray) -> bool:
    return (b[0] - a[0]) * (c[1] - a[1]) == (b[1] - a[1]) * (c[0] - a[0])


class CapabilitiesConfig(BaseModel):
    camera_index: Optional[int] = Field(None, description="Index of the camera to use")
    url: Optional[str] = Field(
        None,
        description=(
            "Screenshot endpoint: 'ip:port' (raw TCP) or an http(s):// URL "
            "(e.g., 127.0.0.1:3000 or http://127.0.0.1:3000/screenshot)"
        ),
    )
    token: SecretStr | None = Field(
        None,
        description="Bearer token sent to an http(s):// url; masked in repr and dumps",
    )
    out_width: int = Field(1080, gt=0, le=MAX_OUTPUT_SIDE, description="Output width of the screenshot")
    out_height: int = Field(1920, gt=0, le=MAX_OUTPUT_SIDE, description="Output height of the screenshot")
    deskew_corners: Optional[list[str]] = Field(
        None,
        description="The screen's corners in the camera frame as 'x,y': top-left, top-right, bottom-right, bottom-left",
    )
    find_screen: Optional[Literal["auto", "brightness", "frame", "pointer"]] = Field(
        None,
        description=(
            "Find the screen's corners in the camera frame instead of deskew_corners: 'brightness' with the driver's"
            " brightness keys, 'frame' from one frame of a bright screen, 'pointer' from where the camera sees the"
            " driver's pointer, whatever the screen shows; 'auto' tries brightness, then the pointer, and without one"
            " places a black side at the device's bottom, such as Android's gesture bar, from out_width / out_height"
        ),
    )
    camera_width: Optional[int] = Field(None, gt=0, description="Width the webcam captures at; the largest it gives when unset")
    camera_height: Optional[int] = Field(None, gt=0, description="Height the webcam captures at; the largest it gives when unset")
    usb_id: Optional[str] = Field(
        None,
        description="USB vendor:product ID (e.g. '046d:085c') to pick the camera lens when multiple cameras are connected",
    )
    rotation: Optional[Literal["clockwise", "counterclockwise"]] = Field(
        None, description="Quarter turn applied after deskewing; out_width and out_height are the screen as the camera sees it, before the turn"
    )
    header_size: Literal[4, 8] = Field(
        8, description="Size of the image length header in bytes (4 or 8)"
    )
    byte_order: Literal["little", "big"] = Field(
        "little", description="Byte order for the header (little or big endian)"
    )

    model_config = ConfigDict(populate_by_name=True)

    @field_validator("deskew_corners")
    @classmethod
    def _screen_corners(cls, corners: Optional[list[str]]) -> Optional[list[str]]:
        if corners is not None:
            corner_points(corners)
        return corners

    @model_validator(mode="after")
    def _settings_agree(self) -> "CapabilitiesConfig":
        if self.deskew_corners and self.find_screen:
            raise ValueError("set deskew_corners or find_screen, not both")
        if (self.camera_width is None) != (self.camera_height is None):
            raise ValueError("set both camera_width and camera_height, or neither")
        return self

    @field_validator("usb_id")
    @classmethod
    def _valid_usb_id(cls, usb_id: Optional[str]) -> Optional[str]:
        if usb_id is None:
            return None
        cleaned = usb_id.strip().lower()
        if not camera_lens._USB_ID_RE.match(cleaned):
            raise ValueError(f"usb_id must be 'vid:pid' in hex (e.g. '046d:085c'), got {usb_id!r}")
        return cleaned

    @field_validator("rotation", mode="before")
    @classmethod
    def _lowercase_rotation(cls, rotation: Any) -> Any:
        if not isinstance(rotation, str):
            return rotation
        return ROTATION_NAMES.get(rotation.lower(), rotation.lower())

    @property
    def has_camera_index_or_url(self) -> Any:
        return self.camera_index if self.camera_index is not None else self.url


class CameraScreenshot(ElementSourceInterface):
    """
    Capture screenshots using a webcam or TCP connection.
    """

    DEPENDENCY_TYPE = "elements_sources"
    NAME = "camera_screenshot"
    # The frame shows the device screen, so matches map to the window of whichever driver acts on them.
    ACCEPTS_ANY_DRIVER = True

    def __init__(self, config: Optional[Dict[str, Any]] = None, driver: Optional[Any] = None) -> None:
        """
        Initialize the camera capture with either webcam or TCP connection.
        Args:
            config: Optional config dictionary for extensibility.
        """
        if not config:
            internal_logger.error(
                f"No configuration provided for {self.DEPENDENCY_TYPE}: {self.NAME}"
            )
            raise ValueError("Camera screenshot not enabled in config")
        try:
            self.capabilities_model = CapabilitiesConfig(
                **config.get("capabilities", {})
            )
        except ValidationError as ve:
            raise OpticsError(Code.E0503, message=f"Invalid camera_screenshot capabilities: {invalid_fields(ve, config.get('capabilities'), 'capabilities')}") from None
        capabilities: CapabilitiesConfig = self.capabilities_model

        # Initialize configuration variables
        self.driver = driver
        self.camera_index: Optional[int] = capabilities.camera_index
        self.out_width: int = capabilities.out_width
        self.out_height: int = capabilities.out_height
        self.rotation: Optional[str] = capabilities.rotation
        self.find_screen = capabilities.find_screen
        self._deskew: np.ndarray | None = None
        self._corners = np.zeros((4, 2), np.float32)
        self._guard: screen_finder.ViewGuard | None = None
        self._found_on: tuple[int, ...] | None = None
        self._lens: camera_lens.Lens | None = None
        self._focused = False
        self._focus_value: int | None = None
        if capabilities.deskew_corners:
            self._use_corners(corner_points(capabilities.deskew_corners))
        # A driver reads matches in its own frame, so a frame of another size is scaled to the size asked for.
        self._resize = (
            self._deskew is None and not self.find_screen
            and bool({"out_width", "out_height"} & capabilities.model_fields_set)
        )
        self.header_size: int = capabilities.header_size
        self.byte_order: Literal["little", "big"] = capabilities.byte_order

        self.http_url: str | None = None
        self._http_token: str | None = None
        self.sock = None
        self.webcam: Frames | None = None
        self.ip_address = None
        self.port = None

        endpoint, token = self._endpoint_and_token(capabilities)

        if self.camera_index is not None:
            self.webcam = open_webcam(self.camera_index, capabilities.camera_width, capabilities.camera_height)
            self._lens = (
                camera_lens.uvc_lens(
                    camera_index=self.camera_index,
                    webcam=self.webcam,
                    usb_id=capabilities.usb_id,
                )
                if inspect.signature(camera_lens.uvc_lens).parameters
                else camera_lens.uvc_lens()
            )
        elif endpoint and urlparse(endpoint).scheme.lower() in HTTP_SCHEMES:
            self.http_url = endpoint
            self._http_token = token
        elif endpoint:
            self.ip_address, self.port = self._parse_ip_port(endpoint)
            self.sock = self.create_tcp_connection(ip=self.ip_address, port=self.port)
        else:
            raise ValueError("No camera_index or valid URL provided")

        self.camera_screenshot_config = config

    @staticmethod
    def _parse_ip_port(endpoint: str) -> tuple[str, int]:
        """Split an ``ip:port`` endpoint for the raw-TCP protocol."""
        try:
            ip_port = str(endpoint).split(":")
            if len(ip_port) != 2:
                raise ValueError(
                    f"Invalid URL format: {endpoint}. Expected format: ip:port"
                )
            ip_address, port_str = ip_port
            return ip_address, int(port_str)
        except (ValueError, TypeError) as e:
            internal_logger.error(f"Failed to parse URL {endpoint}: {e}")
            raise ValueError(f"Invalid URL format: {endpoint}")

    def _use_corners(self, corners: np.ndarray) -> None:
        right, bottom = self.out_width - 1, self.out_height - 1
        self._deskew = cv2.getPerspectiveTransform(
            corners.astype(np.float32),
            np.array([[0, 0], [right, 0], [right, bottom], [0, bottom]], dtype=np.float32),
        )
        self._corners = corners
        self._guard = None
        self._focused = False

    def capture(self) -> np.ndarray:
        """The screen from the webcam, the HTTP endpoint or the TCP connection, deskewed and rotated as configured."""
        frame = self._capture_frame()
        if frame is None or frame.size == 0:
            return frame
        if self.find_screen and self._deskew is None:
            frame = self._find_screen(frame)
        else:
            frame = self._focus(frame)
        if self._deskew is not None:
            frame = self._screen(frame)
        elif self._resize and frame.shape[:2] != (self.out_height, self.out_width):
            frame = cv2.resize(frame, (self.out_width, self.out_height), interpolation=cv2.INTER_AREA)
        if self.rotation:
            frame = cv2.rotate(frame, ROTATIONS[self.rotation])
        return frame

    def _screen(self, frame: np.ndarray) -> np.ndarray:
        """The deskewed screen; E0305 when the phone left its place or the screen stays dark."""
        if self._guard is None:
            self._guard = screen_finder.ViewGuard(frame, self._corners)
            if not self._guard.anchored:
                internal_logger.info("The area around the screen has no texture, so a moved phone or camera goes unnoticed")
        elif self._guard.moved(frame):
            if not self.find_screen:
                raise self._blind("the phone or the camera moved since the first frame; set deskew_corners again", frame)
            internal_logger.warning("The phone or the camera moved; focusing and finding the screen again")
            self._deskew, self._focused = None, False
            frame = self._find_screen(frame)
        deadline = time.monotonic() + SCREEN_OFF_SECONDS
        screen = self._warp(frame)
        while screen_finder.screen_dark(screen):
            if time.monotonic() >= deadline:
                raise self._blind("the screen is off", frame)
            time.sleep(SCREEN_OFF_POLL_SECONDS)
            frame = self._capture_frame()
            screen = self._warp(frame)
        return screen

    def _find_screen(self, frame: np.ndarray) -> np.ndarray:
        """A frame taken after the screen is found in a sharp frame and the lens is held on it."""
        try:
            self._calibrate(self._focus(frame))
        except BaseException:
            self._focused = False
            raise
        return self._focus(self._capture_frame())

    def _focus(self, frame: np.ndarray) -> np.ndarray:
        """The frame, or one taken after the lens is held where the screen, or the whole frame before one is found, is sharpest."""
        if self._lens is None or self._focused:
            return frame
        self._focused = True
        area = self._focus_area(frame.shape[:2])

        def sharpness() -> float:
            time.sleep(LENS_SETTLE_SECONDS)
            gray = cv2.cvtColor(self.webcam.frame()[area], cv2.COLOR_BGR2GRAY)
            return float(cv2.Laplacian(gray, cv2.CV_32F).var())

        started = time.monotonic()
        try:
            near = self._focus_value if self._focus_value is not None else camera_lens.saved_focus(self._lens)
            value = camera_lens.sharpest(self._lens, sharpness, near=near)
        except OSError as exc:
            internal_logger.warning(f"Cannot set the camera's focus ({exc}); giving focus back to the camera")
            self._autofocus()
            self._lens = None
            return frame
        except BaseException:
            self._autofocus()
            self._focused = False
            raise
        if value is None:
            if self._focus_value is None:
                # Optics cannot tell which camera camera_index opened, so a lens that never sharpened its view may be another camera's.
                internal_logger.warning("The camera's focus did not change the view; leaving its autofocus on")
                self._lens = None
        else:
            self._focus_value = value
            camera_lens.save_focus(self._lens, value)
            internal_logger.info(f"Holding the camera's focus at {value} (found in {time.monotonic() - started:.1f}s)")
        # The search ends by moving the lens; a frame taken before it stops is soft.
        time.sleep(LENS_SETTLE_SECONDS)
        return self._capture_frame()

    def _autofocus(self) -> None:
        try:
            self._lens.focus(None)
        except OSError as exc:
            internal_logger.warning(f"The camera's autofocus could not be turned back on: {exc}")

    def _focus_area(self, shape: tuple[int, ...]) -> tuple[slice, slice]:
        if self._deskew is None:
            return slice(None), slice(None)
        low, high = self._corners.min(axis=0), self._corners.max(axis=0)
        pad = (high - low) * FOCUS_MARGIN
        (left, top), (right, bottom) = np.maximum(low - pad, 0).astype(int), (high + pad).astype(int)
        return slice(top, min(bottom, shape[0])), slice(left, min(right, shape[1]))

    def _warp(self, frame: np.ndarray) -> np.ndarray:
        """The deskewed screen; a frame of another size than the one the corners came from finds the screen again."""
        if self._found_on not in (None, frame.shape[:2]):
            self._calibrate(frame)
        return cv2.warpPerspective(frame, self._deskew, (self.out_width, self.out_height))

    def _calibrate(self, frame: np.ndarray) -> None:
        finder = {"pointer": self._pointer_corners, "auto": self._auto_corners}.get(self.find_screen, self._lit_corners)
        name, corners = finder(frame)
        self._use_corners(corners)
        self._found_on = frame.shape[:2]
        found = ", ".join(f'"{x:.0f},{y:.0f}"' for x, y in corners)
        internal_logger.info(f"Found the screen in the camera frame by {name}: deskew_corners: [{found}]")
        marked = frame.copy()
        cv2.polylines(marked, [corners.astype(np.int32)], True, (0, 255, 0), 2)
        self._save(marked, "camera_screen_found")

    def _lit_corners(self, frame: np.ndarray) -> tuple[str, np.ndarray]:
        try:
            return self._lit_screen(frame)
        except screen_finder.ScreenNotFound as exc:
            raise self._blind(f"no screen found: {exc}", frame) from exc

    def _lit_screen(self, frame: np.ndarray, place_dark_side: bool = True) -> tuple[str, np.ndarray]:
        reasons = []
        # The camera side of the device's bottom: rotation turns the frame upright.
        dark_side = {None: 2, "clockwise": 1, "counterclockwise": 3}[self.rotation] if place_dark_side else None
        for name, signals in self._screen_signals(frame):
            try:
                region, edge = signals()
                corners, placed = screen_finder.find_screen(region, edge, self.out_width / self.out_height, dark_side)
                if placed:
                    name = f"{name}, its {placed} edge dark and placed by out_width / out_height"
                return name, corners
            except screen_finder.ScreenNotFound as exc:
                internal_logger.info(f"No screen found by {name}: {exc}")
                reasons.append(str(exc))
        raise screen_finder.ScreenNotFound("; ".join(reasons))

    def _auto_corners(self, frame: np.ndarray) -> tuple[str, np.ndarray]:
        """Brightness, then the pointer where the driver shows one: a screen dark to its edges has no lit rectangle.

        The pointer finds a dark side exactly, so only a driver without one has that side placed by the screen's size.
        """
        points = self.driver is not None and self.driver.supports("point_at")
        try:
            return self._lit_screen(frame, place_dark_side=not points)
        except screen_finder.ScreenNotFound as lit:
            if not points:
                raise self._blind(f"no screen found: {lit}, and the driver shows no pointer", frame) from lit
            internal_logger.info(f"No lit screen found ({lit}); finding it with the driver's pointer")
            return self._pointer_corners(frame)

    def _pointer_corners(self, frame: np.ndarray) -> tuple[str, np.ndarray]:
        """The corners from frames with the driver's pointer at known places on the screen, each between two frames with it elsewhere."""
        if self.driver is None:
            raise OpticsError(Code.E0501, message="find_screen: pointer moves the pointer of a driver; enable one, or set deskew_corners")
        width, height = (self.out_height, self.out_width) if self.rotation else (self.out_width, self.out_height)
        start, end = screen_finder.POINTER_EDGES
        places = np.float32([start, *screen_finder.POINTER_GRID, end])
        seen = []
        try:
            first = before = self._at_pointer(places[0])
            at = self._at_pointer(places[1])
            for place in places[2:]:
                after = self._at_pointer(place)
                seen.append(screen_finder.pointer_spot(before, at, after))
                before, at = at, after
            self.driver.point_at(None)
        except OpticsError as exc:
            if exc.code != Code.E0105:
                raise
            raise OpticsError(Code.E0501, message=f"find_screen: pointer needs a driver that shows a pointer ({exc.message}); set deskew_corners") from exc
        try:
            corners = screen_finder.pointer_corners(
                places[1:-1] * (width, height), np.float32(seen), self._unrotated_corners(), self.out_width / self.out_height, frame.shape
            )
        except screen_finder.ScreenNotFound as exc:
            raise self._blind(f"no screen found: {exc}", first.astype(np.uint8)) from exc
        return "pointer", corners

    def _at_pointer(self, place: np.ndarray) -> np.ndarray:
        self.driver.point_at((float(place[0]), float(place[1])))
        time.sleep(POINTER_SETTLE_SECONDS if self.webcam is None else WEBCAM_POINTER_SETTLE_SECONDS)
        return np.mean([self._capture_frame().astype(np.float32) for _ in range(AVERAGED_FRAMES)], axis=0)

    def _unrotated_corners(self) -> np.ndarray:
        """The corners of the deskewed frame, before its rotation, in the screen pixels the driver uses."""
        right, bottom = self.out_width - 1, self.out_height - 1
        x, y = np.float32([0, right, right, 0]), np.float32([0, 0, bottom, bottom])
        if self.rotation == "clockwise":
            return np.stack([bottom - y, x], axis=1)
        if self.rotation == "counterclockwise":
            return np.stack([y, right - x], axis=1)
        return np.stack([x, y], axis=1)

    def _screen_signals(self, frame: np.ndarray) -> list[tuple[str, Callable[[], tuple[np.ndarray, np.ndarray]]]]:
        """The ways to find the screen, best first; brightness falls back to one frame when the keys do nothing."""
        ways = [("one frame", lambda: screen_finder.frame_signals(frame))]
        if self.find_screen not in ("auto", "brightness"):
            return ways
        if self.driver is None and self.find_screen == "auto":
            return ways
        if self.driver is None:
            raise OpticsError(Code.E0501, message=f"find_screen: {self.find_screen} presses the brightness keys of a driver; enable one, or use find_screen: frame")
        try:
            dim = self._at_brightness("brightnessdown")
            bright = self._at_brightness("brightnessup")
            ways.insert(0, ("brightness", lambda: screen_finder.brightness_signals(dim, bright)))
        except Exception as exc:
            raise_if_session_dead(exc)
            internal_logger.warning(f"The driver did not press the brightness keys ({exc}); finding the screen in one frame")
        self.driver.apply_brightness()
        return ways

    def _at_brightness(self, key: str) -> np.ndarray:
        for _ in range(BRIGHTNESS_STEPS):
            self.driver.press_keycode(key)
        time.sleep(BRIGHTNESS_RAMP_SECONDS)
        return np.mean([self._capture_frame().astype(np.float32) for _ in range(AVERAGED_FRAMES)], axis=0)

    def _blind(self, cause: str, frame: np.ndarray) -> OpticsError:
        saved = self._save(frame, "camera_blind")
        where = f" The camera frame is saved as {saved}." if saved else ""
        internal_logger.error(f"The camera does not see the device screen: {cause}.{where}")
        return OpticsError(Code.E0305, message=f"The camera does not see the device screen: {cause}.{where}")

    def _save(self, frame: np.ndarray, name: str) -> str | None:
        try:
            folder = self.driver.event_sdk.config_handler.config.capture_dir
        except AttributeError:
            return None
        if not folder:
            return None
        os.makedirs(folder, exist_ok=True)
        return utils.save_screenshot(frame, name, folder)

    def _capture_frame(self) -> np.ndarray:
        if self.http_url:
            return self.take_http_screenshot()
        if self.ip_address is not None:
            try:
                return self._take_tcp_frame()
            except ConnectionError as e:
                internal_logger.warning(f"TCP camera connection lost: {e}. Reconnecting once.")
                return self._take_tcp_frame()
        if self.webcam is None:
            raise RuntimeError("No valid webcam connection.")
        return self.webcam.frame()

    def close(self) -> None:
        """Release the camera or the socket."""
        if getattr(self, "webcam", None) is not None:
            self.webcam.release()
            self.webcam = None
        if getattr(self, "sock", None) is not None:
            self.sock.close()
            self.sock = None

    def __del__(self):
        self.close()

    def locate(self, element, index, *args, **kwargs) -> tuple:
        internal_logger.exception(
            "CameraScreenshot does not support locating elements."
        )
        raise NotImplementedError(
            "CameraScreenshot does not support locating elements."
        )

    def assert_elements(self, elements, timeout=None, rule=None):
        internal_logger.exception(
            "CameraScreenshot does not support asserting elements."
        )
        raise NotImplementedError(
            "CameraScreenshot does not support asserting elements."
        )

    def get_interactive_elements(self, filter_config: Optional[List[str]] = None):
        internal_logger.exception(
            "CameraScreenshot does not support getting interactive elements."
        )
        raise NotImplementedError(
            "CameraScreenshot does not support getting interactive elements."
        )

    def create_tcp_connection(self, ip, port):
        tcp_timeout_seconds = 5
        port = int(port)
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(tcp_timeout_seconds)
            sock.connect((ip, port))
            internal_logger.debug(f"TCP connection established with {ip}:{port}")
            return sock
        except socket.timeout:
            internal_logger.error(f"TCP connection to {ip}:{port} timed out.")
            return None
        except ConnectionRefusedError:
            internal_logger.error(
                f"TCP connection to {ip}:{port} refused. Is the server running?"
            )
            return None
        except socket.error as e:
            internal_logger.error(f"Error creating TCP connection to {ip}:{port}: {e}")
            return None
        except Exception as e:
            internal_logger.error(
                f"An unexpected error occurred during TCP connection setup: {e}"
            )
            return None

    @staticmethod
    def _endpoint_from_env() -> str | None:
        """Return the controller-injected endpoint, or None when none is set.

        The HTTP URL wins over the legacy raw-TCP port.
        """
        env_url = os.environ.get(ENV_SCREENSHOT_URL)
        if env_url:
            return env_url
        tcp_port = os.environ.get(ENV_SCREENSHOT_TCP_PORT)
        if tcp_port:
            return f"{ENV_TCP_FALLBACK_HOST}:{tcp_port}"
        return None

    @staticmethod
    def _endpoint_and_token(capabilities: CapabilitiesConfig) -> tuple[str | None, str | None]:
        """The endpoint and its bearer token; the server's env token goes only to the server's env endpoint."""
        token = capabilities.token.get_secret_value() if capabilities.token else None
        if capabilities.camera_index is None and not capabilities.url:
            return CameraScreenshot._endpoint_from_env(), token or os.environ.get(ENV_SCREENSHOT_TOKEN) or None
        if capabilities.url and not token and os.environ.get(ENV_SCREENSHOT_TOKEN):
            internal_logger.warning(
                f"{ENV_SCREENSHOT_TOKEN} is sent only to {ENV_SCREENSHOT_URL}; for a url in"
                f" capabilities, set capabilities.token (e.g. token: ${{{ENV_SCREENSHOT_TOKEN}}})"
            )
        return capabilities.url, token

    @staticmethod
    def _http_error(status: int, body: bytes) -> CameraScreenshotHttpError:
        try:
            fields = json.loads(body)
        except (ValueError, RecursionError):
            fields = {"message": body.decode("utf-8", "replace")}
        if not isinstance(fields, dict):
            fields = {}
        return CameraScreenshotHttpError(status, _bounded(fields.get("code")), _bounded(fields.get("message")))

    @staticmethod
    def _read_capped(response: requests.Response, limit: int, deadline: float) -> bytes:
        body = bytearray()
        # read1 returns whatever one socket read gives, so a slow drip cannot stretch a read past the deadline.
        while len(body) < limit:
            _remaining(deadline)
            chunk = response.raw.read1(READ_CHUNK_BYTES, decode_content=True)
            if not chunk:
                break
            body += chunk
        return bytes(body[:limit])

    def take_http_screenshot(self) -> np.ndarray:
        """
        Fetch an image from the HTTP screenshot endpoint and decode it.

        Raises:
            CameraScreenshotHttpError: the server answered with a non-200 status.
            RuntimeError: the request failed.
            TimeoutError: the transfer outlasted the capture deadline.
            OpticsError: E0304, the body is too large or not a decodable image.
        """
        headers = {}
        if self._http_token:
            headers["Authorization"] = f"Bearer {self._http_token}"
        deadline = time.monotonic() + CAPTURE_DEADLINE_SECONDS
        try:
            # Redirects are never followed: they would re-send the bearer token.
            with requests.get(
                str(self.http_url),
                headers=headers,
                timeout=HTTP_TIMEOUT_SECONDS,
                allow_redirects=False,
                stream=True,
            ) as response:
                if response.status_code != HTTP_OK:
                    error = self._http_error(
                        response.status_code, self._read_capped(response, HTTP_ERROR_BODY_LIMIT, deadline)
                    )
                    internal_logger.error(str(error))
                    raise error
                body = self._read_capped(response, MAX_ENCODED_BYTES + 1, deadline)
        except (requests.RequestException, urllib3.exceptions.HTTPError) as e:
            internal_logger.error(f"HTTP screenshot request failed: {type(e).__name__}")
            raise RuntimeError(
                f"Camera screenshot request to {self.http_url} failed: {type(e).__name__}"
            ) from e
        return decode_image(body)

    def _take_tcp_frame(self) -> np.ndarray:
        if self.sock is None:
            self.sock = self.create_tcp_connection(ip=self.ip_address, port=self.port)
            if self.sock is None:
                raise ConnectionError(f"Cannot connect to the TCP camera at {self.ip_address}:{self.port}")
        try:
            return self.take_screenshot()
        except Exception:
            # A failed frame leaves unread bytes on the stream, so the next capture needs a new connection.
            self.sock.close()
            self.sock = None
            raise

    def _recv_exact(self, size: int, deadline: float) -> bytes:
        data = bytearray()
        while len(data) < size:
            self.sock.settimeout(_remaining(deadline))
            chunk = self.sock.recv(min(READ_CHUNK_BYTES, size - len(data)))
            if not chunk:
                raise ConnectionError("The TCP camera closed the connection mid-frame.")
            data += chunk
        return bytes(data)

    def take_screenshot(self) -> np.ndarray:
        """Request one frame over the raw-TCP protocol (length header, then the image) and decode it."""
        deadline = time.monotonic() + CAPTURE_DEADLINE_SECONDS
        self.sock.settimeout(_remaining(deadline))
        self.sock.sendall(b"screenshot\n")
        image_length = int.from_bytes(self._recv_exact(self.header_size, deadline), byteorder=self.byte_order)
        check_encoded_length(image_length)
        return decode_image(self._recv_exact(image_length, deadline))
