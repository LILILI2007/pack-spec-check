"""Find local references and missing bundles in packed npm manifests."""
import argparse
from collections import deque
import gzip
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import json
import re
from urllib.parse import unquote
import sys
import tarfile
import zlib


ROOT = "package/package.json"
FIELDS = ("dependencies", "optionalDependencies", "peerDependencies")
MAX_MANIFEST = 2 ** 20
MAX_TOTAL = 16 * MAX_MANIFEST


def classify(spec):
    value = spec.strip()
    for protocol in ("workspace", "catalog", "link", "portal", "file", "patch"):
        if value.lower().startswith(protocol + ":"):
            return protocol
    if (value in (".", "..", "~") or value.startswith(("./", "../", "~/", "/", "\\", ".\\", "..\\"))
            or re.match(r"^[A-Za-z]:[/\\]", value)):
        return "path"
    if ":" not in value and value.lower().endswith((".tgz", ".tar.gz", ".tar")):
        return "archive"
    return None


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def validate_name(dep):
    if (not isinstance(dep, str) or not re.fullmatch(r"(?:@[^@/\\:\s]+/)?[^@/\\:\s]+", dep)
            or dep.split("/")[-1] in (".", "..")):
        raise ValueError("invalid bundled dependency name")


def check_root_bundles(root, paths, rows):
    field = "bundleDependencies" if "bundleDependencies" in root else "bundledDependencies"
    declared = root.get(field, [])
    if declared is True:
        declared = root.get("dependencies", {}).keys()
    elif declared is False:
        declared = []
    names = set()
    for dep in declared:
        validate_name(dep)
        names.add(dep)
    for dep in sorted(names):
        if f"package/node_modules/{dep}/package.json" not in paths:
            rows.append(dict(manifest=ROOT, field=field, dependency=dep,
                             kind="missing-bundle", bundle_declared=True, adjacent_manifest=False))
    return sorted(names)


def resolve_slot(owner, dep, manifests):
    folder = owner.rsplit("/", 1)[0]
    while True:
        if folder.rsplit("/", 1)[-1] != "node_modules":
            candidate = f"{folder}/node_modules/{dep}/package.json"
            if candidate in manifests:
                return candidate
        if folder == "package":
            return None
        folder = folder.rsplit("/", 1)[0]


def check_tree(names, manifests, rows):
    pending = deque(resolve_slot(ROOT, dep, manifests) for dep in names)
    seen = set()
    edges = 0
    while pending:
        owner = pending.popleft()
        if owner is None or owner in seen:
            continue
        seen.add(owner)
        obj = manifests[owner]
        deps = obj.get("dependencies", {})
        optional = obj.get("optionalDependencies", {})
        if not isinstance(deps, dict) or not isinstance(optional, dict):
            raise ValueError("expected dependency map in " + owner)
        for dep in sorted(deps.keys() - optional.keys()):
            validate_name(dep)
            if not isinstance(deps[dep], str):
                raise ValueError("expected dependency string in " + owner)
            edges += 1
            target = resolve_slot(owner, dep, manifests)
            if target:
                pending.append(target)
            else:
                bundles = obj.get("bundleDependencies", obj.get("bundledDependencies", []))
                declared = bundles is True or (isinstance(bundles, list) and dep in bundles)
                rows.append(dict(manifest=owner, field="dependencies", dependency=dep,
                                 kind="missing-transitive", bundle_declared=declared,
                                 adjacent_manifest=False))
    return len(seen), edges


def bin_issue(header, portable=False):
    if not header:
        return "empty-bin"
    if header.startswith(b"\xef\xbb\xbf"):
        return "bin-bom"
    if not header.startswith(b"#!"):
        return "missing-shebang"
    if not re.match(rb"^#!/usr/bin/env node(?:\r?\n|\Z)", header):
        return "other-shebang"
    if portable and header.startswith(b"#!/usr/bin/env node\r\n"):
        return "crlf-shebang"
    return None


