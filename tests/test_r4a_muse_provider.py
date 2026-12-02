"""Round 4a Muse tests: "meta" provider alias + contributor opt-in gate.

Fake ``muse`` binaries only -- never the real muse, never the network
beyond localhost.  Plain unittest.TestCase, offline, deterministic,
bounded waits.  Python 3.9 compatible, stdlib only, Windows-safe paths
via pathlib.
"""

import json
import os
import shutil
import tempfile
import unittest
import uuid
from pathlib import Path

from crewforeman_mcp import muse_worker

try:
    from tests import muse_fakes as _muse_fakes
except ImportError:  # tests run as top-level modules
    import muse_fakes as _muse_fakes


def _read_argv_rows(path):
    rows = []
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return rows
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except Exception:
            continue
    return rows


class MuseProviderAliasTest(unittest.TestCase):
    """``meta`` resolves to the Muse vendor."""

    def test_meta_provider_alias_accepted(self):
        self.assertTrue(muse_worker.is_muse_target(provider="meta"))
        self.assertTrue(muse_worker.is_muse_target(provider="Meta"))
        self.assertTrue(muse_worker.is_muse_target(provider=" meta "))

    def test_existing_muse_markers_still_resolve(self):
        self.assertTrue(muse_worker.is_muse_target(provider="muse"))
        self.assertTrue(
            muse_worker.is_muse_target(model="muse-spark-1.3"))
        self.assertTrue(muse_worker.is_muse_target(
            provider="deepseek", model="muse-ember-1.0"))

    def test_meta_is_exact_not_substring(self):
        # "meta" must not leak onto unrelated names.
        self.assertFalse(muse_worker.is_muse_target(provider="metadata"))
        self.assertFalse(muse_worker.is_muse_target(provider="deepseek"))
        self.assertFalse(muse_worker.is_muse_target(provider="mimo"))
        self.assertFalse(muse_worker.is_muse_target(provider=""))
        self.assertFalse(muse_worker.is_muse_target())


class MuseContributorGateTest(unittest.TestCase):
    """``-contributor`` models are refused unless explicitly allowed."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="muse-r4a-test-"))
        self.work = self.tmp / "ws"
        self.work.mkdir(parents=True, exist_ok=True)
        self.fake = self.tmp / "fake-muse"
        self.fake = _muse_fakes.write_fake_muse(self.fake, mode="success")
        self.env = _muse_fakes.base_env(self.tmp, fake_muse=self.fake)
        self._saved = dict(os.environ)
        os.environ.update(self.env)
        os.environ["FAKE_MUSE_MODE"] = ""
        self.cfg = {}

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._saved)
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def _execute(self, **kwargs):
        kwargs.setdefault("muse_bin", str(self.fake))
        return muse_worker.execute(self.cfg, str(self.work),
                                   "Do the thing.", **kwargs)

    def test_contributor_refused_by_default(self):
        result = self._execute(model="muse-spark-1.3-contributor")
        self.assertEqual(result["status"], "error")
        self.assertTrue(result["contributor"])
        self.assertIn("muse_contributor_ok", result["error"])
        self.assertIn("muse-spark-1.3-contributor", result["error"])
        # Refused before launch: nothing ran, no usage was recorded.
        self.assertIsNone(result["transport_session_id"])
        self.assertFalse(result["events"])

    def test_contributor_allowed_per_job(self):
        result = self._execute(model="muse-spark-1.3-contributor",
                               contributor_ok=True)
        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["contributor"])
        self.assertEqual(result["warnings"], [])

    def test_contributor_allowed_via_config(self):
        result = muse_worker.execute(
            {"muse_contributor_ok": True}, str(self.work), "Do it.",
            model="muse-spark-1.2-contributor", muse_bin=str(self.fake))
        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["contributor"])
        self.assertEqual(result["warnings"], [])

    def test_non_contributor_unaffected(self):
        result = self._execute(model="muse-spark-1.3")
        self.assertEqual(result["status"], "ok")
        self.assertFalse(result["contributor"])


class MuseContributorResumeOrderTest(unittest.TestCase):
    """Worker-level: refusal precedes any resume probe (R4a-2 guard).

    A ``-contributor`` model without explicit opt-in is refused before
    the session check or any launch, so even a resumable stopped
    session id never triggers ``muse resume`` or ``muse exec``.  The
    gate stays default-off with unchanged semantics; handler-level
    contributor threading is covered elsewhere.  Passes before AND
    after the resume fix.
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="muse-r4a2-test-"))
        self.work = self.tmp / "ws"
        self.work.mkdir(parents=True, exist_ok=True)
        self.fake = self.tmp / "fake-muse"
        self.fake = _muse_fakes.write_fake_muse(self.fake, mode="success")
        self.env = _muse_fakes.base_env(self.tmp, fake_muse=self.fake)
        self._saved = dict(os.environ)
        os.environ.update(self.env)
        os.environ["FAKE_MUSE_MODE"] = ""
        self.cfg = {}

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._saved)
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def test_contributor_refused_before_resume_probe(self):
        session = uuid.uuid4().hex
        os.environ["FAKE_MUSE_STOPPED_SESSIONS"] = session
        try:
            result = muse_worker.execute(
                self.cfg, str(self.work), "Do the thing.",
                model="muse-spark-1.3-contributor", session_id=session,
                muse_bin=str(self.fake))
        finally:
            os.environ.pop("FAKE_MUSE_STOPPED_SESSIONS", None)
        self.assertEqual(result["status"], "error")
        self.assertTrue(result["contributor"])
        self.assertIn("muse_contributor_ok", result["error"])
        self.assertIsNone(result["transport_session_id"])
        self.assertFalse(result["events"])
        # Refused before launch: neither the resume probe nor exec ran.
        rows = _read_argv_rows(self.env["FAKE_MUSE_ARGV"])
        self.assertFalse(
            any(len(row) > 1 and row[1] == "resume" for row in rows),
            "refused contributor model must not probe resume")
        self.assertFalse(
            any(len(row) > 1 and row[1] == "exec" for row in rows),
            "refused contributor model must not launch exec")


if __name__ == "__main__":
    unittest.main()
