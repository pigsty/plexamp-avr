from __future__ import annotations

import argparse
import logging
import os

from .config import Config
from .denon import DenonClient
from .service import build_controller
from .web import WebServer
from .webhooks import TagStore, WebhookDispatcher, WebhookStore


def _configure_logging(debug: bool) -> None:
    level = "DEBUG" if debug else os.getenv("LOG_LEVEL", "info").upper()
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(message)s")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="/etc/plexamp-avr.conf")
    parser.add_argument("--debug", "-d", action="store_true", help="Enable debug logging")
    args = parser.parse_args()
    _configure_logging(args.debug)
    config = Config.from_file(args.config)
    avr = DenonClient(
        config.avr_host, config.avr_port, config.request_timeout_seconds,
        data_dir=config.data_dir,
        max_volume=config.max_volume,
        poll_interval_seconds=config.avr_poll_interval_seconds,
    )
    webhooks = WebhookStore(config.data_dir)
    tags = TagStore(config.data_dir)
    dispatcher = WebhookDispatcher(webhooks, config.request_timeout_seconds, tags)
    dispatcher.start()
    avr.add_listener(dispatcher.handle_snapshot)
    avr.start()
    controller = build_controller(config, avr)
    if config.web_enabled:
        WebServer(
            avr,
            config.web_host,
            config.web_port,
            (*config.avr_inputs, config.avr_input),
            webhooks,
            dict(config.avr_input_aliases),
            dispatcher.handle_command,
            controller,
            webhook_trigger=dispatcher.trigger_manual,
            tags=tags,
            webhook_history=dispatcher.history,
            webhook_trigger_result=dispatcher.trigger_manual,
            webhook_result=dispatcher.result,
        ).start()
    controller.run()

if __name__ == "__main__":
    main()
