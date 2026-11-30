"""Find a device screen in a camera frame, and tell when it leaves the view or goes dark."""
import cv2
import numpy as np

# Where the convex hull of the lit area runs straight: past rounded corners, across notches.
HULL_SPAN = (0.15, 0.85)
SIDE_SPAN = (0.02, 0.98)
SIDE_SAMPLES = 80
MIN_SIDE_SUPPORT = 0.15
HULL_GATE = 1.5
MAX_RESIDUAL = 1.0
MIN_CONTRAST = 0.08
ASPECT_TOLERANCE = 0.04
COARSE_ASPECT_TOLERANCE = 0.3
MIN_SCREEN_AREA = 0.01
MIN_SOLIDITY = 0.8
# Light the screen throws on a glossy case or the desk grows the lit area past the screen by a few percent.
EDGE_SEARCH = 0.06
FIT_ROUNDS = 5
# An OLED screen's black strip, such as Android's gesture bar, changes with no brightness key, so its edge is found on
# content inside it; that side is placed from the other three and the screen's size, at most this share further out.
MAX_PLACED_SHIFT = 0.12
# A side with no edge depends on the camera's focal length, which for a webcam lies in this range as a share of the
# frame's larger side; it is placed only when it lands within MAX_PLACED_SPREAD of its length across the whole range.
FOCAL_RANGE = (0.5, 2.0)
FOCAL_SAMPLES = 9
MAX_PLACED_SPREAD = 0.02
WORK_SIZE = 960
RING = (1.04, 1.18)
RING_MIN_TEXTURE = 6.0
RING_MIN_MATCH = 0.6
LIT_ABOVE_BLACK = 25
DARK_LEVEL = 50
MIN_LIT_FRACTION = 0.0005
SIDE_NAMES = ("top", "right", "bottom", "left")
GAIN_BINS = 160
GAIN_RANGE = (-1.0, 3.0)
GAIN_MODE_SHARE = 0.05
# A brightness change smaller than about 1.4x is not a screen at another level.
GAIN_MODE_GAP = 13
POINTER_GRID = tuple((x, y) for y in (0.12, 0.5, 0.88) for x in (0.15, 0.5, 0.85))
# Where the pointer waits before and after the grid, away from every grid place.
POINTER_EDGES = ((0.33, 0.31), (0.67, 0.69))
MIN_POINTER_PLACES = 6
POINTER_FIT_PX = 3.0


class ScreenNotFound(ValueError):
    """No screen of the expected shape in the frame; the message says why."""


def _gray(frame: np.ndarray) -> np.ndarray:
    if frame.ndim == 3:
        frame = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    return frame.astype(np.float32)


