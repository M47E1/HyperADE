import subprocess
import unittest
from unittest.mock import patch

from hyperade_ops_dx.firewall import probe_firewall


def rule(name="HyperADE", port="Any", action="Allow", enabled="Yes", direction="In", protocol="TCP"):
    return (f"Rule Name: {name}\r\n----------------\r\nEnabled: {enabled}\r\nDirection: {direction}\r\n"
            f"Protocol: {protocol}\r\nLocalPort: {port}\r\nRemotePort: 18089\r\nAction: {action}\r\n\r\n")


class FirewallTests(unittest.TestCase):
    def test_non_windows_never_spawns(self):
        with patch("os.name", "posix"), patch("sys.platform", "linux"), patch("subprocess.run") as run:
            self.assertEqual(probe_firewall(), {"supported": False, "status": "not_applicable", "detail": "", "hint": ""})
            run.assert_not_called()

    def check(self, output, expected, *, ports=(18089, 18090), returncode=0):
        with patch("sys.platform", "win32"), patch("subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess([], returncode, output, "private stderr")
            result = probe_firewall(ports)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], ["netsh", "advfirewall", "firewall", "show", "rule", "name=all"])
        self.assertIs(run.call_args.kwargs["shell"], False)
        self.assertEqual(run.call_args.kwargs["timeout"], 5)
        self.assertEqual(set(result), {"supported", "status", "detail", "hint"})
        self.assertIs(result["supported"], True)
        self.assertEqual(result["status"], expected)
        self.assertTrue(result["detail"] and result["hint"])
        self.assertNotIn("private", str(result))

    def test_enabled_inbound_tcp_by_name_or_local_port_only(self):
        irrelevant = (rule("Other", "1808,18091") + rule(enabled="No") +
                      rule(direction="Out") + rule(protocol="UDP") + rule("NotHyperADE"))
        self.check(irrelevant, "missing")
        self.check("No rules match the specified criteria.", "missing")
        self.check(irrelevant + rule("HyperADE Hub private", action="Block"), "blocked")
        self.check(rule("Other", "80,18090"), "allowed")
        self.check(rule("Other", "19990-20000"), "allowed", ports=(19999,))
        self.check(rule("Other", "18089"), "missing", ports=(19999,))

    def test_localized_and_ambiguous_output(self):
        self.check("规则名称: 测试\n已启用: 是\n方向: 入\n协议: TCP\n本地端口: 18089\n操作: 允许\n", "allowed")
        self.check("规则名称：HyperADE\n已启用：是\n方向：入\n协议：任何\n操作：阻止\n", "blocked")
        for output in ("", "private \ufffd", "Regelname: HyperADE\nAktion: Zulassen", rule(action="Other"),
                       rule() + rule(action="Block"), rule() + "Action: Block\n", "Rule Name: HyperADE\n" + rule("Other")):
            with self.subTest(output=output):
                self.check(output, "unknown")

    def test_failures_are_sanitized_and_never_retry_with_elevation(self):
        self.check(rule("HyperADE private"), "unknown", returncode=1)
        for exc in (OSError("private"), subprocess.TimeoutExpired("private", 5)):
            with patch("sys.platform", "win32"), patch("subprocess.run", side_effect=exc) as run:
                result = probe_firewall()
                self.assertEqual(result["status"], "unknown")
                self.assertNotIn("private", str(result))
                run.assert_called_once()
