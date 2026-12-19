"""describe_request formatting and masking; loads the function from main.py, no dependencies needed."""
import ast
from pathlib import Path
import re
import unittest
from urllib.parse import urlsplit, parse_qsl


class DescribeRequestTests(unittest.TestCase):
    def test_method_params_and_masking(self):
        tree = ast.parse(Path(__file__).with_name('main.py').read_text())
        nodes = [n for n in tree.body if (isinstance(n, ast.FunctionDef) and n.name == 'describe_request')
                 or (isinstance(n, ast.Assign) and n.targets[0].id == 'SENSITIVE')]
        ns = dict(re=re, urlsplit=urlsplit, parse_qsl=parse_qsl)
        exec(compile(ast.Module(body=nodes, type_ignores=[]), 'm', 'exec'), ns)

        class R:
            method, url, post_data = 'POST', 'https://h.example/a/b?client_id=x&state=s1', 'username=u&password=p'
        self.assertEqual(ns['describe_request'](R),
                         'POST https://h.example/a/b params: client_id=x&state=***&username=u&password=***')


if __name__ == '__main__':
    unittest.main()