def brightness_signals(dim: np.ndarray, bright: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Where the screen is, and its edge, from two frames at two screen brightness levels.

    The camera's own gain change is taken out first. The ratio of the frames marks every lit screen pixel whatever it
    shows; the difference keeps the edge where a blurred pixel is half screen, half bezel.
    """
    d, b = _gray(dim), _gray(bright)
    gain, static = _camera_gain(d, b)
    gained = b - gain * d
    kept = gained[static]
    noise = 1.4826 * float(np.median(np.abs(kept - np.median(kept)))) if kept.size > 1000 else 0.0
    lit = cv2.GaussianBlur(gained, (0, 0), 1.5) > max(3.0, 3 * noise)
    if lit.mean() < MIN_LIT_FRACTION:
        raise ScreenNotFound("the screen did not change when the driver pressed the brightness keys")
    region = np.where(lit, np.clip(np.log((b + 1) / (gain * d + 1)), 0, None), 0).astype(np.float32)
    return region, np.clip(gained, 0, None)


def _camera_gain(d: np.ndarray, b: np.ndarray) -> tuple[float, np.ndarray]:
    """The camera's own gain change between the frames, and the pixels whose light did not change.

    A pixel that kept its light changes by the gain alone, and a screen pixel by the gain times the screen's own
    change, so the lowest mode of the ratios is the gain. With one mode only, nothing static is bright enough to
    measure it, and the gain is taken as 1.
    """
    measured = (d > 12) & (b > 12)
    logs = np.log((b + 1) / (d + 1))
    counts, edges = np.histogram(logs[measured], bins=GAIN_BINS, range=GAIN_RANGE)
    mass = np.convolve(counts, np.ones(7), "same")
    peaks = [
        i for i in range(len(mass))
        if mass[i] >= GAIN_MODE_SHARE * measured.sum() and mass[i] == mass[max(0, i - 6): i + 7].max()
    ]
    log_gain = 0.0
    if len(peaks) >= 2 and peaks[-1] - peaks[0] >= GAIN_MODE_GAP:
        log_gain = float((edges[peaks[0]] + edges[peaks[0] + 1]) / 2)
    return float(np.exp(log_gain)), ~measured | (np.abs(logs - log_gain) < 0.1)


def frame_signals(frame: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """A lit screen is brighter than the dark bezel around it."""
    gray = _gray(frame)
    return gray, gray


def find_screen(region: np.ndarray, edge: np.ndarray, aspect: float, dark_side: int | None = None) -> tuple[np.ndarray, str | None]:
    """The screen's corners (top-left, top-right, bottom-right, bottom-left), and the side placed by ``aspect``, its width / height.

    ``dark_side`` is the camera side (0 top, 1 right, 2 bottom, 3 left) of the device's bottom, where an OLED strip may be
    black; ``None`` places no side.
    """
    scale = min(1.0, WORK_SIZE / max(region.shape))
    small = cv2.resize(region, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA) if scale < 1 else region
    quad, hull = _coarse_quad(_normalised(small), aspect)
    lines, dark = _side_lines(_normalised(cv2.GaussianBlur(edge, (0, 0), 1.0)), hull, quad, scale)
    if len(dark) > 1 or (dark and dark_side is None):
        raise dark[0][1]
    if dark:
        dark_side, failure = dark[0]
    else:
        corners = _corners(lines)
        try:
            _check_shape(corners, aspect, region.shape)
            return corners, None
        except ScreenNotFound as exc:
            if dark_side is None:
                raise
            failure = exc
    corners = _place_dark_side(lines, dark_side, quad.mean(axis=0) / scale, aspect, region.shape)
    if corners is None:
        raise failure
    return corners, SIDE_NAMES[dark_side]


def _side_lines(signal: np.ndarray, hull: np.ndarray, quad: np.ndarray, scale: float) -> tuple[list, list[tuple[int, ScreenNotFound]]]:
    """Each side's edge line, ``None`` where no edge was measured, and why each of those was not."""
    lines, dark = [], []
    for side in range(4):
        try:
            lines.append(_edge_line(signal, _hull_line(hull, quad, side) / scale, quad / scale, side, HULL_GATE / scale))
        except ScreenNotFound as exc:
            lines.append(None)
            dark.append((side, exc))
    return lines, dark


def _normalised(signal: np.ndarray) -> np.ndarray:
    top = float(np.percentile(signal, 99.5))
    if top <= 0:
        raise ScreenNotFound("nothing lit in the camera frame")
    return np.clip(signal / top, 0, 1).astype(np.float32)


def _coarse_quad(signal: np.ndarray, aspect: float) -> tuple[np.ndarray, np.ndarray]:
    blurred = cv2.GaussianBlur(signal, (0, 0), 2.0)
    _, mask = cv2.threshold((blurred * 255).astype(np.uint8), 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    size = max(3, int(max(mask.shape) * 0.01) | 1)
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (size, size)))
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    reasons = []
    quads = []
    for contour in contours:
        quad, reason = _screen_candidate(contour, aspect, mask.shape)
        if quad is None:
            reasons.append(reason)
        else:
            quads.append((cv2.contourArea(quad), quad, cv2.convexHull(contour)))
    if not quads:
        found = next((r for r in reasons if r), "no lit area of the screen's shape")
        raise ScreenNotFound(found)
    _, quad, hull = max(quads, key=lambda q: q[0])
    return quad, hull.reshape(-1, 2).astype(np.float32)


def _screen_candidate(contour: np.ndarray, aspect: float, shape: tuple) -> tuple[np.ndarray | None, str | None]:
    area = cv2.contourArea(contour)
    if area < MIN_SCREEN_AREA * shape[0] * shape[1]:
        return None, None
    hull = cv2.convexHull(contour)
    if area / cv2.contourArea(hull) < MIN_SOLIDITY:
        return None, "the lit area is not one rectangle"
    x, y, w, h = cv2.boundingRect(hull)
    if x <= 1 or y <= 1 or x + w >= shape[1] - 1 or y + h >= shape[0] - 1:
        return None, "the screen reaches past the edge of the camera frame"
    quad = _four_corners(hull)
    if quad is None:
        return None, "the lit area has no four clear sides"
    try:
        _check_shape(quad, aspect, shape, COARSE_ASPECT_TOLERANCE)
    except ScreenNotFound as exc:
        return None, str(exc)
    return quad, None


