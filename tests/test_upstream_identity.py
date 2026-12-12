import unittest
from unittest import mock

from crewforeman_mcp import git_identity as gate


class UpstreamIdentityTests(unittest.TestCase):
    def test_upstream_is_exact_and_exclusive(self):
        url = "https://github.com/StanyMwamba/crewforeman-mcp.git"
        for targets, upstream in (([url], True), ([], False),
                                  ([url + "-fork"], False),
                                  ([url, "https://other.invalid/repo"], False)):
            with mock.patch.object(gate, "_remote_candidates", return_value=targets):
                self.assertEqual(gate._project_remote(".", "origin"), upstream)
                with mock.patch.object(gate, "repo_local_identity", return_value=None):
                    self.assertEqual(gate._repo_identity(".", {}), gate.DEFAULT_IDENTITY)
                with mock.patch.object(gate, "repo_local_identity",
                                       return_value=gate._project_identity()):
                    self.assertEqual(gate._repo_identity(".", {}) == gate.DEFAULT_IDENTITY,
                                     not upstream)

    def test_placeholder_is_blocked_on_upstream(self):
        metadata = dict(sha="a" * 40, message="test")
        for role in ("author", "committer"):
            for field, value in gate.DEFAULT_IDENTITY.items():
                metadata[role + "_" + field] = value
        with mock.patch.object(gate, "_project_remote", return_value=True), \
                mock.patch.object(gate, "_git", return_value=(0, "a"*40, "")), \
                mock.patch.object(gate, "commit_metadata", return_value=[metadata]), \
                mock.patch.object(gate, "scan_content", return_value=[]):
            self.assertFalse(gate.check_push(remote="origin")["ok"])
            for role in ("author", "committer"):
                metadata[role + "_email"] = gate._project_identity()["email"]
            self.assertTrue(gate.check_push(remote="origin")["ok"])
