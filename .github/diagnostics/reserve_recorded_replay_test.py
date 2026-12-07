import importlib.util
import io
from pathlib import Path
import unittest
import zipfile

spec = importlib.util.spec_from_file_location('replay', Path(__file__).with_name('reserve_recorded_replay.py'))
replay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(replay)


class BoundedActualReceiptTests(unittest.TestCase):
    def archive(self, files):
        out = io.BytesIO()
        with zipfile.ZipFile(out, 'w') as z:
            for name, value in files:
                z.writestr(name, value)
        return out.getvalue()

    def test_only_the_expected_member_is_returned(self):
        raw = self.archive([('raw-plan.json', b'{}'), ('other.json', b'not emitted')])
        self.assertEqual(replay.read_member(raw, 'raw-plan.json'), b'{}')

    def test_duplicate_and_traversing_member_names_are_rejected(self):
        for names in [[('raw-plan.json', b'{}'), ('copy/raw-plan.json', b'{}')], [('../raw-plan.json', b'{}')]]:
            with self.assertRaises(ValueError):
                replay.read_member(self.archive(names), 'raw-plan.json')

    def test_member_count_is_bounded(self):
        files = [('raw-plan.json', b'{}')] + [(str(i), b'') for i in range(20)]
        with self.assertRaises(ValueError):
            replay.read_member(self.archive(files), 'raw-plan.json')

    def test_different_manifest_or_plan_is_not_replayed(self):
        with self.assertRaises(ValueError):
            replay.reconstruct(b'{}', b'{}', {}, Path.cwd())


if __name__ == '__main__':
    unittest.main()
