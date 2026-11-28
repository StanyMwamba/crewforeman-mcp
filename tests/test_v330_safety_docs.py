"""3.15.1 docs contract: per-OS limits match what the boundary suite is designed to prove."""

from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]


def read(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


class SafetyDocsTest(unittest.TestCase):
    def test_readme_limits_match_boundary_suite(self):
        """Per-OS limits in the docs match what the boundary suite proves."""
        text = read("README.md")
        bullets = [ln for ln in text.splitlines() if ln.startswith("- **")]
        os_bullets = [b for b in bullets
                      if re.search(r"macos|linux|windows", b.lower())]
        if len(os_bullets) >= 3:
            lower = [b.lower() for b in os_bullets]
            body = "\n".join(lower)
            macos = next(b for b in lower if "macos" in b)
            linux = next(b for b in lower if "linux" in b)
            windows = next(b for b in lower if "windows" in b)
            self.assertIn("seatbelt", macos)
            for word in ("landlock", "abi", "degraded", "unsandboxed"):
                self.assertIn(word, linux)
            self.assertIn("write-restricted", windows)
            self.assertRegex(windows, r"no windows boundary is claimed|not claimed|unproven|unverified")
            all_bul = "\n".join(b.lower() for b in bullets)
            self.assertIn("require", all_bul)
        else:
            # Short README delegates per-OS detail to docs/LIMITATIONS.md.
            text = read("docs/LIMITATIONS.md")
            for word in ("macOS", "Linux", "Windows", "Seatbelt", "Landlock",
                         "write-restricted", "UNSANDBOXED", "require",
                         "ABI 1-2", "network"):
                self.assertIn(word, text)

    def test_old_linux_windows_sentence_is_gone(self):
        self.assertNotIn("Linux and Windows rely", read("README.md"))

    def test_readme_stays_short(self):
        # Line budget and README hygiene ("$"/version-in-prose) are asserted in
        # tests/test_v3100b_docs.py (README owner); this file keeps the per-OS
        # boundary contract only.
        text = read("README.md")
        self.assertLessEqual(len(text.splitlines()), 220)

    def test_limitations_has_full_per_os_text(self):
        text = read("docs/LIMITATIONS.md")
        for word in ("macOS", "Linux", "Windows", "Seatbelt", "Landlock",
                     "write-restricted", "UNSANDBOXED", "require",
                     "delete_outside=unverified", "UNC", "ABI 1-2",
                     "network", "Reviewer"):
            self.assertIn(word, text)
        self.assertTrue(re.search(r"## Platform boundaries \(3\.15\.\d+\)", text),
                        "Platform boundaries heading missing")

    def test_limitations_states_mimo_wrapped_and_honest(self):
        text = read("docs/LIMITATIONS.md")
        self.assertIn("Since 3.15.1 the connector wraps `mimo`", text)
        self.assertIn("MIMOCODE_SERVER_PASSWORD", text)
        self.assertIn("127.0.0.1", text)

    def test_install_documents_linux_and_windows(self):
        text = " ".join(read("docs/INSTALL.md").lower().split())
        for word in ("linux", "windows", "landlock", "write-restricted",
                     "kernel 6.2", "standard user", "unc"):
            self.assertIn(word, text)

    def test_install_tp_keys_untested_and_mimo_fallback(self):
        text = read("docs/INSTALL.md")
        self.assertIn("UNTESTED", text)
        self.assertIn("optional fallback", text)
        self.assertIn("mimo providers login", text)

    def test_operations_documents_modes_and_keys(self):
        text = read("docs/OPERATIONS.md")
        for word in ("auto", "off", "require", "UNSANDBOXED", "degraded",
                     "linux_sandbox", "linux_min_abi", "windows_sandbox",
                     "sandbox_extra_writes", "sandbox_probe_ttl",
                     "sandbox_canary", "DEEPSEEK_MCP_LINUX_SANDBOX",
                     "DEEPSEEK_MCP_WINDOWS_SANDBOX",
                     "DEEPSEEK_MCP_SANDBOX_EXTRA_WRITES",
                     "DEEPSEEK_MCP_SANDBOX_PROBE_TTL",
                     "DEEPSEEK_MCP_SANDBOX_CANARY",
                     "dsh_max_concurrent_agents",
                     "DSH_MAX_CONCURRENT_AGENTS",
                     "MIMOCODE_SERVER_PASSWORD"):
            self.assertIn(word, text)

    def test_windows_ci_claim_is_admin_scoped_and_not_pending(self):
        limitations = read("docs/LIMITATIONS.md")
        operations = read("docs/OPERATIONS.md")
        install = read("docs/INSTALL.md")
        self.assertIn("windows-2025", limitations)
        self.assertIn("Administrator", limitations)
        self.assertIn("delete_outside=unverified", limitations)
        for text in (limitations, operations, install):
            self.assertNotIn("Windows CI is PENDING", text)

    def test_clients_call_mimo_key_a_fallback(self):
        text = read("docs/CLIENTS.md")
        self.assertNotIn("optional, only for MiMo Code workers", text)
        self.assertIn("optional fallback", text)
        self.assertIn("mimo providers login", text)

    def test_changelog_has_current_release(self):
        text = read("CHANGELOG.md")
        cur = re.search(r"^## 3\.15\.\d", text, re.M)
        self.assertIsNotNone(cur, "no 3.15.x changelog heading")
        self.assertIn("## 3.14.3", text)
        self.assertIn("## 3.13.1", text)
        self.assertLess(cur.start(), text.index("## 3.14.3"))
        self.assertLess(text.index("## 3.14.3"), text.index("## 3.13.1"))
        self.assertLess(text.index("## 3.13.1"), text.index("## 3.12.2"))
        self.assertIn("windows-2025", text)
        for word in ("Windows", "Linux", "corrupt", "cleanup", "zero"):
            self.assertIn(word, text)


if __name__ == "__main__":
    unittest.main()
