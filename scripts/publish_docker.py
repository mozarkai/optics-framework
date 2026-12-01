"""Publish the images loaded by the Docker CI workflow."""

import base64
import http.client
import json
import os
import re
import subprocess  # nosec B404
from hashlib import sha256
from urllib.parse import urlencode


UPSTREAM = "mozarkai/optics-framework"
REGISTRY = "ghcr.io"
SERVICES = ("api", "mcp")
BACKEND = "pytesseract"
MANIFEST_TYPES = ", ".join((
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
))


def release_tag(version: str, git_tag: str) -> str:
    if git_tag.removeprefix("v") != version:
        raise ValueError(f"Release tag {git_tag!r} does not match wheel version {version!r}")
    tag = f"{version}-{BACKEND}"
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", tag):
        raise ValueError(f"Wheel version {version!r} cannot be used in a Docker tag")
    return tag


def request_json(host: str, path: str, authorization: str, accept: str = "application/json") -> tuple[int, dict, str]:
    connection = http.client.HTTPSConnection(host, timeout=15)
    try:
        connection.request("GET", path, headers={
            "Accept": accept,
            "Authorization": authorization,
            "User-Agent": "optics-docker-ci",
        })
        with connection.getresponse() as response:
            if response.status not in (200, 404):
                raise RuntimeError(f"{host} returned HTTP {response.status} for {path}")
            body = response.read()
            return response.status, json.loads(body), f"sha256:{sha256(body).hexdigest()}"
    finally:
        connection.close()


def upstream_main(token: str) -> str:
    status, ref, _ = request_json("api.github.com", f"/repos/{UPSTREAM}/git/ref/heads/main", f"Bearer {token}")
    if status != 200:
        raise RuntimeError("Could not resolve upstream main")
    return ref["object"]["sha"]


def manifest_image_ids(package: str, tag: str, actor: str, token: str) -> set[str] | None:
    credentials = base64.b64encode(f"{actor}:{token}".encode()).decode()
    query = urlencode({"service": REGISTRY, "scope": f"repository:{package}:pull"})
    status, auth, _ = request_json(REGISTRY, f"/token?{query}", f"Basic {credentials}")
    registry_token = auth.get("token") if status == 200 else None
    if not registry_token:
        raise RuntimeError(f"Could not obtain registry credentials for {package}")

    status, manifest, digest = request_json(
        REGISTRY, f"/v2/{package}/manifests/{tag}", f"Bearer {registry_token}", MANIFEST_TYPES,
    )
    if status == 404:
        if {error.get("code") for error in manifest.get("errors", [])} == {"MANIFEST_UNKNOWN"}:
            return None
        raise RuntimeError(f"Registry could not confirm whether {package}:{tag} exists")

    # Docker's containerd store uses the top-level manifest or index digest as
    # the image ID. The classic store uses the config digest for a manifest.
    if isinstance(manifest.get("manifests"), list):
        return {digest}
    config_id = manifest.get("config", {}).get("digest", "")
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", config_id):
        raise RuntimeError(f"Registry did not return an image manifest or index for {package}:{tag}")
    return {digest, config_id}


def local_image(service: str) -> str:
    return f"optics-ci/{service}:{BACKEND}"


def publish_image(service: str, tag: str) -> None:
    image = f"{REGISTRY}/mozarkai/optics-{service}:{tag}"
    subprocess.run(["docker", "tag", local_image(service), image], check=True)  # nosec B603 B607
    subprocess.run(["docker", "push", image], check=True)  # nosec B603 B607


def publish_release(tag: str, actor: str, token: str) -> None:
    missing = []
    for service in SERVICES:
        package = f"mozarkai/optics-{service}"
        remote_ids = manifest_image_ids(package, tag, actor, token)
        if remote_ids is None:
            missing.append(service)
            continue
        current_id = subprocess.check_output(  # nosec B603 B607
            ["docker", "image", "inspect", "--format", "{{.Id}}", local_image(service)], text=True,
        ).strip()
        if current_id not in remote_ids:
            raise RuntimeError(f"Refusing to replace {REGISTRY}/{package}:{tag} with a different image")
        print(f"{REGISTRY}/{package}:{tag} already references the verified image", flush=True)

    for service in missing:
        publish_image(service, tag)


def publish_development(sha: str, token: str) -> None:
    if upstream_main(token) != sha:
        print(f"Skipping {sha} because upstream main has moved", flush=True)
        return
    for service in SERVICES:
        publish_image(service, f"sha-{sha}-{BACKEND}")

    if upstream_main(token) != sha:
        print(f"Leaving edge unchanged because upstream main moved during publication of {sha}", flush=True)
        return
    for service in SERVICES:
        publish_image(service, f"edge-{BACKEND}")


def main() -> None:
    event = os.environ["GITHUB_EVENT_NAME"]
    if os.environ["GITHUB_REPOSITORY"] != UPSTREAM or os.environ.get("OPTICS_PUBLISH_IMAGES") != "true":
        raise RuntimeError("Image publishing requires the opt-in on the upstream repository")
    expected_refs = {"push": "refs/heads/main", "release": f"refs/tags/{os.environ.get('RELEASE_TAG', '')}"}
    if event not in expected_refs or os.environ["GITHUB_REF"] != expected_refs[event]:
        raise RuntimeError("Image publishing requires an upstream main push or a published release")

    actor = os.environ["GITHUB_ACTOR"]
    token = os.environ["GITHUB_TOKEN"]
    tag = release_tag(os.environ["WHEEL_VERSION"], os.environ["RELEASE_TAG"]) if event == "release" else None
    subprocess.run(  # nosec B603 B607
        ["docker", "login", REGISTRY, "--username", actor, "--password-stdin"],
        input=token, text=True, check=True,
    )
    if tag is None:
        publish_development(os.environ["GITHUB_SHA"], token)
    else:
        publish_release(tag, actor, token)


if __name__ == "__main__":
    main()
