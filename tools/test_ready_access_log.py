"""Exercise the actual filter without importing/configuring hub services."""
import ast
import logging
from pathlib import Path
import unittest

tree = ast.parse((Path(__file__).resolve().parents[1] / 'hub/main.py').read_text(encoding='utf-8'))
node = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'ReadinessAccessFilter')
namespace = {'logging': logging}
exec(compile(ast.Module(body=[node], type_ignores=[]), '<actual readiness filter>', 'exec'), namespace)


class ReadinessLogTests(unittest.TestCase):
    def test_internal_readiness_is_quiet_and_other_access_is_visible(self):
        filt = namespace['ReadinessAccessFilter']()
        for address, path, expected in [('127.0.0.1:1234', '/ready', False),
                                        ('127.0.0.1:1234', '/hello', True),
                                        ('192.0.2.1:1234', '/ready', True)]:
            record = logging.LogRecord('uvicorn.access', logging.INFO, '', 0, '%s %s %s %s %s',
                                       (address, 'GET', path, '1.1', 503), None)
            self.assertEqual(filt.filter(record), expected)


if __name__ == '__main__':
    unittest.main()
