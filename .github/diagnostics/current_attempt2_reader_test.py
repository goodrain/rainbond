import importlib.util
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import current_attempt2_reader as reader


class SafeCurrentFailureTests(unittest.TestCase):
    def test_public_function_line_is_retained_without_path_or_error_body(self):
        text = 'File "/private-prefix/server_driver.py", line 27, in require\nValueError: forbidden-body-marker'
        value = reader.safe_projection(text)
        self.assertEqual(value['public_source_traceback_sites'], [
            {'file': 'server_driver.py', 'function': 'require', 'line': 27}])
        rendered = str(value)
        self.assertNotIn('private-prefix', rendered)
        self.assertNotIn('forbidden-body-marker', rendered)

    def test_unknown_functions_files_and_out_of_bounds_lines_are_dropped(self):
        for file, line, fn in [('settings.py', 1, '<module>'), ('server_driver.py', 999999, 'require'),
                               ('server_driver.py', 27, 'unknown_private_function')]:
            self.assertEqual(reader.safe_projection(f'File "{file}", line {line}, in {fn}')[
                'public_source_traceback_sites'], [])

    def test_current_identity_is_fixed(self):
        self.assertEqual(reader.reader.RUN, 47873047527)
        self.assertEqual(reader.reader.ATTEMPT, 2)
        self.assertEqual(reader.reader.JOB, 146862119463)

    def test_qualified_public_exception_type_has_no_error_body(self):
        value = reader.safe_projection('relay_transport.RelayFailure: forbidden-body-marker')
        self.assertEqual(value['safe_exception_types'], ['RelayFailure'])
        self.assertNotIn('forbidden-body-marker', str(value))


if __name__ == '__main__':
    unittest.main()
