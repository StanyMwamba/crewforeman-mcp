"""W1-B result-header contract (brief J): CrewForeman wording for non-dsh workers.

Standard library only, Python 3.9 compatible. Run from ``repo/`` with::

    python3 -m unittest tests.test_r3_result_headers

Non-dsh workers (mimo, muse, codex, mixed) report
"CrewForeman job <id> ... (worker: <environment>, model: <model>)".
dsh (deepseek/dsh/harness/default) keeps the historical DeepSeek wording.
"""

import re
import tempfile
import unittest
from pathlib import Path

from crewforeman_mcp import server
from crewforeman_mcp.config import load_config
from tests.fakes import base_env

HEADER_RE = re.compile(
    r"^\[CrewForeman job \S+.*\(worker: [^,()]+, model: [^()]+\)\]$")
MIMO_MODEL = "xiaomi/mimo-v2.6-pro"
MUSE_MODEL = "muse-spark-1.3"
CODEX_MODEL = "gpt-5.1-codex"
JOB_TEXT = ("[DeepSeek job abc123 is still running in the background "
            "(building). Check it with deepseek_job_status run_id=abc123.]")
RUN_TEXT = "[DeepSeek Harness run abc123 | 12 s | subagents 4]"
QUEUED_TEXT = ("[DeepSeek job ID abc123 queued at position 0 (P1 new build); "
               "it will start when a slot frees. "
               "Check deepseek_job_status run_id=abc123.]")


class ResultHeaderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        env = base_env(self.root)
        self.cfg = load_config(config_path=self.root / "config.json", env=env)

    def rewrite(self, text, args):
        return server._crewforeman_job_text(text, args, self.cfg)

    def assertHeaderFormat(self, text, job_id="abc123"):
        self.assertTrue(
            text.startswith("[CrewForeman job " + job_id)
            or text.startswith("[CrewForeman job ID " + job_id), text)
        self.assertTrue(text.endswith("]"), text)
        self.assertNotIn("DeepSeek job", text)
        self.assertNotIn("DeepSeek Harness run", text)
        self.assertRegex(text, HEADER_RE)

    def test_mimo_rewrite(self):
        args = {"builder_provider": "mimo", "builder_model": MIMO_MODEL}
        rewritten = self.rewrite(JOB_TEXT, args)
        self.assertHeaderFormat(rewritten)
        self.assertIn("(worker: mimo, model: %s)" % MIMO_MODEL, rewritten)

    def test_muse_rewrite(self):
        args = {"builder_provider": "muse", "builder_model": MUSE_MODEL}
        rewritten = self.rewrite(JOB_TEXT, args)
        self.assertHeaderFormat(rewritten)
        self.assertIn("(worker: muse, model: %s)" % MUSE_MODEL, rewritten)

    def test_codex_rewrite(self):
        args = {"builder_provider": "codex", "builder_model": CODEX_MODEL}
        rewritten = self.rewrite(JOB_TEXT, args)
        self.assertHeaderFormat(rewritten)
        self.assertIn("(worker: codex, model: %s)" % CODEX_MODEL, rewritten)

    def test_dsh_providers_keep_historical_wording(self):
        for provider in ("deepseek", "deepseek-official", "dsh",
                         "harness", ""):
            with self.subTest(provider=provider):
                args = {"builder_provider": provider,
                        "builder_model": "deepseek-flash"}
                self.assertEqual(self.rewrite(JOB_TEXT, args), JOB_TEXT)
                self.assertEqual(self.rewrite(RUN_TEXT, args), RUN_TEXT)
        self.assertEqual(self.rewrite(JOB_TEXT, {}), JOB_TEXT)

    def test_mixed_workers_rewrite(self):
        args = {"workers": [{"provider": "deepseek", "agents": 8},
                            {"provider": "mimo", "agents": 8}],
                "builder_model": "mixed"}
        rewritten = self.rewrite(JOB_TEXT, args)
        self.assertHeaderFormat(rewritten)
        self.assertIn("(worker: deepseek+mimo, model: mixed)", rewritten)

    def test_mixed_muse_codex_sorted(self):
        args = {"workers": [{"provider": "codex", "agents": 2},
                            {"provider": "muse", "agents": 2}],
                "builder_model": "mixed"}
        rewritten = self.rewrite(JOB_TEXT, args)
        self.assertIn("(worker: codex+muse, model: mixed)", rewritten)

    def test_harness_run_header_per_vendor(self):
        cases = (("mimo", MIMO_MODEL, "mimo"),
                 ("muse", MUSE_MODEL, "muse"),
                 ("codex", CODEX_MODEL, "codex"))
        for provider, model, environment in cases:
            with self.subTest(provider=provider):
                rewritten = self.rewrite(
                    RUN_TEXT,
                    {"builder_provider": provider, "builder_model": model})
                self.assertHeaderFormat(rewritten)
                self.assertIn("(worker: %s, model: %s)" % (environment, model),
                              rewritten)

    def test_queued_header_rewrite(self):
        rewritten = self.rewrite(
            QUEUED_TEXT,
            {"builder_provider": "muse", "builder_model": MUSE_MODEL})
        self.assertHeaderFormat(rewritten)
        self.assertIn("CrewForeman job ID abc123", rewritten)

    def test_suffix_sits_inside_brackets(self):
        rewritten = self.rewrite(
            RUN_TEXT, {"builder_provider": "mimo", "builder_model": "m"})
        self.assertEqual(
            rewritten,
            "[CrewForeman job abc123 | 12 s | subagents 4"
            " (worker: mimo, model: m)]")

    def test_rewrite_is_idempotent(self):
        args = {"builder_provider": "muse", "builder_model": "m"}
        once = self.rewrite(JOB_TEXT, args)
        self.assertEqual(self.rewrite(once, args), once)

    def test_passthrough(self):
        args = {"builder_provider": "muse", "builder_model": "m"}
        self.assertIsNone(self.rewrite(None, args))
        self.assertEqual(self.rewrite("[Job abc queued.]", args),
                         "[Job abc queued.]")

    # NOTE (round 3 lead): an earlier revision of this file also ran the
    # wave-1 scratch edit-script (patch_w1-headers.py --check).  That script
    # lives outside the repo, so the test could never pass on a clean
    # checkout; it was removed.  The rewrite behavior it guarded is pinned
    # by every other test in this file.


