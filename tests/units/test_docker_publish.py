"""Tests for publication decisions that do not require Docker or GHCR."""

import os
import unittest
from hashlib import sha256
from unittest.mock import patch

from scripts import publish_docker as publish


IMAGE_ID = f"sha256:{'a' * 64}"
OTHER_IMAGE_ID = f"sha256:{'b' * 64}"
RELEASE = "1.11.6-pytesseract"


class TestDockerPublish(unittest.TestCase):
    def test_release_tag_accepts_optional_v(self):
        for tag in ("1.11.6", "v1.11.6"):
            with self.subTest(tag=tag):
                self.assertEqual(publish.release_tag("1.11.6", tag), RELEASE)

    def test_release_tag_must_match_wheel_and_be_valid_for_docker(self):
        with self.assertRaisesRegex(ValueError, "does not match wheel version"):
            publish.release_tag("1.11.6", "v1.11.7")
        with self.assertRaisesRegex(ValueError, "cannot be used in a Docker tag"):
            publish.release_tag("1.11.6+local", "v1.11.6+local")

    def test_stale_main_does_not_publish_any_tags(self):
        with patch.object(publish, "upstream_main", return_value="new"), patch.object(publish, "publish_image") as push:
            publish.publish_development("stale", "credential")

        push.assert_not_called()

    def test_main_that_moves_after_commit_tags_leaves_edge_alone(self):
        with patch.object(publish, "upstream_main", side_effect=["old", "new"]), \
             patch.object(publish, "publish_image") as push:
            publish.publish_development("old", "credential")

        self.assertEqual([call.args for call in push.call_args_list], [
            ("api", "sha-old-pytesseract"), ("mcp", "sha-old-pytesseract"),
        ])

    def test_main_publishes_commit_tags_then_updates_edge(self):
        with patch.object(publish, "upstream_main", return_value="current"), patch.object(publish, "publish_image") as push:
            publish.publish_development("current", "credential")

        self.assertEqual([call.args for call in push.call_args_list], [
            ("api", "sha-current-pytesseract"), ("mcp", "sha-current-pytesseract"),
            ("api", "edge-pytesseract"), ("mcp", "edge-pytesseract"),
        ])

    def test_release_checks_both_tags_before_publishing_either(self):
        with patch.object(publish, "manifest_image_ids", side_effect=[None, {OTHER_IMAGE_ID}]), \
             patch.object(publish.subprocess, "check_output", return_value=IMAGE_ID), \
             patch.object(publish, "publish_image") as push:
            with self.assertRaisesRegex(RuntimeError, "Refusing to replace.*optics-mcp"):
                publish.publish_release(RELEASE, "actor", "credential")

        push.assert_not_called()

    def test_release_retry_publishes_only_the_missing_image(self):
        with patch.object(publish, "manifest_image_ids", side_effect=[{IMAGE_ID}, None]), \
             patch.object(publish.subprocess, "check_output", return_value=IMAGE_ID), \
             patch.object(publish, "publish_image") as push:
            publish.publish_release(RELEASE, "actor", "credential")

        push.assert_called_once_with("mcp", RELEASE)

    def test_manifest_lookup_requires_confirmation_that_tag_is_missing(self):
        for status, body, expected in (
            (404, {"errors": [{"code": "MANIFEST_UNKNOWN"}]}, None),
            (200, {"config": {"digest": IMAGE_ID}}, {IMAGE_ID, OTHER_IMAGE_ID}),
        ):
            with self.subTest(status=status), patch.object(publish, "request_json", side_effect=[
                (200, {"token": "credential"}, ""), (status, body, OTHER_IMAGE_ID),
            ]):
                self.assertEqual(publish.manifest_image_ids("mozarkai/optics-api", RELEASE, "actor", "credential"), expected)

        for codes in (["NAME_UNKNOWN"], ["MANIFEST_UNKNOWN", "UNAUTHORIZED"]):
            body = {"errors": [{"code": code} for code in codes]}
            with self.subTest(codes=codes), patch.object(publish, "request_json", side_effect=[
                (200, {"token": "credential"}, ""), (404, body, ""),
            ]), self.assertRaisesRegex(RuntimeError, "could not confirm whether"):
                publish.manifest_image_ids("mozarkai/optics-api", RELEASE, "actor", "credential")

    def test_oci_index_matches_its_top_level_digest(self):
        index = {"manifests": [{"digest": OTHER_IMAGE_ID, "platform": {"architecture": "amd64"}}]}
        with patch.object(publish, "request_json", side_effect=[
            (200, {"token": "credential"}, ""), (200, index, IMAGE_ID),
        ]) as request:
            image_ids = publish.manifest_image_ids("mozarkai/optics-api", RELEASE, "actor", "credential")

        self.assertEqual(image_ids, {IMAGE_ID})
        self.assertIn("application/vnd.oci.image.index.v1+json", request.call_args.args[-1])

    def test_manifest_digest_is_of_the_original_bytes(self):
        manifest = b'{ "schemaVersion": 2,\n "manifests": [] }'
        with patch.object(publish.http.client, "HTTPSConnection") as connection:
            response = connection.return_value.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = manifest
            _, body, digest = publish.request_json(publish.REGISTRY, "/v2/example/manifests/tag", "credential")

        self.assertEqual(body, {"schemaVersion": 2, "manifests": []})
        self.assertEqual(digest, f"sha256:{sha256(manifest).hexdigest()}")

    def test_registry_errors_abort_release_without_publishing(self):
        for status in (401, 403, 429, 503):
            with self.subTest(status=status), patch.object(publish.http.client, "HTTPSConnection") as connection, \
                 patch.object(publish, "publish_image") as push:
                connection.return_value.getresponse.return_value.__enter__.return_value.status = status
                with self.assertRaisesRegex(RuntimeError, f"HTTP {status}"):
                    publish.publish_release(RELEASE, "actor", "credential")
                push.assert_not_called()

    def test_forks_manual_runs_and_disabled_publication_never_log_in(self):
        admin_run = {
            "GITHUB_EVENT_NAME": "push", "GITHUB_REPOSITORY": publish.UPSTREAM,
            "GITHUB_REF": "refs/heads/main", "OPTICS_PUBLISH_IMAGES": "true",
            "GITHUB_ACTOR": "actor", "GITHUB_TOKEN": "credential",
        }
        for change in (
            {"GITHUB_REPOSITORY": "fork/optics-framework"}, {"OPTICS_PUBLISH_IMAGES": "false"},
            {"GITHUB_EVENT_NAME": "workflow_dispatch"}, {"GITHUB_EVENT_NAME": "pull_request"},
            {"GITHUB_REF": "refs/heads/feature"},
        ):
            with self.subTest(change=change), patch.dict(os.environ, admin_run | change, clear=True), \
                 patch.object(publish.subprocess, "run") as docker:
                with self.assertRaisesRegex(RuntimeError, "Image publishing requires"):
                    publish.main()
                docker.assert_not_called()
