"""Optional night-medic.toml config file: precedence and fail-closed parsing."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from night_medic import budget, cli, config, fixer

VALID_CONFIG = """\
[budget]
cap_cny = 12.5
ticket_reserve_cny = 0.25

[agent]
timeout_seconds = 42.5

[loop]
checkpoint_minutes = 15
"""


class ConfigFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        previous = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, previous)
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for name in (
            "NM_BUDGET_CNY",
            "NM_TICKET_RESERVE_CNY",
            "NM_AGENT_TIMEOUT_SECONDS",
            "NM_CHECKPOINT_MINUTES",
        ):
            os.environ.pop(name, None)

    def write_config(self, text):
        (self.root / config.CONFIG_FILENAME).write_text(text, encoding="utf-8")

    def test_defaults_without_config_file(self):
        self.assertEqual(budget.cap_cny(), 28.0)
        self.assertEqual(budget.ticket_reserve_cny(), 0.50)
        self.assertEqual(fixer.agent_timeout_seconds(), 900.0)
        self.assertEqual(cli._checkpoint_seconds(), 3600)

    def test_config_file_sets_all_knobs(self):
        self.write_config(VALID_CONFIG)
        self.assertEqual(budget.cap_cny(), 12.5)
        self.assertEqual(budget.ticket_reserve_cny(), 0.25)
        self.assertEqual(fixer.agent_timeout_seconds(), 42.5)
        self.assertEqual(cli._checkpoint_seconds(), 15 * 60)

    def test_missing_keys_fall_back_to_defaults(self):
        self.write_config("[budget]\ncap_cny = 10.0\n")
        self.assertEqual(budget.cap_cny(), 10.0)
        self.assertEqual(budget.ticket_reserve_cny(), 0.50)
        self.assertEqual(fixer.agent_timeout_seconds(), 900.0)
        self.assertEqual(cli._checkpoint_seconds(), 3600)

    def test_env_overrides_config_file(self):
        self.write_config(VALID_CONFIG)
        env = {
            "NM_BUDGET_CNY": "20.00",
            "NM_TICKET_RESERVE_CNY": "0.40",
            "NM_AGENT_TIMEOUT_SECONDS": "5.5",
            "NM_CHECKPOINT_MINUTES": "0",
        }
        with mock.patch.dict(os.environ, env):
            self.assertEqual(budget.cap_cny(), 20.0)
            self.assertEqual(budget.ticket_reserve_cny(), 0.40)
            self.assertEqual(fixer.agent_timeout_seconds(), 5.5)
            self.assertEqual(cli._checkpoint_seconds(), 0)

    def test_invalid_env_fails_closed_even_with_valid_config(self):
        self.write_config(VALID_CONFIG)
        for name, func in (
            ("NM_BUDGET_CNY", budget.cap_cny),
            ("NM_TICKET_RESERVE_CNY", budget.ticket_reserve_cny),
            ("NM_AGENT_TIMEOUT_SECONDS", fixer.agent_timeout_seconds),
            ("NM_CHECKPOINT_MINUTES", cli._checkpoint_seconds),
        ):
            with mock.patch.dict(os.environ, {name: "lots"}):
                with self.assertRaises(ValueError) as ctx:
                    func()
            self.assertIn(name, str(ctx.exception))
            if func is not fixer.agent_timeout_seconds:
                self.assertIsInstance(ctx.exception.__cause__, ValueError)

    def test_invalid_config_values_fail_closed(self):
        cases = (
            ("[budget]\ncap_cny = 'lots'\n", budget.cap_cny),
            ("[budget]\ncap_cny = -1\n", budget.cap_cny),
            ("[budget]\ncap_cny = 0\n", budget.cap_cny),
            ("[budget]\ncap_cny = nan\n", budget.cap_cny),
            ("[budget]\ncap_cny = inf\n", budget.cap_cny),
            ("[budget]\ncap_cny = true\n", budget.cap_cny),
            ("[budget]\nticket_reserve_cny = 'lots'\n", budget.ticket_reserve_cny),
            ("[budget]\nticket_reserve_cny = 0\n", budget.ticket_reserve_cny),
            ("[agent]\ntimeout_seconds = 'lots'\n", fixer.agent_timeout_seconds),
            ("[agent]\ntimeout_seconds = -1\n", fixer.agent_timeout_seconds),
            ("[agent]\ntimeout_seconds = 0\n", fixer.agent_timeout_seconds),
            ("[loop]\ncheckpoint_minutes = 'lots'\n", cli._checkpoint_seconds),
            ("[loop]\ncheckpoint_minutes = -1\n", cli._checkpoint_seconds),
            ("[loop]\ncheckpoint_minutes = 1.5\n", cli._checkpoint_seconds),
            ("[loop]\ncheckpoint_minutes = true\n", cli._checkpoint_seconds),
        )
        for text, func in cases:
            with self.subTest(text=text):
                self.write_config(text)
                with self.assertRaises(ValueError) as ctx:
                    func()
                self.assertIn(config.CONFIG_FILENAME, str(ctx.exception))

    def test_malformed_toml_fails_closed(self):
        self.write_config("[budget\ncap_cny = 1\n")
        with self.assertRaises(ValueError) as ctx:
            budget.cap_cny()
        self.assertIn(config.CONFIG_FILENAME, str(ctx.exception))

    def test_wrong_section_type_fails_closed(self):
        self.write_config("budget = 5\n")
        with self.assertRaises(ValueError) as ctx:
            budget.cap_cny()
        self.assertIn(config.CONFIG_FILENAME, str(ctx.exception))

    def test_non_table_top_level_fails_closed(self):
        self.write_config(VALID_CONFIG)
        fake_tomllib = mock.Mock(load=mock.Mock(return_value=["not-a-table"]))
        with mock.patch.object(config, "tomllib", fake_tomllib):
            with self.assertRaises(ValueError) as ctx:
                budget.cap_cny()
        self.assertIn(config.CONFIG_FILENAME, str(ctx.exception))
        self.assertIn("top level must be a TOML table", str(ctx.exception))

    def test_without_tomllib_config_is_ignored_gracefully(self):
        self.write_config(VALID_CONFIG)
        with mock.patch.object(config, "tomllib", None):
            self.assertEqual(budget.cap_cny(), 28.0)
            self.assertEqual(budget.ticket_reserve_cny(), 0.50)
            self.assertEqual(fixer.agent_timeout_seconds(), 900.0)
            self.assertEqual(cli._checkpoint_seconds(), 3600)
            with mock.patch.dict(os.environ, {"NM_BUDGET_CNY": "20.00"}):
                self.assertEqual(budget.cap_cny(), 20.0)


if __name__ == "__main__":
    unittest.main()