from crewforeman_mcp import harness, jobs


def _w2_make_run(provider, model, **extra):
    run = {"id": "abc123", "seconds": 12, "subagents": 0,
           "answer": "done", "tools_used": {},
           "builder": {"provider": provider, "model": model},
           "builder_model": model, "model": model,
           "builder_transport": provider}
    run.update(extra)
    return run


def _w2_first_line(text):
    return (text or "").splitlines()[0] if text else ""


class HarnessResultTextRealPathTests(unittest.TestCase):
    """End-to-end: real harness._result_text (the patched harness site)."""

    def assertCrewHeader(self, first, provider, model):
        self.assertTrue(first.startswith("[CrewForeman job abc123"), first)
        self.assertTrue(first.endswith("]"), first)
        self.assertNotIn("DeepSeek job", first)
        self.assertNotIn("DeepSeek Harness run", first)
        self.assertIn("(worker: %s, model: %s)]" % (provider, model),
                      first)

    def test_result_text_mimo(self):
        text = harness._result_text(_w2_make_run("mimo", MIMO_MODEL),
                                    "/srv/out.md")
        self.assertCrewHeader(_w2_first_line(text), "mimo", MIMO_MODEL)

    def test_result_text_muse(self):
        text = harness._result_text(_w2_make_run("muse", MUSE_MODEL),
                                    "/srv/out.md")
        self.assertCrewHeader(_w2_first_line(text), "muse", MUSE_MODEL)

    def test_result_text_codex(self):
        text = harness._result_text(_w2_make_run("codex", CODEX_MODEL),
                                    "/srv/out.md")
        self.assertCrewHeader(_w2_first_line(text), "codex", CODEX_MODEL)

    def test_result_text_dsh_keeps_historical(self):
        for provider in ("dsh", "deepseek", "deepseek-official",
                         "harness", ""):
            with self.subTest(provider=provider):
                text = harness._result_text(
                    _w2_make_run(provider, "deepseek-flash"), "/srv/out.md")
                first = _w2_first_line(text)
                self.assertTrue(first.startswith("[DeepSeek Harness run "),
                                first)
                self.assertNotIn("CrewForeman job", first)
                self.assertNotIn("worker:", first)

    def test_result_text_mixed_workers(self):
        run = _w2_make_run("", "mixed", workers=[
            {"provider": "deepseek", "agents": 8},
            {"provider": "mimo", "agents": 8}], builder_model="mixed")
        first = _w2_first_line(harness._result_text(run, "/srv/out.md"))
        self.assertCrewHeader(first, "deepseek+mimo", "mixed")

    def test_result_text_mixed_muse_codex_sorted(self):
        run = _w2_make_run("", "mixed", workers=[
            {"provider": "codex", "agents": 2},
            {"provider": "muse", "agents": 2}], builder_model="mixed")
        first = _w2_first_line(harness._result_text(run, "/srv/out.md"))
        self.assertCrewHeader(first, "codex+muse", "mixed")

    def test_result_text_unknown_provider_passthrough(self):
        text = harness._result_text(_w2_make_run("zephyr-9", "z"),
                                    "/srv/out.md")
        first = _w2_first_line(text)
        self.assertCrewHeader(first, "zephyr-9", "z")

    def test_rewrite_harness_none_passthrough(self):
        self.assertIsNone(harness._w1_rewrite_harness(None, {}))


ALREADY_ASKED_TEXT = ("[DeepSeek job abc123 already asked: prompt seen. "
                      "It is waiting for its turn.]")