def check_bins(obj, issues, rows):
    commands = obj.get("bin", {})
    if isinstance(commands, str):
        name = obj.get("name")
        validate_name(name)
        commands = {name.split("/")[-1]: commands}
    if not isinstance(commands, dict):
        raise ValueError("invalid bin declaration")
    for command, path in sorted(commands.items()):
        if not command or not isinstance(path, str):
            raise ValueError("invalid bin entry")
        path = path[2:] if path.startswith("./") else path
        if any(p in ("", ".", "..") for p in path.split("/")) or re.search(r"[\\:\x00]", path):
            raise ValueError("noncanonical bin target")
        issue = issues.get("package/" + path, "missing-bin")
        if issue:
            rows.append(dict(manifest=ROOT, field="bin", command=command,
                             target=path, kind=issue))
    return len(commands)


LINK = re.compile(r"(?<!\\)\[[^\[\]\n]*\]\(([^()\s<>]+)\)")


def iter_skill_links(text):
    fence = None
    for number, line in enumerate(text.splitlines(), 1):
        stripped = line.lstrip()
        if fence:
            tail = stripped.rstrip()
            if tail.startswith(fence) and not tail.strip(fence[0]):
                fence = None
            continue
        opening = re.match(r"`{3,}|~{3,}", stripped)
        if opening:
            fence = opening.group()
            continue
        # Preserve brackets around labels containing inline code.
        visible = re.sub(r"`+[^`]*`+", "_", line)
        for match in LINK.finditer(visible):
            target = re.split(r"[?#]", match[1], 1)[0]
            if target.startswith("/") or re.match(r"^[a-zA-Z][a-zA-Z0-9+.\-]*:", target):
                continue
            path = unquote(target, errors="strict")
            if path.lower().endswith(".md") and "\\" not in path:
                yield number, path


def check_skills(docs, files, rows):
    checked = 0
    for source, text in sorted(docs.items()):
        for number, path in iter_skill_links(text):
            checked += 1
            if checked > 20000:
                raise ValueError("skill link limit exceeded")
            parts = source.split("/")[:-1]
            for part in path.split("/"):
                if part == "..":
                    if len(parts) == 1:
                        kind = "outside-package"
                        break
                    parts.pop()
                elif part not in ("", "."):
                    parts.append(part)
            else:
                if files.get("/".join(parts)):
                    continue
                kind = "missing-skill-doc"
            rows.append(dict(source=source, line=number, field="skill-link",
                             target=path, kind=kind))
    return checked


RESOLVE = r"""
import {readFileSync} from 'node:fs'
import {fileURLToPath} from 'node:url'
import {relative, sep} from 'node:path'
if (Number(process.versions.node.split('.')[0]) < 22) process.exit(2)
const queries = JSON.parse(readFileSync(0, 'utf8'))
const output = queries.map(query => {
  try {
    const url = import.meta.resolve('packed-probe' + query.slice(1))
    const path = relative(process.cwd(), fileURLToPath(url))
    if (!path || path.startsWith('..' + sep)) process.exit(2)
    return path.split(sep).join('/')
  } catch (err) {
    if (err.code === 'ERR_PACKAGE_PATH_NOT_EXPORTED') return null
    process.exit(2)
  }
})
console.log(JSON.stringify(output))
"""


def mask_import(value):
    """Keep export order and object shape, using a condition our CLI cannot enable."""
    if isinstance(value, list):
        return [mask_import(item) for item in value]
    if not isinstance(value, dict):
        return value
    inactive = "import!"
    while inactive in value:
        inactive += "!"
    return {inactive if key == "import" else key: mask_import(item)
            for key, item in value.items()}


