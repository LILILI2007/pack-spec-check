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

    def test_wasm_combined(self):
        good = b"\0asm\x01\0\0\0"
        self.write((scan.ROOT, {}), ("package/a.wasm", good),
                   ("package/b.wasm", good + b"\x01\x05"), ("package/C.wasm", good))
        args = ["--node-bins"]
        for item in ("a.wasm", "b.wasm", "c.wasm", "other.wasm"):
            args.extend(["--require-wasm", item])
        report = json.loads(self.run_cli(1, *args, "--json"))
        self.assertEqual(report["wasm_checked"], 4)
        self.assertEqual([r["kind"] for r in report["findings"]],
                         ["invalid-or-unsupported-wasm", "wasm-case", "missing-wasm"])
        self.assertIn(b"WebAssembly files: 1", self.run_cli(0, "--require-wasm", "a.wasm"))

    def test_wasm_non_file(self):
        with tarfile.open(self.path, "w:gz") as tar:
            manifest = tarfile.TarInfo(scan.ROOT)
            manifest.size = 2
            tar.addfile(manifest, io.BytesIO(b"{}"))
            link = tarfile.TarInfo("package/link.wasm")
            link.type = tarfile.SYMTYPE
            link.linkname = "target.wasm"
            tar.addfile(link)
        report = scan.inspect_archive(self.path, require_wasm=["link.wasm"])
        self.assertEqual(report["findings"][0]["kind"], "not-regular")

    def test_wasm_paths_and_limits(self):
        for request in (["../a.wasm"], ["./a.wasm"], ["/a.wasm"], ["a\\b.wasm"],
                        ["C:a.wasm"], ["a.js"], ["a.wasm"] * 2, [f"{i}.wasm" for i in range(17)]):
            with self.assertRaises(ValueError):
                scan.wasm_targets(request)
        self.write((scan.ROOT, {}), ("package/a.wasm", b"x"), ("package/b.wasm", b"x"))
        with patch.object(scan, "WASM_LIMIT", 1), self.assertRaises(ValueError):
            scan.inspect_archive(self.path, require_wasm=["a.wasm", "b.wasm"])
        with patch.object(scan.shutil, "which", return_value=None), self.assertRaises(ValueError):
            scan.inspect_archive(self.path, require_wasm=["a.wasm"])
        self.write((scan.ROOT, {}), ("package/a.wasm", b"x"), ("package/a.wasm", b"y"))
        self.run_cli(2, "--require-wasm", "a.wasm")

    def stage(self, *names):
        stage = self.path.parent / "build"
        stage.mkdir()
        for name in names:
            path = stage / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(b"")
        return stage

    def test_staged_routes(self):
        stage = self.stage("blog/[id].js", "{x,y}.vue", "skip.txt")
        self.write((scan.ROOT, {}), ("package/dist/blog/i.js", b""))
        report = json.loads(self.run_cli(1, "--require-tree", stage, "dist", "--suffix",
                                         ".js", "--suffix", ".vue", "--json"))
        self.assertEqual(report["staged_files"], 2)
        self.assertEqual([r["path"] for r in report["findings"]],
                         ["package/dist/blog/[id].js", "package/dist/{x,y}.vue"])

    def test_tree_bytes(self):
        stage = self.stage("a.bin", "b.bin", "c.bin", "missing.bin", "ignored")
        block = b"\xff" * 65536
        (stage / "a.bin").write_bytes(block + b"x")
        (stage / "b.bin").write_bytes(block + b"x")
        self.write((scan.ROOT, {}), ("package/a.bin", block + b"y"),
                   ("package/b.bin", block), ("package/c.bin", b"x"))
        report = json.loads(self.run_cli(1, "--require-tree", stage, ".", "--suffix",
                                         ".bin", "--tree-bytes", "--json"))
        self.assertTrue(report["tree_bytes"])
        self.assertEqual(report["staged_files"], 4)
        self.assertEqual([r["kind"] for r in report["findings"]],
                         ["content-mismatch"] * 3 + ["missing-file"])

    def test_tree_bytes_shared_stream(self):
        items = {"package.json": b'{"bin":{"test":"cli.js"}}',
                 "cli.js": b"#!/usr/bin/env node\n" + b"x" * 100,
                 "empty": b"", "skills/demo/SKILL.md": b"# Test\n" * 100,
                 "test.wasm": b"\0asm\x01\0\0\0"}
        stage = self.stage(*items)
        for name, data in items.items():
            (stage / name).write_bytes(data)
        self.write(*[("package/" + k, v) for k, v in items.items()])
        self.run_cli(0, "--require-tree", stage, ".", "--tree-bytes", "--skill-links",
                     "--node-bins", "--require-wasm", "test.wasm")
        self.run_cli(2, "--tree-bytes")

    def test_unexpected_scope(self):
        stage = self.stage("new.js")
        self.write((scan.ROOT, {}), ("package/dist/old.js", b""),
                   ("package/dist/nested/a.ts", b""), ("package/dist/a.css", b""),
                   ("package/dist2/a.js", b""), ("package/dist/a.JS", b""))
        result = json.loads(self.run_cli(1, "--require-tree", stage, "dist",
                                         "--suffix", ".js", "--suffix", ".ts",
                                         "--no-extra-files", "--json"))
        self.assertEqual(result["unexpected_files"], 2)
        self.assertEqual([(r["kind"], r["path"]) for r in result["findings"]],
                         [("missing-file", "package/dist/new.js"),
                          ("unexpected-file", "package/dist/nested/a.ts"),
                          ("unexpected-file", "package/dist/old.js")])

    def test_unexpected_root(self):
        self.write((scan.ROOT, {}), ("package/.hidden", b""))
        stage = self.stage("package.json")
        self.assertIn(b".hidden", self.run_cli(1, "--require-tree", stage, ".",
                                               "--no-extra-files"))
        self.run_cli(2, "--no-extra-files")

    def test_staged_root(self):
        self.write((scan.ROOT, {}), ("package/a.js", b"edited"))
        self.run_cli(0, "--require-tree", self.stage("a.js"), ".")

    def test_staged_hardlink(self):
        self.link_pack()
        self.assertIn(b"not-regular", self.run_cli(1, "--require-tree", self.stage("index.js"), "."))

    def test_bad_prefix(self):
        self.write((scan.ROOT, {}))
        stage = self.stage("test.js")
        for prefix in ("", "..", "/dist", "dist/../out", "a//b"):
            self.run_cli(2, "--require-tree", stage, prefix)

    def test_empty_stage(self):
        self.write((scan.ROOT, {}))
        self.run_cli(2, "--require-tree", self.stage(), ".")
        self.run_cli(2, "--suffix", ".js")
        self.run_cli(2, "--require-tree", self.path, ".")

    def link_pack(self, name="package/index.js"):
        with tarfile.open(self.path, "w:gz") as tar:
            meta = tarfile.TarInfo(scan.ROOT)
            meta.size = 2
            tar.addfile(meta, io.BytesIO(b"{}"))
            for path, kind in ((name, tarfile.LNKTYPE), ("package/sub/ref", tarfile.SYMTYPE)):
                entry = tarfile.TarInfo(path)
                entry.type = kind
                entry.linkname = "package/alias.js" if kind == tarfile.LNKTYPE else "../alias.js"
                tar.addfile(entry)
            tar.addfile(tarfile.TarInfo("package/alias.js"))

    def test_archive_links(self):
        self.link_pack()
        self.run_cli(0)
        rows = json.loads(self.run_cli(1, "--json", "--archive-links"))
        self.assertEqual(rows["archive_links"], 2)
        self.assertEqual(rows["findings"], [
            dict(field="archive-link", path="package/index.js", target="package/alias.js",
                 kind="hardlink"),
            dict(field="archive-link", path="package/sub/ref", target="../alias.js",
                 kind="symlink")])
        self.assertIn(b"hardlink 'package/index.js'", self.run_cli(1, "--archive-links"))

    def test_duplicate_content_allowed(self):
        self.write((scan.ROOT, {}), ("package/index.js", b"42"), ("package/alias.js", b"42"))
        self.assertEqual(json.loads(self.run_cli(0, "--archive-links", "--json"))["archive_links"], 0)

    def test_archive_link_collision(self):
        self.link_pack("package/alias.js")
        self.run_cli(2, "--archive-links")

    def test_archive_link_manifest(self):
        self.link_pack("package/sub/package.json")
        self.run_cli(2, "--archive-links")

    def previous(self, *pairs):
        self.write(*pairs)
        path = self.path.with_name("prior.tgz")
        self.path.rename(path)
        return path

    def test_baseline_exact_paths(self):
        root = (scan.ROOT, {"name": "example"})
        old = self.previous(root, ("package/[slug].js", b""), ("package/D.js", b""))
        self.write(root, ("package/s.js", b""), ("package/d.js", b""))
        row = json.loads(self.run_cli(1, "--baseline", old, "--json"))
        self.assertEqual(row["baseline_files"], 3)
        self.assertEqual([f["path"] for f in row["findings"]], ["package/D.js", "package/[slug].js"])
        self.assertIn(b"missing-file", self.run_cli(1, "--baseline", old))

    def test_baseline_new_and_edited(self):
        old = self.previous((scan.ROOT, {"name": "a", "version": "1"}), ("package/a", b"one"))
        self.write((scan.ROOT, {"name": "a", "version": "2"}), ("package/a", b"two"),
                   ("package/extra", b""))
        self.run_cli(0, "--baseline", old)

    def test_baseline_regression_to_link(self):
        old = self.previous((scan.ROOT, {"name": "a"}), ("package/a", b"one"))
        with tarfile.open(self.path, "w:gz") as tar:
            raw = b'{"name":"a"}'
            entry = tarfile.TarInfo(scan.ROOT)
            entry.size = len(raw)
            tar.addfile(entry, io.BytesIO(raw))
            link = tarfile.TarInfo("package/a")
            link.type, link.linkname = tarfile.LNKTYPE, scan.ROOT
            tar.addfile(link)
        row = json.loads(self.run_cli(1, "--baseline", old, "--archive-links", "--json"))
        self.assertEqual([f["kind"] for f in row["findings"]], ["became-non-file", "hardlink"])

    def test_baseline_requires_identity(self):
        old = self.previous((scan.ROOT, {"name": "a"}))
        for obj in ({}, {"name": "b"}, {"name": ["a"]}):
            self.write((scan.ROOT, obj))
            self.run_cli(2, "--baseline", old)

    def test_baseline_duplicate_entry(self):
        root = (scan.ROOT, {"name": "a"})
        old = self.previous(root, ("package/a", b""), ("package/a", b""))
        self.write(root)
        self.run_cli(2, "--baseline", old)

    def test_bad_probes(self):
        self.write((scan.ROOT, {"exports": "./main.js"}))
        for query in ("", "pkg", "./", "./../outside", "./a?b", "./*", "./node_modules/pkg"):
            with self.assertRaises(ValueError):
                scan.inspect_archive(self.path, probes=[query])

    def test_missing_exports(self):
        self.write((scan.ROOT, {"main": "index.js"}))
        self.run_cli(2, "--probe-import", ".")

    def test_node_unavailable(self):
        self.write((scan.ROOT, {"exports": "./main.js"}))
        with patch.object(scan.shutil, "which", return_value=None), self.assertRaises(ValueError):
            scan.inspect_archive(self.path, probes=["."])

    def need_node(self):
        node = scan.shutil.which("node")
        if not node or int(subprocess.check_output([node, "-p", "process.versions.node.split('.')[0]"])) < 22:
            self.skipTest("Node 22+ required for live import probes")

    def test_wildcard(self):
        self.need_node()
        self.write((scan.ROOT, {"exports": {"./api/*": "./dist/*.js", "./api/internal": None}}),
                   ("package/dist/Thing.js", b"throw new Error()"))
        result = json.loads(self.run_cli(1, "--probe-import", "./api/thing", "--probe-import",
                                         "./api/Thing", "--probe-import", "./api/internal",
                                         "--probe-import", "./api/other", "--json"))
        self.assertEqual(result["imports_checked"], 4)
        self.assertEqual([row["kind"] for row in result["findings"]],
                         ["import-case", "not-exported", "import-missing"])
        self.assertEqual(result["findings"][0]["alternatives"], ["package/dist/Thing.js"])

    def test_dual_exports(self):
        self.need_node()
        nested = {"import": "./*.mjs", "import!": "./bad", "require": "./*.cjs"}
        self.write((scan.ROOT, {"exports": {"./*": [nested], "./hidden": {"import": "./a.mjs"}}}),
                   ("package/a.mjs", b"throw new Error()"), ("package/A.cjs", b""))
        args = ["--probe-import", "./a", "--probe-require", "./a", "--probe-require",
                "./hidden", "--probe-require", "./b"]
        result = json.loads(self.run_cli(1, *args, "--json"))
        self.assertEqual(result["requires_checked"], 3)
        self.assertEqual(result["imports_checked"], 1)
        self.assertEqual([row["kind"] for row in result["findings"]],
                         ["require-case", "not-exported", "require-missing"])
        self.assertEqual(result["findings"][0]["alternatives"], ["package/A.cjs"])
        self.assertEqual(result["findings"][2]["target"], "package/b.cjs")
        self.run_cli(1, *args)

    def test_require_priority(self):
        self.need_node()
        exports = {"development": "./dev", "import": "./esm", "default": "./ok", "require": "./bad"}
        self.write((scan.ROOT, {"exports": exports}), ("package/ok", b"throw new Error()"))
        args = ["--probe-require", "."]
        self.run_cli(0, *args)
        for name, path in [("development", "dev"), ("import", "esm")]:
            result = json.loads(self.run_cli(1, *args, "--condition", name, "--json"))
            self.assertEqual(result["findings"][0]["target"], "package/" + path)
        self.run_cli(2, "--probe-require", "../escape")

    def test_condition_limits(self):
        self.write((scan.ROOT, {"exports": "./ok.js"}))
        self.run_cli(2, "--condition", "development")
        for names in [["--help"], ["a,b"], ["x" * 65], ["dev"] * 33, [""]]:
            with self.assertRaisesRegex(ValueError, "condition names"):
                scan.inspect_archive(self.path, probes=["."], conditions=names)

    def test_extra_conditions(self):
        self.need_node()
        dev = {"react-server": "./server/*.js", "default": "./dist/*.js"}
        exports = {"./*": {"development": dev, "node": "./dist/*.js"}}
        self.write((scan.ROOT, {"exports": exports}), ("package/dist/b.js", b""),
                   ("package/server/a.js", b""))
        args = ["--probe-import", "./b"]
        self.assertNotIn("conditions", json.loads(self.run_cli(0, *args, "--json")))
        self.run_cli(0, *args, "--condition", "development")
        result = json.loads(self.run_cli(1, *args, "--condition", "react-server",
                                         "--condition", "development", "--json"))
        self.assertEqual(result["conditions"], ["react-server", "development"])
        self.assertEqual(result["findings"][0]["target"], "package/server/b.js")

    def test_conditions(self):
        self.need_node()
        self.write((scan.ROOT, {"exports": {"require": "./a.cjs", "import": "./a.mjs"}}),
                   ("package/a.mjs", b"throw new Error()"))
        self.run_cli(0, "--probe-import", ".")

    def test_invalid_target(self):
        self.need_node()
        self.write((scan.ROOT, {"exports": "../outside"}))
        self.run_cli(2, "--probe-import", ".")

    def test_percent_encoding(self):
        self.need_node()
        self.write((scan.ROOT, {"exports": "./folder/file%20name.js"}),
                   ("package/folder/file name.js", b""))
        self.run_cli(0, "--probe-import", ".")


    def test_skill_reference_depth(self):
        src = 'package/skills/db/references/a.md'
        self.write((scan.ROOT, {}), (src, b'\n[ok](b.md) [wrong](references/b.md)'),
                   ('package/skills/db/references/b.md', b''))
        self.run_cli(0)
        result = json.loads(self.run_cli(1, '--skill-links', '--json'))
        self.assertEqual(result['skill_links_checked'], 2)
        self.assertEqual(result['findings'], [dict(source=src, line=2, target='references/b.md',
                                                   field='skill-link', kind='missing-skill-doc')])

    def test_skill_escapes(self):
        self.write((scan.ROOT, {}), ('package/skills/a/SKILL.md',
                                    b'[x](%2E%2E/../../package/y.md)'), ('package/y.md', b''))
        self.assertIn(b'outside-package', self.run_cli(1, '--skill-links'))

    def test_skill_code_and_remote(self):
        self.write((scan.ROOT, {}), ('package/skills/a/SKILL.md',
                   b'`[x](a.md)` [remote](https://host/m.md) [root](/r.md)\n'
                   b'~~~md\n[x](a.md)\n~~~\n[title](#a.md)\n```\n[x](y.md)\n```'))
        self.assertIn(b'Links: 0', self.run_cli(0, '--skill-links'))

    def test_skill_bin_same_stream(self):
        self.write(('package/docs/a b.md', b'[out](bad.md)'),
                   ('package/skills/a/SKILL.md', b'#!/usr/bin/env node\n[`doc`](../../docs/a%20b.md?q#s)'),
                   (scan.ROOT, {'bin': {'a': 'skills/a/SKILL.md'}}))
        self.assertIn(b'Skill documents: 1 Links: 1', self.run_cli(0, '--skill-links', '--node-bins'))

    def test_skill_invalid(self):
        for content in (b'\xff', b'a' * (scan.MAX_MANIFEST + 1), b'[a](a.md) ' * 20001):
            self.write((scan.ROOT, {}), ('package/skills/a/SKILL.md', content))
            self.run_cli(0)
            self.run_cli(2, '--skill-links')

    def test_skill_no_documents(self):
        self.write((scan.ROOT, {}), ('package/other/SKILL.md', b'[a](b.md)'))
        self.assertIn(b'Skill documents: 0 Links: 0', self.run_cli(0, '--skill-links'))

    def test_node_bins_reverse_order(self):
        self.write(("package/bin/start", b"#!/usr/bin/env node\r\n"),
                   (scan.ROOT, {"bin": {"a": "bin/start", "b": "./bin/start"}}))
        obj = json.loads(self.run_cli(0, "--node-bins", "--json"))
        self.assertEqual(obj["bins_checked"], 2)

    def test_portable_implicit(self):
        self.write(("package/cli", b"#!/usr/bin/env node\r\n"),
                   (scan.ROOT, {"name": "x", "bin": "cli"}))
        obj = json.loads(self.run_cli(1, "--portable-node-bins", "--json"))
        self.assertEqual(obj["bins_checked"], 1)
        self.assertEqual([r["kind"] for r in obj["findings"]], ["crlf-shebang"])

    def test_portable_body_crlf(self):
        self.write((scan.ROOT, {"bin": {"x": "cli"}}),
                   ("package/cli", b"#!/usr/bin/env node\nconsole.log(1)\r\n"))
        self.assertIn(b"Root bins checked: 1", self.run_cli(0, "--portable-node-bins"))

    def test_portable_mixed(self):
        self.write((scan.ROOT, {"bin": {"a": "cli", "b": "absent", "c": "ok"}}),
                   ("package/cli", b"#!/usr/bin/env node\r\n"),
                   ("package/ok", b"#!/usr/bin/env node"))
        obj = scan.inspect_archive(self.path, portable_node_bins=True)
        self.assertEqual(obj["bins_checked"], 3)
        self.assertEqual(sorted(i["kind"] for i in obj["findings"]),
                         ["crlf-shebang", "missing-bin"])

    def test_portable_priority(self):
        self.write((scan.ROOT, {"bin": {"a": "cli"}}),
                   ("package/cli", b"\xef\xbb\xbf#!/usr/bin/env node\r\n"))
        self.assertIn(b"bin-bom", self.run_cli(1, "--portable-node-bins", "--node-bins"))

    def test_node_bins_string(self):
        self.write((scan.ROOT, {"name": "@scope/test", "bin": "./cli.cjs"}))
        self.run_cli(0)
        row, = json.loads(self.run_cli(1, "--node-bins", "--json"))["findings"]
        self.assertEqual((row["command"], row["target"], row["kind"]),
                         ("test", "cli.cjs", "missing-bin"))

    def test_node_bins_bom(self):
        self.write((scan.ROOT, {"bin": {"demo": "x"}}),
                   ("package/x", b"\xef\xbb\xbf#!/usr/bin/env node\n"))
        self.assertIn(b"bin-bom", self.run_cli(1, "--node-bins"))

    def test_node_bins_other(self):
        for data, result in [(b"", "empty-bin"), (b"//hi", "missing-shebang"),
                             (b"\n#!/usr/bin/env node", "missing-shebang"),
                             (b"#!/usr/bin/env nodejs\n", "other-shebang")]:
            self.write((scan.ROOT, {"bin": {"a": "x"}}), ("package/x", data))
            self.assertIn(result.encode(), self.run_cli(1, "--node-bins"))

    def test_node_bins_bad(self):
        for target in ("../x", "/x", "C:/x", "x\\y", "a//b", "", 2):
            self.write((scan.ROOT, {"bin": {"test": target}}))
            self.run_cli(2, "--node-bins")

    def test_node_bins_duplicate(self):
        self.write((scan.ROOT, {"bin": {"run": "cli"}}),
                   ("package/cli", b"#!/usr/bin/env node\n"), ("package/cli", b""))
        self.run_cli(2, "--node-bins")

    def test_node_bins_no_commands(self):
        self.write((scan.ROOT, {}), ("package/lib/package.json", {"bin": {"a": "b"}}))
        self.assertIn(b"Root bins checked: 0", self.run_cli(0, "--nested", "--node-bins"))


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

    def test_missing_registry_bundle(self):
        self.write((scan.ROOT, {"bundleDependencies": ["a", "a"], "dependencies": {"a": "1"}}))
        self.run_cli(0)
        report = json.loads(self.run_cli(1, "--check-bundles", "--json"))
        self.assertEqual(report["bundles_checked"], 1)
        row, = report["findings"]
        self.assertEqual((row["dependency"], row["kind"]), ("a", "missing-bundle"))
        self.assertFalse(row["adjacent_manifest"])

    def test_scoped_bundle(self):
        self.write((scan.ROOT, {"bundledDependencies": ["@demo/a", "@other/a"]}),
                   ("package/node_modules/@demo/a/package.json", {}),
                   ("package/examples/node_modules/@other/a/package.json", {}))
        row, = scan.inspect_archive(self.path, check_bundles=True)["findings"]
        self.assertEqual((row["field"], row["dependency"]), ("bundledDependencies", "@other/a"))

    def test_boolean_expansion(self):
        self.write((scan.ROOT, {"bundleDependencies": True, "dependencies": {"a": "1"},
                                "optionalDependencies": {"b": "1"}, "peerDependencies": {"c": "2"}}),
                   ("package/node_modules/a/package.json", {"bundleDependencies": ["b"]}))
        report = json.loads(self.run_cli(0, "--nested", "--check-bundles", "--json"))
        self.assertEqual(report["bundles_checked"], 1)

    def test_optional_only_not_implicitly_bundled(self):
        self.write((scan.ROOT, {"bundleDependencies": True,
                                "optionalDependencies": {"a": "file:../a"}}),
                   ("package/node_modules/a/package.json", {}))
        report = json.loads(self.run_cli(1, "--check-bundles", "--allow-bundled-files", "--json"))
        self.assertEqual(report["bundles_checked"], 0)
        self.assertFalse(report["findings"][0]["bundle_declared"])

    def test_false_precedence(self):
        self.write((scan.ROOT, {"bundleDependencies": False, "bundledDependencies": ["b"]}))
        self.assertIn(b"Root bundles checked: 0", self.run_cli(0, "--check-bundles"))

    def test_file_bundle_checks(self):
        self.write((scan.ROOT, {"dependencies": {"a": "file:../a", "b": "file:../b"},
                                "bundleDependencies": ["a", "b"]}),
                   ("package/node_modules/a/package.json", {}))
        report = json.loads(self.run_cli(1, "--check-bundles", "--allow-bundled-files", "--json"))
        self.assertEqual(report["allowed"], 1)
        self.assertEqual([r["kind"] for r in report["findings"]], ["file", "missing-bundle"])

    def test_invalid_bundle_name(self):
        for value in (None, {}, 1, "", "@scope/..", "../a", "a/b", "a\\b", "@foo", "a:b"):
            self.write((scan.ROOT, {"bundleDependencies": [value]}))
            with self.assertRaises(ValueError):
                scan.inspect_archive(self.path, check_bundles=True)

    def test_tree_missing(self):
        self.write((scan.ROOT, {"bundleDependencies": ["a", "absent"]}),
                   ("package/node_modules/a/package.json", {"dependencies": {"b": "^1"}}),
                   ("package/node_modules/c/node_modules/b/package.json", {}))
        result = json.loads(self.run_cli(1, "--bundle-tree", "--json"))
        self.assertEqual([(r["kind"], r["dependency"]) for r in result["findings"]],
                         [("missing-bundle", "absent"), ("missing-transitive", "b")])
        self.assertEqual(result["bundle_edges"], 1)

    def test_tree_hoist_and_cycle(self):
        self.write((scan.ROOT, {"bundledDependencies": ["@org/a", "b"]}),
                   ("package/node_modules/@org/a/package.json", {"dependencies": {"b": "*"}}),
                   ("package/node_modules/b/package.json", {"dependencies": {"@org/a": "*"}}))
        result = json.loads(self.run_cli(0, "--bundle-tree", "--json"))
        self.assertEqual((result["bundle_packages"], result["bundle_edges"]), (2, 2))

    def test_tree_nearest(self):
        slot = "package/node_modules/a/node_modules/b/package.json"
        self.write((scan.ROOT, {"bundleDependencies": ["a"]}),
                   ("package/node_modules/a/package.json", {"dependencies": {"b": "*"}}),
                   (slot, {"dependencies": {"inner": "*"}}),
                   ("package/node_modules/b/package.json", {"dependencies": {"outer": "*"}}))
        row, = scan.inspect_archive(self.path, bundle_tree=True)["findings"]
        self.assertEqual((row["manifest"], row["dependency"]), (slot, "inner"))

    def test_tree_optional_and_unreachable(self):
        self.write((scan.ROOT, {"bundleDependencies": ["a"], "dependencies": {"external": "*"}}),
                   ("package/node_modules/a/package.json", {"dependencies": {"b": "*"},
                    "optionalDependencies": {"b": "*"}, "peerDependencies": {"c": "*"}}),
                   ("package/node_modules/x/package.json", {"dependencies": {"local": "file:../y"}}))
        result = json.loads(self.run_cli(0, "--bundle-tree", "--json"))
        self.assertEqual((result["bundle_packages"], result["bundle_edges"]), (1, 0))
        self.assertIn(b"local", self.run_cli(1, "--bundle-tree", "--nested"))

    def test_tree_invalid(self):
        for deps in ([], {"../bad": "*"}, {"b": 1}):
            self.write((scan.ROOT, {"bundleDependencies": ["a"]}),
                       ("package/node_modules/a/package.json", {"dependencies": deps}))
            self.run_cli(0, "--check-bundles")
            self.run_cli(2, "--bundle-tree")

    def test_tree_scope_lookup(self):
        self.write((scan.ROOT, {"bundleDependencies": ["@org/a"]}),
                   ("package/node_modules/@org/a/package.json", {"dependencies": {"b": "*"}}),
                   ("package/node_modules/@org/node_modules/b/package.json", {}))
        self.assertIn(b"Bundle packages: 2", self.run_cli(0, "--bundle-tree"))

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
