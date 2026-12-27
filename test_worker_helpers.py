import ast
import json
import os
from pathlib import Path
import re
import unittest
from unittest.mock import patch
from urllib.parse import urlparse


def load_helpers():
    tree = ast.parse(Path(__file__).with_name("main.py").read_text())
    names = {
        "configured_timeout",
        "safe_url",
        "safe_error_message",
        "is_login_url",
    }
    nodes = [
        node for node in tree.body
        if (
            isinstance(node, ast.FunctionDef) and node.name in names
        ) or (
            isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id == "ALLOWED_LOGIN_HOSTS"
                for target in node.targets
            )
        )
    ]
    namespace = {"os": os, "re": re, "urlparse": urlparse}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "main.py", "exec"), namespace)
    return namespace


class WorkerHelperTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.helpers = load_helpers()

    def test_only_known_https_login_hosts_are_allowed(self):
        is_login_url = self.helpers["is_login_url"]
        self.assertTrue(is_login_url("https://idpcvs.peugeot.com/login"))
        self.assertTrue(is_login_url("https://idpcvs.opel.com/login"))
        self.assertFalse(is_login_url("http://idpcvs.peugeot.com/login"))
        self.assertFalse(is_login_url("https://idpcvs.peugeot.com:444/login"))
        self.assertFalse(is_login_url("https://user@idpcvs.peugeot.com/login"))
        self.assertFalse(is_login_url("https://idpcvs.peugeot.com.attacker.example/login"))
        self.assertFalse(is_login_url("https://untrusted.example/login"))

    def test_logged_urls_omit_userinfo_and_query(self):
        safe_url = self.helpers["safe_url"]
        self.assertEqual(
            safe_url("https://user:password@example.com/login?code=secret"),
            "https://example.com/login",
        )
        self.assertEqual(safe_url("mym://callback?code=secret"), "mym://callback")

    def test_logged_exception_urls_omit_oauth_query_values(self):
        message = self.helpers["safe_error_message"](
            RuntimeError("navigation failed at https://example.com/callback?code=secret")
        )
        self.assertNotIn("secret", message)
        self.assertIn("https://example.com/callback", message)

    def test_environment_timeout_is_validated_and_overrides_default(self):
        configured_timeout = self.helpers["configured_timeout"]
        with patch.dict(os.environ, {"TIMEOUT_PAGE": "120000"}):
            self.assertEqual(configured_timeout("TIMEOUT_PAGE", 50000), 120000)
        with patch.dict(os.environ, {"TIMEOUT_PAGE": "invalid"}):
            with self.assertRaisesRegex(ValueError, "integer"):
                configured_timeout("TIMEOUT_PAGE", 50000)
        with patch.dict(os.environ, {"TIMEOUT_PAGE": "0"}):
            with self.assertRaisesRegex(ValueError, "greater than zero"):
                configured_timeout("TIMEOUT_PAGE", 50000)

    def test_manual_brand_data_contains_only_public_oauth_configuration(self):
        brands = json.loads(
            Path(__file__).with_name("manual-brands.json").read_text()
        )
        is_login_url = self.helpers["is_login_url"]
        self.assertEqual(
            set(brands),
            {"MyPeugeot", "MyCitroen", "MyDS", "MyOpel", "MyVauxhall"},
        )
        for brand in brands.values():
            self.assertTrue(is_login_url(brand["oauth_url"]))
            self.assertNotIn("client_secret", json.dumps(brand))
            self.assertTrue(brand["countries"])
            for region in brand["countries"].values():
                self.assertEqual(set(region), {"locale", "client_id"})


if __name__ == "__main__":
    unittest.main()