def _four_corners(hull: np.ndarray) -> np.ndarray | None:
    perimeter = cv2.arcLength(hull, True)
    low, high = 0.0, 0.2 * perimeter
    for _ in range(30):
        epsilon = (low + high) / 2
        approx = cv2.approxPolyDP(hull, epsilon, True)
        if len(approx) == 4:
            return _ordered(approx.reshape(4, 2).astype(np.float32))
        if len(approx) > 4:
            low = epsilon
        else:
            high = epsilon
    return None


def _ordered(points: np.ndarray) -> np.ndarray:
    centre = points.mean(axis=0)
    angles = np.arctan2(points[:, 1] - centre[1], points[:, 0] - centre[0])
    points = points[np.argsort(angles)]
    start = int(np.argmin(points.sum(axis=1)))
    return np.roll(points, -start, axis=0)


def _hull_line(hull: np.ndarray, quad: np.ndarray, side: int) -> np.ndarray:
    """The side as (point, unit direction), fitted to the hull, which bridges notches and skips rounded corners."""
    a, b = quad[side], quad[(side + 1) % 4]
    length = float(np.linalg.norm(b - a))
    direction = (b - a) / length
    normal = np.array([direction[1], -direction[0]])
    closed = np.vstack([hull, hull[:1]])
    points = np.vstack([
        start + np.linspace(0, 1, max(2, int(np.linalg.norm(end - start)) + 1))[:, None] * (end - start)
        for start, end in zip(closed[:-1], closed[1:])
    ])
    along = (points - a) @ direction / length
    near = (along > HULL_SPAN[0]) & (along < HULL_SPAN[1]) & (np.abs((points - a) @ normal) < 0.1 * length)
    if near.sum() < 2:
        return np.concatenate([a, direction]).astype(np.float32)
    vx, vy, x0, y0 = cv2.fitLine(points[near].astype(np.float32).reshape(-1, 1, 2), cv2.DIST_L2, 0, 0.01, 0.01).ravel()
    return np.array([x0, y0, vx, vy], np.float32)


def _edge_line(signal: np.ndarray, line: np.ndarray, quad: np.ndarray, side: int, gate: float) -> np.ndarray:
    """The side's edge as (point, unit direction), fitted to sub-pixel crossings of the screen's edge."""
    point, direction = line[:2], line[2:] / np.linalg.norm(line[2:])
    a, b = _project(quad[side], point, direction), _project(quad[(side + 1) % 4], point, direction)
    length = float(np.linalg.norm(b - a))
    if np.dot(b - a, direction) < 0:
        direction = -direction
    inward = np.array([direction[1], -direction[0]], dtype=np.float32)
    if np.dot(quad.mean(axis=0) - a, inward) < 0:
        inward = -inward
    depth = max(6.0, EDGE_SEARCH * length, 2 * gate)
    gate = depth
    for _ in range(FIT_ROUNDS):
        edge = _edge_points(signal, point, direction, inward, length, depth, a)
        # Rounded corners and notches leave the line; only points on it count.
        edge = edge[np.abs((edge - point) @ inward) <= gate]
        if len(edge) < MIN_SIDE_SUPPORT * SIDE_SAMPLES:
            raise ScreenNotFound(
                f"the {SIDE_NAMES[side]} edge of the screen is too dark to measure; show a bright screen"
            )
        vx, vy, x0, y0 = cv2.fitLine(edge.reshape(-1, 1, 2), cv2.DIST_HUBER, 0, 0.01, 0.01).ravel()
        point, fitted = np.array([x0, y0], np.float32), np.array([vx, vy], np.float32)
        direction = fitted if np.dot(fitted, direction) > 0 else -fitted
        turned = np.array([direction[1], -direction[0]], dtype=np.float32)
        inward = turned if np.dot(turned, inward) > 0 else -turned
        depth = max(4.0, depth / 2)
        gate = max(MAX_RESIDUAL, depth / 4)
    straight = np.abs((edge - point) @ np.array([direction[1], -direction[0]])) <= MAX_RESIDUAL
    if straight.sum() < MIN_SIDE_SUPPORT * SIDE_SAMPLES:
        raise ScreenNotFound(f"the {SIDE_NAMES[side]} edge of the screen is not a straight line; show a bright screen")
    return np.concatenate([point, direction])


def _project(corner: np.ndarray, point: np.ndarray, direction: np.ndarray) -> np.ndarray:
    return point + np.dot(corner - point, direction) * direction


