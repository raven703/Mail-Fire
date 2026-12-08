"""Host-side tests: no Docker daemon or Django required."""
import importlib.util
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "deployment_bundle", str(Path(__file__).resolve().parents[1] / "scripts/deployment_bundle.py"))
bundle = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bundle)


def container(status, code=0, health=None):
    state = {"Status": status, "ExitCode": code}
    if health:
        state["Health"] = {"Status": health}
    return {"Id": "test", "State": state}


class SerialStartupTests(unittest.TestCase):
    def test_serial_order_and_retry(self):
        events = []
        attempts = []
        def run(command):
            name = command[-1]
            events.append(("start", name))
            attempts.append(name)
            if attempts == ["extraction"]:
                raise subprocess.CalledProcessError(1, command)
        with patch.object(bundle, "service_containers", return_value=[container("created", 128)]), \
                patch.object(bundle, "run", side_effect=run), \
                patch.object(bundle, "wait_services", side_effect=lambda p, n: events.append(("wait", n[0]))), \
                patch.object(bundle.time, "sleep") as sleep:
            bundle.start_services(["docker", "compose"], "mice", ["extraction", "llm"])
        self.assertEqual(events, [("start", "extraction"), ("start", "extraction"),
                                  ("wait", "extraction"), ("start", "llm"), ("wait", "llm")])
        sleep.assert_called_once_with(5)

    def test_running_and_completed_services_are_not_restarted(self):
        with patch.object(bundle, "service_containers", side_effect=[
                [container("running", health="starting")], [container("exited")]]), \
                patch.object(bundle, "run") as run, patch.object(bundle, "wait_services") as wait:
            bundle.start_services([], "mice", ["web", "migrate"])
        run.assert_not_called()
        self.assertEqual(wait.call_count, 2)

    def test_migration_start_failure_not_retried(self):
        with patch.object(bundle, "service_containers", return_value=[]), \
                patch.object(bundle, "run", side_effect=subprocess.CalledProcessError(1, [])) as run, \
                patch.object(bundle, "wait_services"), patch.object(bundle.time, "sleep") as sleep:
            with self.assertRaises(ValueError):
                bundle.start_services([], "mice", ["migrate"])
        run.assert_called_once()
        sleep.assert_not_called()

    def test_retries_exhausted(self):
        with patch.object(bundle, "service_containers", return_value=[container("created", 128)]), \
                patch.object(bundle, "run", side_effect=subprocess.CalledProcessError(1, [])) as run, \
                patch.object(bundle, "wait_services") as wait, patch.object(bundle.time, "sleep"):
            with self.assertRaises(ValueError):
                bundle.start_services([], "mice", ["llm"])
        self.assertEqual(run.call_count, 3)
        wait.assert_not_called()


class ProductionBindingTests(unittest.TestCase):
    def test_interactive_all_interfaces(self):
        from argparse import Namespace
        args = Namespace(set=[])
        with patch.object(bundle.sys.stdin, "isatty", return_value=True), \
                patch("builtins.input", side_effect=["0.0.0.0", "0.0.0.0"]):
            bundle.configure_production_bindings(args)
        self.assertEqual(args.set, ["MICE_FRONTEND_HOST=0.0.0.0",
                                    "MICE_SMTP_PUBLISHED_HOST=0.0.0.0"])

    def test_safe_defaults(self):
        from argparse import Namespace
        args = Namespace(set=[])
        with patch.object(bundle.sys.stdin, "isatty", return_value=True), \
                patch("builtins.input", side_effect=["", ""]):
            bundle.configure_production_bindings(args)
        self.assertEqual(args.set, ["MICE_FRONTEND_HOST=127.0.0.1",
                                    "MICE_SMTP_PUBLISHED_HOST=127.0.0.1"])

    def test_noninteractive_overrides(self):
        from argparse import Namespace
        args = Namespace(set=["MICE_FRONTEND_HOST=192.168.1.10"])
        with patch.object(bundle.sys.stdin, "isatty", return_value=False), \
                patch("builtins.input") as prompt:
            bundle.configure_production_bindings(args)
        prompt.assert_not_called()
        self.assertEqual(args.set, ["MICE_FRONTEND_HOST=192.168.1.10"])

    def test_invalid_address(self):
        from argparse import Namespace
        args = Namespace(set=["MICE_FRONTEND_HOST=999.0.0.1"])
        with self.assertRaises(ValueError):
            bundle.configure_production_bindings(args)


if __name__ == "__main__":
    unittest.main()