def check_imports(obj, files, rows, requests, conditions=(), field="import"):
    exports = obj.get("exports")
    if not isinstance(exports, (dict, list, str)) or len(requests) > 256:
        raise ValueError("expected root exports and up to 256 probes per mode")
    for query in requests:
        if query != "." and (not re.fullmatch(r"\./[A-Za-z0-9_@./+-]+", query)
                             or any(p.lower() in ("", ".", "..", "node_modules")
                                    for p in query[2:].split("/"))):
            raise ValueError("expected . or a literal ./subpath")
    node = shutil.which("node")
    if not node:
        raise ValueError(f"--probe-{field} needs Node.js 22+")
    with tempfile.TemporaryDirectory() as folder:
        if field == "require":
            if "import" not in conditions:
                exports = mask_import(exports)
            conditions = [*conditions, "require"]
        manifest = dict(name="packed-probe", exports=exports)
        Path(folder, "package.json").write_text(json.dumps(manifest), encoding="ascii")
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("NODE_")}
        flags = ["--conditions=" + name for name in conditions]
        result = subprocess.run([node, *flags, "--input-type=module", "-e", RESOLVE], cwd=folder,
                                input=json.dumps(requests).encode(), env=env,
                                capture_output=True, timeout=15)
        if result.returncode:
            raise ValueError("cannot resolve exports with Node.js 22+")
        targets = json.loads(result.stdout.decode("utf-8"))
    folded = {}
    for path, regular in files.items():
        if regular:
            folded.setdefault(path.casefold(), []).append(path)
    for query, target in zip(requests, targets):
        path = "package/" + target if target is not None else None
        if files.get(path):
            continue
        alternatives = sorted(folded.get(path.casefold(), [])) if path else []
        kind = "not-exported" if path is None else field + ("-case" if alternatives else "-missing")
        rows.append(dict(field=field, request=query, target=path, kind=kind,
                         alternatives=alternatives))



WASM_LIMIT = 64 * 1024 ** 2
VALIDATE_WASM = """
const bytes = require('node:fs').readFileSync(0);
process.stdout.write(WebAssembly.validate(bytes) ? 'valid' : 'invalid');
"""


def wasm_targets(requests):
    targets = {}
    for value in requests:
        path = "package/" + value
        if (not value.lower().endswith(".wasm") or "\\" in value or ":" in value
                or "\0" in value or any(p in ("", ".", "..") for p in value.split("/"))
                or path in targets or len(targets) >= 16):
            raise ValueError("expected up to 16 unique package-relative .wasm paths")
        targets[path] = None
    return targets


def check_wasm(targets, files, rows):
    node = shutil.which("node")
    if not node:
        raise ValueError("--require-wasm needs Node.js with WebAssembly support")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("NODE_")}
    folded = {name.casefold() for name, regular in files.items() if regular}
    for path, raw in targets.items():
        if raw is None:
            kind = "not-regular" if path in files else (
                "wasm-case" if path.casefold() in folded else "missing-wasm")
        else:
            result = subprocess.run([node, "--input-type=commonjs", "-e", VALIDATE_WASM],
                                    input=raw, env=env, capture_output=True, timeout=15)
            if result.returncode or result.stdout not in (b"valid", b"invalid"):
                raise ValueError("cannot validate WebAssembly with Node.js")
            if result.stdout == b"valid":
                continue
            kind = "invalid-or-unsupported-wasm"
        rows.append(dict(field="wasm", kind=kind, path=path))


def compare_member(tar, member, local, changed, keep):
    # The tar stream cannot rewind. Retain only what other checks need.
    if member.name.endswith("/package.json") and member.size > MAX_MANIFEST:
        raise ValueError("manifest limit exceeded")
    saved = bytearray()
    with tar.extractfile(member) as stream, local.open("rb") as source:
        while True:
            block = stream.read(65536)
            if block != source.read(65536):
                changed.add(member.name)
            if not block:
                break
            if keep:
                saved.extend(block)
            elif not saved:
                saved.extend(block[:64])
    return bytes(saved)