def _edge_points(
    signal: np.ndarray, point: np.ndarray, direction: np.ndarray, inward: np.ndarray,
    length: float, depth: float, start: np.ndarray,
) -> np.ndarray:
    along = np.dot(start - point, direction) + np.linspace(*SIDE_SPAN, SIDE_SAMPLES) * length
    base = point + along[:, None] * direction
    offsets = np.arange(-depth, depth + 0.25, 0.25, dtype=np.float32)
    samples = base[:, None, :] + offsets[None, :, None] * inward
    profiles = cv2.remap(
        signal, samples[..., 0].astype(np.float32), samples[..., 1].astype(np.float32),
        cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE,
    )
    quarter = len(offsets) // 4
    outside = np.median(profiles[:, :quarter], axis=1)
    inside = np.median(profiles[:, -quarter:], axis=1)
    contrast = inside - outside
    level = (inside + outside) / 2
    found = []
    for row, line in enumerate(profiles):
        if contrast[row] < MIN_CONTRAST:
            continue
        above = np.nonzero(line >= level[row])[0]
        if not len(above) or above[0] == 0:
            continue
        i = above[0]
        step = line[i] - line[i - 1]
        fraction = (level[row] - line[i - 1]) / step if step > 0 else 0.0
        offset = offsets[i - 1] + fraction * (offsets[i] - offsets[i - 1])
        found.append(base[row] + offset * inward)
    return np.array(found, dtype=np.float32).reshape(-1, 2)


def _intersect(first: np.ndarray, second: np.ndarray) -> np.ndarray:
    p, r = first[:2], first[2:]
    q, s = second[:2], second[2:]
    cross = r[0] * s[1] - r[1] * s[0]
    if abs(cross) < 1e-6:
        raise ScreenNotFound("two sides of the screen are parallel")
    t = ((q[0] - p[0]) * s[1] - (q[1] - p[1]) * s[0]) / cross
    return p + t * r


def _corners(lines: list[np.ndarray]) -> np.ndarray:
    return np.array([_intersect(lines[(i - 1) % 4], lines[i]) for i in range(4)], dtype=np.float32)


