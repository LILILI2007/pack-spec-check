import io
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import pack_spec_check as scan


class Packed(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "sample package.tgz"

    def write(self, *pairs):
        with tarfile.open(self.path, "w:gz") as archive:
            for name, content in pairs:
                data = content if isinstance(content, bytes) else json.dumps(content).encode()
                entry = tarfile.TarInfo(name)
                entry.size = len(data)
                archive.addfile(entry, io.BytesIO(data))

    def run_cli(self, status, *args):
        proc = subprocess.run([sys.executable, "-I", scan.__file__, self.path, *args],
                              capture_output=True)
        self.assertEqual(proc.returncode, status, proc.stderr)
        self.assertNotIn(b"Traceback", proc.stderr)
        return proc.stdout

    def test_clean(self):
        self.write((scan.ROOT, {"dependencies": {"a": "^1", "b": "npm:foo@1",
                    "c": "https://example.org/data.tgz", "d": "org/repo"},
                    "devDependencies": {"dev": "workspace:*"}}))
        self.assertEqual(json.loads(self.run_cli(0, "--json")),
                         dict(manifests=1, checked=4, allowed=0, findings=[]))

    def test_fields(self):
        self.write((scan.ROOT, {"dependencies": {"a": "workspace:^"},
                                "optionalDependencies": {"a": "catalog:default"},
                                "peerDependencies": {"b": "link:../src"}}))
        rows = json.loads(self.run_cli(1, "--json"))["findings"]
        self.assertEqual([r["kind"] for r in rows], ["workspace", "catalog", "link"])

    def test_nested(self):
        self.write((scan.ROOT, {}), ("package/dist/package.json",
                                     {"dependencies": {"x": "workspace:*"}}))
        self.assertEqual(scan.inspect_archive(self.path)["manifests"], 1)
        self.assertIn(b"package/dist/package.json", self.run_cli(1, "--nested"))

    def test_bundle(self):
        self.write((scan.ROOT, {"bundledDependencies": ["@x/a", "b"],
                                "dependencies": {"@x/a": "file:../a", "b": "file:../b"}}),
                   ("package/node_modules/@x/a/package.json", {}))
        rows = scan.inspect_archive(self.path)["findings"]
        self.assertEqual([(r["bundle_declared"], r["adjacent_manifest"]) for r in rows],
                         [(True, True), (True, False)])

    def test_allow(self):
        self.write((scan.ROOT, {"bundleDependencies": ["a", "b", "c", "d"],
                                "dependencies": {"a": "file:../a", "b": "file:../b", "c": "workspace:*"},
                                "peerDependencies": {"d": "file:../d"}}),
                   ("package/node_modules/a/package.json", {}),
                   ("package/node_modules/c/package.json", {}),
                   ("package/node_modules/d/package.json", {}))
        report = json.loads(self.run_cli(1, "--allow-bundled-files", "--json"))
        self.assertEqual(report["allowed"], 1)
        self.assertEqual([r["dependency"] for r in report["findings"]], ["b", "c", "d"])

    def test_truncated(self):
        self.write((scan.ROOT, {}))
        self.path.write_bytes(self.path.read_bytes()[:-5])
        self.run_cli(2)

    def test_boolean_bundle(self):
        self.write((scan.ROOT, {"bundleDependencies": True, "dependencies": {"x": "portal:../x"},
                                "peerDependencies": {"y": "workspace:~"}}))
        self.assertEqual([r["bundle_declared"] for r in scan.inspect_archive(self.path)["findings"]],
                         [True, False])

    def test_paths(self):
        for value in ("./a", "../b", "/dir", "C:\\local", ".\\a", "~/src"):
            self.assertEqual(scan.classify(value), "path")
        self.assertEqual(scan.classify("lib.tgz"), "archive")
        self.assertEqual(scan.classify("patch:abc"), "patch")

    def test_no_raw_value(self):
        self.write((scan.ROOT, {"dependencies": {"x": "file:../sensitive-path.tgz"}}))
        self.assertNotIn(b"sensitive-path", self.run_cli(1, "--json"))
        self.assertNotIn(b"sensitive-path", self.run_cli(1))

    def test_missing(self):
        self.write(("package/sub/package.json", {}))
        self.run_cli(2)

    def test_duplicate(self):
        self.write((scan.ROOT, {}), (scan.ROOT, {}))
        self.run_cli(2)

    def test_bad_json(self):
        for content in (b'{"a":1,"a":2}', b"{", b"\xff", [], {"dependencies": []},
                        {"dependencies": {"a": 3}}, {"bundleDependencies": "x"}):
            self.write((scan.ROOT, content))
            with self.assertRaises(ValueError):
                scan.inspect_archive(self.path)

    def test_size(self):
        self.write((scan.ROOT, {"name": "abc"}))
        with patch.object(scan, "MAX_MANIFEST", 5), self.assertRaises(ValueError):
            scan.inspect_archive(self.path)

    def test_invalid_archive(self):
        self.path.write_bytes(b"bad")
        self.run_cli(2)

    def test_parent(self):
        self.write((scan.ROOT, {}), ("package/../package.json", {}))
        self.run_cli(2)


if __name__ == "__main__":
    unittest.main()