def read_archive(filename, *, nested=False, bundle_tree=False, node_bins=False, wasm=None,
                 comparison=None,
                 skill_links=False, archive_links=False, inventory=False, portable_node_bins=False):
    links = []
    files = {}
    docs = {}
    doc_bytes = 0
    wasm_bytes = 0
    issues = {}
    manifests = {}
    paths = set()
    total = 0
    with gzip.open(filename, "rb") as data, tarfile.open(fileobj=data, mode="r|") as tar:
        for count, member in enumerate(tar, 1):
            if count > 100000 or member.offset_data + member.size > 512 * 1024 ** 2:
                raise ValueError("archive limit exceeded")
            name = member.name
            is_doc = skill_links and re.fullmatch(r"package/skills/[^/]+/.+\.[mM][dD]", name)
            if archive_links and (member.islnk() or member.issym()):
                links.append(dict(field="archive-link", path=name, target=member.linkname,
                                  kind="hardlink" if member.islnk() else "symlink"))
            if skill_links or inventory or archive_links or wasm:
                if name in files:
                    raise ValueError("duplicate archive path")
                files[name] = member.isfile()
            if wasm and name in wasm and member.isfile():
                wasm_bytes += member.size
                if wasm_bytes > WASM_LIMIT:
                    raise ValueError("selected WebAssembly files exceed 64 MiB")
            if is_doc:
                doc_bytes += member.size
                if not member.isfile() or member.size > MAX_MANIFEST or doc_bytes > MAX_TOTAL:
                    raise ValueError("invalid or oversized skill document")
            selected_wasm = bool(wasm and name in wasm and member.isfile())
            cached = None
            if comparison and member.isfile() and name in comparison[0]:
                cached = compare_member(tar, member, comparison[0][name], comparison[1],
                                        is_doc or selected_wasm or name.endswith("/package.json"))
            if selected_wasm or is_doc:
                raw = cached
                if raw is None:
                    with tar.extractfile(member) as stream:
                        raw = stream.read()
            if selected_wasm:
                wasm[name] = raw
            if is_doc:
                docs[name] = raw.decode("utf-8-sig")
            if node_bins:
                if name in issues:
                    raise ValueError("duplicate archive path")
                if not member.isfile():
                    issues[name] = "non-file-bin"
                elif is_doc:
                    issues[name] = bin_issue(raw[:64], portable_node_bins)
                elif wasm and name in wasm:
                    issues[name] = bin_issue(wasm[name][:64], portable_node_bins)
                elif name.endswith("/package.json"):
                    issues[name] = "manifest-bin"
                elif cached is not None:
                    issues[name] = bin_issue(cached[:64], portable_node_bins)
                else:
                    with tar.extractfile(member) as stream:
                        issues[name] = bin_issue(stream.read(64), portable_node_bins)
            if not name.endswith("/package.json"):
                continue
            if not name.startswith("package/") or "\\" in name or any(
                    part in ("", ".", "..") for part in name.split("/")):
                raise ValueError("noncanonical manifest path")
            if name in paths or not member.isfile():
                raise ValueError("duplicate or non-file manifest")
            paths.add(name)
            if name != ROOT and not nested and not (bundle_tree and name.startswith("package/node_modules/")):
                continue
            total += member.size
            if member.size > MAX_MANIFEST or total > MAX_TOTAL:
                raise ValueError("manifest limit exceeded")
            if cached is None:
                with tar.extractfile(member) as stream:
                    cached = stream.read()
            try:
                obj = json.loads(cached.decode("utf-8-sig"), object_pairs_hook=unique)
            except (ValueError, RecursionError) as exc:
                raise ValueError("invalid or duplicate-key JSON in " + name) from exc
            if not isinstance(obj, dict):
                raise ValueError("expected object in " + name)
            manifests[name] = obj
        # Read through the gzip trailer even if tar stopped at a zero block.
        while data.read(65536):
            if data.tell() > 512 * 1024 ** 2:
                raise ValueError("archive limit exceeded")
    if ROOT not in manifests:
        raise ValueError("missing " + ROOT)
    return manifests, paths, files, issues, docs, links


