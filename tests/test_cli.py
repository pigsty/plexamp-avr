import os
import unittest
from unittest.mock import patch

from plexamp_avr.cli import _configure_logging, main
from plexamp_avr.config import Config


class LoggingConfigurationTests(unittest.TestCase):
    def test_main_passes_poll_interval_to_client(self):
        config = Config(avr_poll_interval_seconds=0, web_enabled=False)
        with patch("sys.argv", ["plexamp-avr"]), patch(
                "plexamp_avr.cli.Config.from_file", return_value=config), patch(
                "plexamp_avr.cli.DenonClient") as client, patch(
                "plexamp_avr.cli.WebhookStore"), patch(
                "plexamp_avr.cli.TagStore"), patch(
                "plexamp_avr.cli.WebhookDispatcher"), patch(
                "plexamp_avr.cli.build_controller"), patch(
                "plexamp_avr.cli._configure_logging"):
            main()
        self.assertEqual(client.call_args.kwargs["poll_interval_seconds"], 0)

    @patch("plexamp_avr.cli.logging.basicConfig")
    def test_defaults_to_info(self, basic_config):
        with patch.dict(os.environ, {}, clear=True):
            _configure_logging(False)

        self.assertEqual(basic_config.call_args.kwargs["level"], "INFO")

    @patch("plexamp_avr.cli.logging.basicConfig")
    def test_uses_log_level_environment_variable(self, basic_config):
        with patch.dict(os.environ, {"LOG_LEVEL": "warning"}):
            _configure_logging(False)

        self.assertEqual(basic_config.call_args.kwargs["level"], "WARNING")

    @patch("plexamp_avr.cli.logging.basicConfig")
    def test_debug_flag_overrides_log_level_environment_variable(self, basic_config):
        with patch.dict(os.environ, {"LOG_LEVEL": "error"}):
            _configure_logging(True)

        self.assertEqual(basic_config.call_args.kwargs["level"], "DEBUG")


if __name__ == "__main__":
    unittest.main()