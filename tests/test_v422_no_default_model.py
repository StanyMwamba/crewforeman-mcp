"""4.2.2: a new crewforeman job needs a chosen model; there is no default."""
import unittest
from unittest import mock

from crewforeman_mcp import config, server


def _cfg(values):
    return config.Config(values, explicit=set(values))


class NoDefaultModelTests(unittest.TestCase):
    def test_refused_without_any_choice(self):
        with self.assertRaises(ValueError) as caught:
            server._require_builder_choice({"prompt": "x"}, _cfg({}))
        self.assertIn("no default model", str(caught.exception))

    def test_job_arguments_choose(self):
        for args in ({"builder_model": "muse-ember-1.1"},
                     {"builder_provider": "muse"},
                     {"workers": [{"provider": "muse"}]}):
            server._require_builder_choice(dict(args, prompt="x"), _cfg({}))

    def test_config_chooses(self):
        server._require_builder_choice({"prompt": "x"}, _cfg({"builder_model": "muse-ember-1.1"}))
        server._require_builder_choice({"prompt": "x"}, _cfg({"builder_provider": "muse"}))
        server._require_builder_choice({"prompt": "x"}, _cfg({"dsh_model": "deepseek-flash"}))

    def test_built_in_dsh_model_alone_is_not_a_choice(self):
        cfg = config.Config({}, explicit=set())
        self.assertTrue(cfg.get("dsh_model"))
        with self.assertRaises(ValueError):
            server._require_builder_choice({"prompt": "x"}, cfg)

    def test_resume_is_allowed(self):
        server._require_builder_choice({"resume_run_id": "20261219-000000-abcdef"}, _cfg({}))

    def test_background_tool_refuses_before_queueing(self):
        with mock.patch.object(server.jobs, "start_job") as start:
            with self.assertRaises(ValueError):
                server.bg_harness({"prompt": "x"}, _cfg({}))
        start.assert_not_called()


class VendorNeutralToolNamesTests(unittest.TestCase):
    def test_unpublished_list_name_still_resolves(self):
        names = {tool["name"] for tool in server.TOOLS}
        self.assertIn("crewforeman_list_runs", names)
        self.assertNotIn("crewforeman_runs", names)
        self.assertEqual(server.LEGACY_TOOL_ALIASES["crewforeman_runs"],
                         "crewforeman_list_runs")


if __name__ == "__main__":
    unittest.main()
