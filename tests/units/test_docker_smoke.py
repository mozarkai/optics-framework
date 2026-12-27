"""Regression tests for cleanup of the MCP smoke-check container."""

import subprocess  # nosec B404
import unittest
from unittest.mock import patch

from scripts import smoke_docker


class TestMcpProbe(unittest.TestCase):
    def test_timeout_forces_removal_of_the_named_probe(self):
        timeout = subprocess.TimeoutExpired("docker run", timeout=1)
        removed = subprocess.CompletedProcess("docker rm", returncode=0, stderr="")

        with patch.object(smoke_docker.subprocess, "run", side_effect=[timeout, removed]) as docker:
            with self.assertRaises(subprocess.TimeoutExpired) as error:
                smoke_docker.mcp_probe(8090, timeout=1)

        self.assertIs(error.exception, timeout)
        started = docker.call_args_list[0].args[0]
        container = started[started.index("--name") + 1]
        self.assertEqual(docker.call_args_list[1].args[0], ["docker", "rm", "--force", "--", container])

    def test_success_allows_docker_to_auto_remove_the_probe_first(self):
        finished = subprocess.CompletedProcess("docker run", returncode=0, stderr="")
        already_removed = subprocess.CompletedProcess("docker rm", returncode=1, stderr="No such container")

        with patch.object(smoke_docker.subprocess, "run", side_effect=[finished, already_removed]) as docker:
            smoke_docker.mcp_probe(8090, timeout=1)

        self.assertEqual(docker.call_count, 2)