def _place_dark_side(lines: list, side: int, centre: np.ndarray, aspect: float, shape: tuple) -> np.ndarray | None:
    """The corners with ``side`` placed by ``aspect``, or ``None``.

    A side measured on content runs through the point where that content edge meets the opposite side, as all three are
    parallel on the device; a side with no edge, through where a camera centred on the frame sees its opposite meet it.
    """
    axis = _axis(lines, side, centre, shape)
    opposite = _homogeneous(lines[(side + 2) % 4], shape)
    if lines[side] is not None:
        return _placed_corners(lines, side, axis, np.cross(_homogeneous(lines[side], shape), opposite), aspect, shape)
    beside = _beside_meet(lines, side, shape)
    placed = [
        _placed_corners(lines, side, axis, np.cross([beside[0], beside[1], (focal * max(shape)) ** 2 * beside[2]], opposite), aspect, shape)
        for focal in np.geomspace(*FOCAL_RANGE, FOCAL_SAMPLES)
    ]
    fitting = [corners for corners in placed if corners is not None]
    if not fitting:
        return None
    length = float(np.linalg.norm(fitting[0][side] - fitting[0][(side + 1) % 4]))
    if len(fitting) < len(placed) or np.ptp(np.stack(fitting), axis=0).max() > MAX_PLACED_SPREAD * length:
        raise ScreenNotFound(
            f"the camera sees the screen at an angle, so its dark {SIDE_NAMES[side]} edge cannot be placed;"
            " point the camera straight at the screen, or set deskew_corners"
        )
    return fitting[len(fitting) // 2]


def _placed_corners(
    lines: list, side: int, axis: np.ndarray, vanishing: np.ndarray, aspect: float, shape: tuple,
) -> np.ndarray | None:
    """The corners with ``side`` through ``vanishing``; a measured side moves only out, as its edge was found on content."""

    def trial(distance: float) -> list:
        return [_through(vanishing, axis[:2] + distance * axis[2:], shape) if i == side else line for i, line in enumerate(lines)]

    distance = _aspect_distance(trial, side, aspect, shape)
    if distance is None or not _moves_out(lines[side], axis, distance):
        return None
    corners = _corners(trial(distance))
    try:
        _check_shape(corners, aspect, shape)
    except ScreenNotFound:
        return None
    return corners


def _aspect_distance(trial, side: int, aspect: float, shape: tuple) -> float | None:
    """How far into the screen's axis ``side`` lies for the corners of ``trial(distance)`` to take ``aspect``."""
    widens = 1 if side % 2 else -1

    def excess(distance: float) -> float:
        return widens * float(np.log(_rectangle_aspect(_corners(trial(distance)), shape) / aspect))

    low, high = 1.0, 2.0 * float(max(shape))
    if excess(low) > 0 or excess(high) < 0:
        return None
    for _ in range(40):
        middle = (low + high) / 2
        low, high = (middle, high) if excess(middle) < 0 else (low, middle)
    return high


def _moves_out(measured: np.ndarray | None, axis: np.ndarray, distance: float) -> bool:
    if measured is None:
        return True
    shift = distance - float(np.dot(_intersect(measured, axis) - axis[:2], axis[2:]))
    return 0 < shift <= MAX_PLACED_SHIFT * distance


def _beside_meet(lines: list, side: int, shape: tuple) -> np.ndarray:
    """Where the two sides beside ``side`` meet (homogeneous, frame-centred)."""
    return np.cross(_homogeneous(lines[(side + 1) % 4], shape), _homogeneous(lines[(side + 3) % 4], shape))


def _axis(lines: list, side: int, centre: np.ndarray, shape: tuple) -> np.ndarray:
    """The line (point, unit direction) from the opposite side's middle into the screen, along which ``side`` is placed."""
    opposite = lines[(side + 2) % 4]
    start = (_intersect(opposite, lines[(side + 1) % 4]) + _intersect(opposite, lines[(side + 3) % 4])) / 2
    beside = _beside_meet(lines, side, shape)
    direction = beside[:2] - (start - _frame_centre(shape)) * beside[2]
    direction = direction / np.linalg.norm(direction)
    if np.dot(direction, centre - start) < 0:
        direction = -direction
    return np.concatenate([start, direction])


def _frame_centre(shape: tuple) -> np.ndarray:
    return np.array([shape[1] / 2, shape[0] / 2])


def _homogeneous(line: np.ndarray, shape: tuple) -> np.ndarray:
    point = line[:2].astype(np.float64) - _frame_centre(shape)
    return np.cross(np.append(point, 1.0), np.append(point + line[2:], 1.0))


def _through(vanishing: np.ndarray, point: np.ndarray, shape: tuple) -> np.ndarray:
    """The line (point, unit direction) through ``point`` and the homogeneous, frame-centred ``vanishing``."""
    direction = vanishing[:2] - (point - _frame_centre(shape)) * vanishing[2]
    return np.concatenate([point, direction / np.linalg.norm(direction)]).astype(np.float32)


def _check_shape(corners: np.ndarray, aspect: float, shape: tuple, tolerance: float = ASPECT_TOLERANCE) -> None:
    if not cv2.isContourConvex(corners.reshape(-1, 1, 2)):
        raise ScreenNotFound("the screen's corners do not form a convex shape")
    height, width = shape[:2]
    if (corners < -1).any() or (corners[:, 0] > width).any() or (corners[:, 1] > height).any():
        raise ScreenNotFound("the screen reaches past the edge of the camera frame")
    found = _rectangle_aspect(corners, shape)
    if abs(np.log(found / aspect)) > np.log(1 + tolerance):
        raise ScreenNotFound(
            f"the screen in the camera is {found:.2f} wide per unit of height, not {aspect:.2f}"
            " (out_width / out_height); check the size, or set rotation"
        )


def _rectangle_aspect(corners: np.ndarray, shape: tuple) -> float:
    """Width / height of the rectangle whose perspective image is ``corners`` (Zhang and He, whiteboard scanning)."""
    centre = _frame_centre(shape)
    m1, m2, m4, m3 = (np.append(c - centre, 1.0) for c in corners.astype(np.float64))
    k2 = np.dot(np.cross(m1, m4), m3) / np.dot(np.cross(m2, m4), m3)
    k3 = np.dot(np.cross(m1, m4), m2) / np.dot(np.cross(m3, m4), m2)
    n2, n3 = k2 * m2 - m1, k3 * m3 - m1
    focal_sq = -(n2[0] * n3[0] + n2[1] * n3[1]) / (n2[2] * n3[2]) if abs(n2[2] * n3[2]) > 1e-12 else 0.0
    if not 0.09 * max(shape) ** 2 < focal_sq < 9 * max(shape) ** 2:
        focal_sq = (0.9 * max(shape)) ** 2
    across = n2[0] ** 2 + n2[1] ** 2 + n2[2] ** 2 * focal_sq
    down = n3[0] ** 2 + n3[1] ** 2 + n3[2] ** 2 * focal_sq
    return float(np.sqrt(across / down))


def pointer_spot(before: np.ndarray, at: np.ndarray, after: np.ndarray) -> np.ndarray:
    """Where the pointer is in ``at``: what changed from both neighbour frames, whose pointer is elsewhere."""
    now = _gray(at)
    change = np.minimum(_spots(now, _gray(before)), _spots(now, _gray(after)))
    _, peak, _, (x, y) = cv2.minMaxLoc(change)
    top, left = max(0, y - 12), max(0, x - 12)
    window = change[top:y + 13, left:x + 13]
    weight = np.clip(window - peak / 2, 0, None)
    if not weight.any():
        return np.array([x, y], np.float32)
    rows, columns = np.mgrid[top:top + window.shape[0], left:left + window.shape[1]]
    return np.array([(columns * weight).sum(), (rows * weight).sum()], np.float32) / weight.sum()


def _spots(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    diff = np.abs(a - b)
    return np.clip(cv2.GaussianBlur(diff, (0, 0), 2) - cv2.GaussianBlur(diff, (0, 0), 15), 0, None)


def pointer_corners(places: np.ndarray, seen: np.ndarray, screen: np.ndarray, aspect: float, shape: tuple) -> np.ndarray:
    """The camera corners of ``screen``, in the pixels the pointer was sent to, from the ``places`` it was seen at."""
    to_camera, fits = cv2.findHomography(places, seen, cv2.RANSAC, POINTER_FIT_PX)
    if to_camera is None or int(fits.sum()) < MIN_POINTER_PLACES:
        found = 0 if fits is None else int(fits.sum())
        raise ScreenNotFound(f"the pointer was seen at only {found} of {len(places)} places on one flat screen")
    corners = cv2.perspectiveTransform(screen.reshape(1, -1, 2).astype(np.float32), to_camera)[0]
    _check_shape(corners, aspect, shape)
    return corners


class ViewGuard:
    """Remembers the area around the screen, which no screen content changes, to tell when the phone or camera moved."""

    def __init__(self, frame: np.ndarray, corners: np.ndarray):
        self._shape = frame.shape[:2]
        self._scale = min(1.0, WORK_SIZE / max(self._shape))
        gray = self._small(frame)
        quad = corners * self._scale
        self._ring = self._ring_mask(gray.shape, quad)
        reference = gray[self._ring]
        self.anchored = reference.size > 200 and float(reference.std()) >= RING_MIN_TEXTURE
        self._reference = reference - reference.mean() if self.anchored else reference

    def _small(self, frame: np.ndarray) -> np.ndarray:
        gray = _gray(frame)
        if self._scale < 1:
            gray = cv2.resize(gray, None, fx=self._scale, fy=self._scale, interpolation=cv2.INTER_AREA)
        return cv2.GaussianBlur(gray, (0, 0), 1.5)

    @staticmethod
    def _ring_mask(shape: tuple, quad: np.ndarray) -> np.ndarray:
        centre = quad.mean(axis=0)
        inner, outer = (np.zeros(shape, np.uint8) for _ in range(2))
        cv2.fillConvexPoly(inner, ((quad - centre) * RING[0] + centre).astype(np.int32), 1)
        cv2.fillConvexPoly(outer, ((quad - centre) * RING[1] + centre).astype(np.int32), 1)
        return (outer > 0) & (inner == 0)

    def moved(self, frame: np.ndarray) -> bool:
        """Whether the frame changed size or the area around the screen no longer looks as it did, when that area has texture."""
        if frame.shape[:2] != self._shape:
            return True
        if not self.anchored:
            return False
        current = self._small(frame)[self._ring]
        current = current - current.mean()
        norm = float(np.linalg.norm(current) * np.linalg.norm(self._reference))
        return norm == 0 or float(current @ self._reference) / norm < RING_MIN_MATCH


def screen_dark(screen: np.ndarray) -> bool:
    """Whether the deskewed screen is black with no lit pixel on it."""
    gray = cv2.GaussianBlur(_gray(screen), (5, 5), 0)
    black = float(np.percentile(gray, 5))
    return black < DARK_LEVEL and float((gray > black + LIT_ABOVE_BLACK).mean()) < MIN_LIT_FRACTION
