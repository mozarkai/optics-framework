"""Read Android device listings for preflight, doctor and interactive discovery."""


def parse_adb_devices(stdout: str) -> list[str] | None:
    """Return ``device``-state serials from ``adb devices``, or None if the header is absent (avoids treating banners/errors as zero devices)."""
    serials: list[str] = []
    in_list = False
    for line in stdout.splitlines():
        stripped = line.strip()
        if stripped.startswith("List of devices attached"):
            in_list = True
            continue
        if in_list and stripped:
            parts = stripped.split()
            if len(parts) >= 2 and parts[1] == "device":
                serials.append(parts[0])
    return serials if in_list else None