def compare_files(baseline, name, files, rows):
    manifests, _, previous, _, _, _ = read_archive(baseline, inventory=True)
    if not isinstance(name, str) or not name.strip() or name != manifests[ROOT].get("name"):
        raise ValueError("expected matching nonempty package names")
    required = sorted(path for path, regular in previous.items() if regular)
    for path in required:
        if not files.get(path):
            kind = "became-non-file" if path in files else "missing-file"
            rows.append(dict(field="baseline", kind=kind, path=path))
    return len(required)


def staged_files(source, prefix, suffixes):
    if not source or (prefix != "." and ("\\" in prefix or ":" in prefix or
            any(part in ("", ".", "..") for part in prefix.split("/")))):
        raise ValueError("expected a staging directory and package-relative prefix")
    if any(not s or "/" in s or "\\" in s for s in suffixes):
        raise ValueError("expected nonempty literal filename suffixes")
    base = "package/" if prefix == "." else "package/" + prefix + "/"
    root = Path(source)
    pending = [root]
    required = {}
    visited = 0
    while pending:
        path = pending.pop()
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 1024:
            raise ValueError("link or reparse point in staging tree")
        if stat.S_ISDIR(info.st_mode):
            for child in path.iterdir():
                visited += 1
                if visited > 100000:
                    raise ValueError("staging entry limit exceeded")
                if "\\" in child.name:
                    raise ValueError("unsupported staging filename")
                pending.append(child)
        elif path == root or not stat.S_ISREG(info.st_mode):
            raise ValueError("expected staging directory containing regular files")
        elif not suffixes or path.name.endswith(tuple(suffixes)):
            required[base + path.relative_to(root).as_posix()] = path
    if not required:
        raise ValueError("no staging files selected")
    return required


def require_staged(required, files, rows, changed):
    for path in sorted(required):
        if not files.get(path):
            kind = "not-regular" if path in files else "missing-file"
            rows.append(dict(field="staging", kind=kind, path=path))
        elif path in changed:
            rows.append(dict(field="staging", kind="content-mismatch", path=path))
    return len(required)