ADMITTING_TEXT = ("[A matching DeepSeek job is being admitted (work abc123); "
                  "retry shortly.]")


class JobsRealHeaderFunctionTests(unittest.TestCase):
    """End-to-end: real jobs._w1_rewrite_start/_w1_rewrite_status."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        env = base_env(self.root)
        self.cfg = load_config(config_path=self.root / "config.json", env=env)

    def assertCrew(self, text, provider, model):
        self.assertIn("CrewForeman job", text)
        self.assertNotIn("DeepSeek job", text)
        self.assertNotIn("DeepSeek Harness run", text)
        self.assertIn("(worker: %s, model: %s)" % (provider, model), text)

    def test_start_all_providers(self):
        cases = (("mimo", MIMO_MODEL), ("muse", MUSE_MODEL),
                 ("codex", CODEX_MODEL))
        texts = (JOB_TEXT, QUEUED_TEXT, RUN_TEXT, ALREADY_ASKED_TEXT,
                 ADMITTING_TEXT)
        for provider, model in cases:
            args = {"builder_provider": provider, "builder_model": model}
            for text in texts:
                with self.subTest(provider=provider, text=text[:24]):
                    self.assertCrew(
                        jobs._w1_rewrite_start(text, args, self.cfg),
                        provider, model)

    def test_start_dsh_keeps_historical(self):
        for provider in ("deepseek", "dsh", "harness", ""):
            args = {"builder_provider": provider,
                    "builder_model": "deepseek-flash"}
            for text in (JOB_TEXT, QUEUED_TEXT, ALREADY_ASKED_TEXT):
                with self.subTest(provider=provider):
                    self.assertEqual(
                        jobs._w1_rewrite_start(text, args, self.cfg), text)

    def test_start_mixed_and_unknown(self):
        mixed = {"workers": [{"provider": "muse", "agents": 2},
                             {"provider": "codex", "agents": 2}],
                 "builder_model": "mixed"}
        self.assertCrew(jobs._w1_rewrite_start(JOB_TEXT, mixed, self.cfg),
                        "codex+muse", "mixed")
        unknown = {"builder_provider": "zephyr-9", "builder_model": "z"}
        self.assertCrew(jobs._w1_rewrite_start(JOB_TEXT, unknown, self.cfg),
                        "zephyr-9", "z")
        mixed_unknown = {
            "workers": [{"provider": "mimo", "agents": 1},
                        {"provider": "zephyr-9", "agents": 1}],
            "builder_model": "mixed"}
        rewritten = jobs._w1_rewrite_start(JOB_TEXT, mixed_unknown, self.cfg)
        self.assertIn("CrewForeman job", rewritten)
        self.assertIn("mimo", rewritten)
        self.assertIn("zephyr-9", rewritten)

    def test_status_rewrite_and_run_id_fallback(self):
        args = {"builder_provider": "codex", "builder_model": CODEX_MODEL}
        self.assertCrew(jobs._w1_rewrite_status(JOB_TEXT, args, self.cfg),
                        "codex", CODEX_MODEL)
        with_run_id = dict(args, run_id="deadbeef1234")
        self.assertCrew(
            jobs._w1_rewrite_status(JOB_TEXT, with_run_id, self.cfg),
            "codex", CODEX_MODEL)
        dsh = {"builder_provider": "dsh", "builder_model": "deepseek-flash"}
        self.assertEqual(jobs._w1_rewrite_status(JOB_TEXT, dsh, self.cfg),
                         JOB_TEXT)
        self.assertIsNone(jobs._w1_rewrite_status(None, args, self.cfg))

    def test_all_jobs_sites_routed_through_rewriters(self):
        jobs_path = Path(harness.__file__).with_name("jobs.py")
        text = jobs_path.read_text(encoding="utf-8")
        calls = (text.count("_w1_rewrite_start(")
                 + text.count("_w1_rewrite_status("))
        self.assertGreaterEqual(calls, 10, calls)  # 8 call sites + 2 defs
        helper_end = text.index("def _w1_rewrite_status")
        helper_end = text.index("\n\n", helper_end)
        body = text[:text.index("def _w1_rewrite_text")] + text[helper_end:]
        sites = body.count("DeepSeek job")
        self.assertEqual(sites, 8, sites)
        idx = 0
        checked = 0
        while True:
            idx = body.find("DeepSeek job", idx)
            if idx < 0:
                break
            window = body[max(0, idx - 400):idx + 400]
            self.assertIn("_w1_rewrite", window)
            checked += 1
            idx += 1
        self.assertEqual(checked, 8, checked)

    def test_harness_site_routed_through_rewriter(self):
        harness_path = Path(harness.__file__)
        text = harness_path.read_text(encoding="utf-8")
        self.assertEqual(text.count("def _w1_rewrite_harness"), 1)
        self.assertIn("return _w1_rewrite_harness(text, run)", text)


if __name__ == "__main__":
    unittest.main()