def inspect_archive(filename, nested=False, allow_bundled_files=False, check_bundles=False,
                    bundle_tree=False, node_bins=False, skill_links=False, probes=(),
                    archive_links=False, baseline=None, require_tree=None, suffixes=(),
                    conditions=(), require_probes=(), portable_node_bins=False, require_wasm=(),
                    tree_bytes=False, no_extra_files=False):
    if no_extra_files and require_tree is None:
        raise ValueError("--no-extra-files requires --require-tree")
    if tree_bytes and require_tree is None:
        raise ValueError("--tree-bytes requires --require-tree")
    staged = staged_files(*require_tree, suffixes) if require_tree is not None else {}
    changed = set()
    wasm = wasm_targets(require_wasm)
    node_bins = node_bins or portable_node_bins
    if conditions and not (probes or require_probes):
        raise ValueError("--condition requires --probe-import or --probe-require")
    if len(conditions) > 32 or any(not re.fullmatch("[A-Za-z][A-Za-z0-9_.-]{0,63}", name)
                                   for name in conditions):
        raise ValueError("expected up to 32 simple condition names (1-64 characters)")
    manifests, paths, files, issues, docs, links = read_archive(
        filename, nested=nested, bundle_tree=bundle_tree, node_bins=node_bins,
        skill_links=skill_links, archive_links=archive_links, wasm=wasm,
        comparison=(staged, changed) if tree_bytes else None,
        portable_node_bins=portable_node_bins,
        inventory=bool(probes or require_probes) or baseline is not None or require_tree is not None)
    rows = []
    checked = 0
    allowed = 0
    for name, obj in sorted(manifests.items()):
        if name != ROOT and not nested:
            continue
        folder = name.rsplit("/", 1)[0]
        bundles = obj.get("bundleDependencies", obj.get("bundledDependencies", []))
        if not isinstance(bundles, (list, bool)):
            raise ValueError("invalid bundle declaration in " + name)
        for field in FIELDS:
            deps = obj.get(field, {})
            if not isinstance(deps, dict):
                raise ValueError("expected dependency map in " + name)
            for dep, spec in sorted(deps.items()):
                if not isinstance(spec, str):
                    raise ValueError("expected dependency string in " + name)
                checked += 1
                kind = classify(spec)
                if not kind:
                    continue
                declared = (field != "peerDependencies" and dep in obj.get("dependencies", {})
                            if bundles is True
                            else isinstance(bundles, list) and dep in bundles)
                present = f"{folder}/node_modules/{dep}/package.json" in paths
                if (allow_bundled_files and declared and present and kind == "file"
                        and field != "peerDependencies"):
                    allowed += 1
                    continue
                rows.append(dict(manifest=name, field=field, dependency=dep,
                                 kind=kind, bundle_declared=declared, adjacent_manifest=present))
    report = dict(manifests=len(manifests), checked=checked, allowed=allowed, findings=rows)
    if wasm:
        check_wasm(wasm, files, rows)
        report["wasm_checked"] = len(wasm)
    if require_tree is not None:
        report["staged_files"] = require_staged(staged, files, rows, changed)
        if tree_bytes:
            report["tree_bytes"] = True
        if no_extra_files:
            prefix = require_tree[1]
            base = "package/" if prefix == "." else "package/" + prefix + "/"
            endings = tuple(suffixes)
            extras = sorted(path for path, regular in files.items()
                            if regular and path.startswith(base) and path not in staged
                            and (not endings or path.endswith(endings)))
            for path in extras:
                rows.append(dict(field="staging", kind="unexpected-file", path=path))
            report["unexpected_files"] = len(extras)
    elif suffixes:
        raise ValueError("--suffix requires --require-tree")
    if baseline is not None:
        report["baseline_files"] = compare_files(baseline, manifests[ROOT].get("name"), files, rows)
    if archive_links:
        report["archive_links"] = len(links)
        rows.extend(links)
    if check_bundles or bundle_tree:
        names = check_root_bundles(manifests[ROOT], paths, rows)
        report["bundles_checked"] = len(names)
        if bundle_tree:
            packages, edges = check_tree(names, manifests, rows)
            report.update(bundle_packages=packages, bundle_edges=edges)
    if node_bins:
        report["bins_checked"] = check_bins(manifests[ROOT], issues, rows)
    if skill_links:
        report["skill_documents"] = len(docs)
        report["skill_links_checked"] = check_skills(docs, files, rows)
    if probes:
        check_imports(manifests[ROOT], files, rows, probes, conditions)
        report["imports_checked"] = len(probes)
    if require_probes:
        check_imports(manifests[ROOT], files, rows, require_probes, conditions, "require")
        report["requires_checked"] = len(require_probes)
    if conditions:
        report["conditions"] = list(conditions)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", help="npm pack .tgz")
    parser.add_argument("--nested", action="store_true", help="also inspect nested package.json files")
    parser.add_argument("--allow-bundled-files", action="store_true",
                        help="allow declared file: bundles with an adjacent dependency manifest")
    parser.add_argument("--check-bundles", action="store_true",
                        help="check root bundle declarations for missing package manifests")
    parser.add_argument("--bundle-tree", action="store_true",
                        help="also require transitive dependencies of root bundles in the archive")
    parser.add_argument("--portable-node-bins", action="store_true",
                        help="include --node-bins and reject CRLF on the shebang line")
    parser.add_argument("--node-bins", action="store_true",
                        help="require the standard env node shebang in root bin targets")
    parser.add_argument("--skill-links", action="store_true",
                        help="check relative Markdown document links under skills/<name>/")
    parser.add_argument("--require-tree", nargs=2, metavar=("DIR", "PREFIX"),
                        help="require staging files under a package-relative prefix")
    parser.add_argument("--no-extra-files", action="store_true",
                        help="reject additional regular files in the selected --require-tree scope")
    parser.add_argument("--tree-bytes", action="store_true",
                        help="also compare exact contents of --require-tree files")
    parser.add_argument("--suffix", action="append", default=[],
                        help="select literal staging filename suffix, repeatable")
    parser.add_argument("--baseline", metavar="PREVIOUS.tgz",
                        help="require every regular path from a previous archive of the same package")
    parser.add_argument("--archive-links", action="store_true",
                        help="flag tar hard links and symbolic links that installs may omit")
    parser.add_argument("--condition", action="append", default=[], metavar="NAME",
                        help="add a Node condition to all exports probes (repeatable)")
    parser.add_argument("--probe-require", action="append", default=[], metavar="SUBPATH",
                        help="check a CommonJS exports subpath with Node 22+ (repeatable)")
    parser.add_argument("--probe-import", action="append", default=[], metavar="SUBPATH",
                        help="check a concrete root exports subpath with Node 22+ (repeatable)")
    parser.add_argument("--require-wasm", action="append", default=[], metavar="PATH",
                        help="validate a packed .wasm file with Node.js (repeatable)")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    try:
        report = inspect_archive(args.archive, args.nested, args.allow_bundled_files,
                                 args.check_bundles, args.bundle_tree, args.node_bins, args.skill_links,
                                 args.probe_import, args.archive_links, args.baseline,
                                 args.require_tree, args.suffix, args.condition, args.probe_require,
                                 portable_node_bins=args.portable_node_bins, require_wasm=args.require_wasm,
                                 tree_bytes=args.tree_bytes, no_extra_files=args.no_extra_files)
    except (ValueError, OSError, EOFError, tarfile.TarError, zlib.error, OverflowError, RecursionError,
            subprocess.SubprocessError) as error:
        print(ascii(str(error)), file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        for row in report["findings"]:
            if row["field"] in ("baseline", "staging", "wasm"):
                print(row["field"], row["kind"], ascii(row["path"]))
                continue
            if row["field"] == "archive-link":
                print(row["kind"], ascii(row["path"]), "->", ascii(row["target"]))
                continue
            if row["field"] in ("require", "import"):
                print(row["field"], ascii(row["request"]), row["kind"], ascii(row["target"]), ascii(row["alternatives"]))
                continue
            if row["field"] == "skill-link":
                print(ascii(row["source"]), row["line"], ascii(row["target"]), row["kind"])
                continue
            if row["field"] == "bin":
                print("bin", ascii(row["command"]), ascii(row["target"]), row["kind"])
                continue
            print(ascii(row["manifest"]), row["field"], ascii(row["dependency"]), row["kind"],
                  "bundle-declared=" + str(row["bundle_declared"]),
                  "adjacent-manifest=" + str(row["adjacent_manifest"]))
        if args.require_wasm:
            print("WebAssembly files:", report["wasm_checked"])
        if args.require_tree:
            print("Staged files:", report["staged_files"])
        if args.baseline is not None:
            print("Baseline files:", report["baseline_files"])
        if args.probe_import:
            print("Imports:", report["imports_checked"])
        if args.probe_require:
            print("Requires:", report["requires_checked"])
        if args.condition:
            print("Additional conditions:", ", ".join(args.condition))
        if args.skill_links:
            print("Skill documents:", report["skill_documents"], "Links:", report["skill_links_checked"])
        if args.node_bins or args.portable_node_bins:
            print("Root bins checked:", report["bins_checked"])
        if args.bundle_tree:
            print("Bundle packages:", report["bundle_packages"], "Required edges:", report["bundle_edges"])
        if args.check_bundles or args.bundle_tree:
            print("Root bundles checked:", report["bundles_checked"])
        print("Manifests:", report["manifests"], "Checked:", report["checked"],
              "Allowed:", report["allowed"], "Findings:", len(report["findings"]))
    return int(bool(report["findings"]))


if __name__ == "__main__":
    sys.exit(main())
